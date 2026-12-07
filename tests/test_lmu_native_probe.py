"""Synthetic, deterministic tests of the standalone LMU native probe (NAR-002). No game, no network, no real data."""
import ast
import ctypes as C
import gzip
import json
import math
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from tests.native_probe_synthetic import World
from tools.lmu_native_probe import cli, decode, layout
from tools.lmu_native_probe.capture import CaptureWriter, sha256_file
from tools.lmu_native_probe.privacy import Pseudonymizer, scan_record
from tools.lmu_native_probe.probe import Engine, capture_header, run
from tools.lmu_native_probe.shm import BufferSource, MappingUnavailable, read_snapshot
from tools.lmu_native_probe.tracking import LapTracker, PlayerCrossing, SessionMonitor, resolve_player
from tools.lmu_native_probe.verify import verify_directory

PACKAGE = Path(__file__).resolve().parents[1] / "tools" / "lmu_native_probe"
KEY = b"k" * 32


def pseudo():
    return Pseudonymizer(KEY)


# ---- ABI / layout --------------------------------------------------------------------------------------------------

def test_static_layout_matches_expected_abi():
    assert layout.verify_layout() == []
    assert layout.DATA_END == 324820  # end of data; libraries packing the outer object at 4 report this size
    assert layout.OBJECT_SIZE == 324824  # natural alignment adds 4 tail bytes that are never read
    assert C.sizeof(layout.VehicleScoring) == 584 and C.sizeof(layout.Telemetry) == 1888
    assert layout.ScoringData.scoringStreamSize.offset == 552  # padding after the 548-byte scoring info
    assert layout.OFF_TELEM + 104 * 1888 == layout.DATA_END


def test_layout_check_detects_drift(monkeypatch):
    monkeypatch.setitem(layout.EXPECTED_SIZES, "Telemetry", 1880)
    assert any("Telemetry" in e for e in layout.verify_layout())


def test_selftest_command_reports_fingerprint():
    lines = []
    assert cli.main(["selftest"], out=lines.append) == 0
    assert json.loads(lines[0])["ok"] is True


# ---- decoding and plausibility ------------------------------------------------------------------------------------

def test_valid_snapshot_decodes_without_issues():
    w = World()
    info, vehicles, structural, issues = decode.scoring(w.image(), pseudo())
    assert structural == [] and issues == []
    assert info["session_name"] == "race1" and info["game_phase_name"] == "green"
    assert [v["id"] for v in vehicles] == [10, 11, 12]
    tel = decode.telemetry_vehicle(w.image(), 0, [])
    assert tel["wheels"][0]["tyre_remaining"] == pytest.approx(0.95)  # LMU mWear: remaining, 1.0 = new


@pytest.mark.parametrize("count", [-1, 105, 100000])
def test_implausible_vehicle_count_fails_closed(count):
    w = World()
    w.info.mNumVehicles = count
    _, vehicles, structural, _ = decode.scoring(w.image(), pseudo())
    assert "num_vehicles_out_of_range" in structural and vehicles == []


@pytest.mark.parametrize("et", [math.nan, math.inf, -5.0, 1e12])
def test_implausible_clock_fails_closed(et):
    w = World()
    w.info.mCurrentET = et
    assert "current_et_implausible" in decode.scoring(w.image(), pseudo())[2]


def test_duplicate_ids_and_oversized_stream_fail_closed():
    w = World()
    w.veh(1).mID = w.veh(0).mID
    assert "duplicate_vehicle_id" in decode.scoring(w.image(), pseudo())[2]
    w = World()
    w.obj.scoring.scoringStreamSize = layout.SCORING_STREAM_CAPACITY + 1
    assert "scoring_stream_size_out_of_range" in decode.scoring(w.image(), pseudo())[2]


def test_truncated_buffer_is_rejected():
    with pytest.raises(ValueError):
        decode.scoring(World().image()[:-1], pseudo())
    with pytest.raises(ValueError):
        decode.telemetry_vehicle(World().image(), 104, [])
    src = BufferSource(lambda: b"\0" * 1000)
    with pytest.raises(MappingUnavailable) as exc:
        src.copy()
    assert exc.value.reason == "too_small"


def test_non_finite_fields_and_unknown_enums_are_flagged_not_guessed():
    w = World()
    w.veh(0).mLastLapTime = math.nan
    w.veh(1).mCountLapFlag = 9
    w.info.mSession = 42
    info, vehicles, structural, issues = decode.scoring(w.image(), pseudo())
    assert structural == []
    assert vehicles[0]["last_lap_time"] is None
    assert info["session_name"] is None
    assert any(i.startswith("non_finite:veh[0].last_lap_time") for i in issues)
    assert any("count_lap_flag=9" in i for i in issues) and any("session=42" in i for i in issues)


def test_strings_are_bounded_without_terminator():
    w = World()
    C.memmove(C.addressof(w.obj) + layout.OFF_SCORING_INFO, b"A" * 64, 64)  # track name without NUL
    info = decode.scoring(w.image(), pseudo())[0]
    assert len(info["track"]) == 64
    assert decode.text(b"ab\x01\x7fc\0zz") == "abc"


def test_decoded_records_contain_no_private_values():
    w = World()
    info, vehicles, _, _ = decode.scoring(w.image(), pseudo())
    record = {"info": info, "vehicles": vehicles}
    blob = json.dumps(record)
    for secret in ("Driver 0", "Synthetic Player", "Synthetic Server", "Synthetic Profile", "76561190000012345",
                   "synthetic.veh", "64000"):
        assert secret not in blob
    assert scan_record(record) == []
    assert vehicles[0]["driver"].startswith("h:") and vehicles[0]["steam"].startswith("h:")


def test_pseudonyms_are_per_run():
    assert Pseudonymizer()("driver", "x") != Pseudonymizer()("driver", "x")
    p = pseudo()
    assert p("driver", "x") == p("driver", "x") and p("driver", "") is None
    assert "k" not in repr(p)


def test_privacy_scan_detects_leaks():
    leaks = {"paths": 1, "a": "C" + ":/Users/x", "b": ".".join(["10", "1", "2", "3"]), "c": 76561190000000001, "d": "/ho" + "me/x/y",
             "e": "127.0.0.1"}
    kinds = {kind for _, kind in scan_record(leaks)}
    assert kinds == {"forbidden_key", "windows_path", "ipv4", "steam_id", "posix_home", "posix_absolute_path",
                     "rooted_single_component"}


# ---- witness read -------------------------------------------------------------------------------------------------

READS_PER_WITNESS = 4


def scripted(images):
    calls = {"n": 0}

    def provider():
        i = calls["n"]
        calls["n"] += 1
        return images(i)
    return provider


def test_consistent_witness_read_needs_one_attempt():
    w = World()
    snap = read_snapshot(BufferSource(w.image))
    assert (snap.scoring_consistent, snap.telemetry_consistent, snap.attempts) == (True, True, 1)


def test_torn_read_is_retried():
    a = World()
    b = World()
    b.advance()
    ia, ib = a.image(), b.image()
    snap = read_snapshot(BufferSource(scripted(lambda i: ia if i < READS_PER_WITNESS else ib)))
    assert snap.attempts == 2 and snap.scoring_consistent and snap.telemetry_consistent
    assert snap.data == ib


def test_persistently_torn_read_is_never_valid():
    w = World()
    images = []
    for _ in range(2):
        images.append(w.image())
        w.advance()
    snap = read_snapshot(BufferSource(scripted(lambda i: images[i % 2])), retries=5)
    assert snap.attempts == 5 and not snap.scoring_consistent and not snap.telemetry_consistent


def test_telemetry_only_tear_is_reported_per_source():
    w = World()
    images = []
    for _ in range(2):
        images.append(w.image())
        w.tel(0).mElapsedTime += 0.01
    snap = read_snapshot(BufferSource(scripted(lambda i: images[i % 2])), retries=3)
    assert snap.scoring_consistent and not snap.telemetry_consistent


def test_count_difference_between_sources_is_not_invalid():
    w = World(cars=3)
    w.obj.telemetry.activeVehicles = 2  # telemetry lags scoring: allowed, only associated by mID
    engine = Engine(pseudo())
    records = engine.process(BufferSource(w.image), 0.0)
    assert any(r["type"] == "frame_scoring" for r in records)
    assert engine.association["scoring_only"] == 1


# ---- player detection ---------------------------------------------------------------------------------------------

def vehicles_of(world):
    return decode.scoring(world.image(), pseudo())[1]


def header_of(world):
    return decode.telemetry_header(world.image())


def ids_of(world):
    return decode.telemetry_ids(world.image(), world.obj.telemetry.activeVehicles)


def test_player_driving_is_identified_by_id():
    w = World(player_slot=2)
    w.obj.telemetry.playerVehicleIdx = 1  # telemetry order differs from scoring order
    w.tel(1).mID, w.tel(2).mID = 12, 11
    p = resolve_player(header_of(w), ids_of(w), vehicles_of(w))
    assert (p["state"], p["vehicle_id"], p["slot"], p["telemetry_slot"]) == ("driving", 12, 2, 1)


@pytest.mark.parametrize("mutate, state, reason", [
    (lambda w: setattr(w.obj.telemetry, "playerHasVehicle", 0), "no_vehicle", "player_has_vehicle=0"),
    (lambda w: setattr(w.veh(0), "mIsPlayer", 0), "no_player", "no_scoring_player"),
    (lambda w: setattr(w.veh(1), "mIsPlayer", 1), "ambiguous", "multiple_scoring_players"),
    (lambda w: setattr(w.tel(0), "mID", 99), "ambiguous", "telemetry_scoring_id_mismatch"),
    (lambda w: setattr(w.obj.telemetry, "playerVehicleIdx", 7), "ambiguous", "player_idx_out_of_range"),
    (lambda w: setattr(w.tel(1), "mID", 10), "ambiguous", "duplicate_telemetry_id"),
    (lambda w: setattr(w.veh(0), "mControl", 1), "not_in_control", None),
])
def test_player_resolution_fails_closed(mutate, state, reason):
    w = World()
    mutate(w)
    p = resolve_player(header_of(w), ids_of(w), vehicles_of(w))
    assert (p["state"], p["reason"]) == (state, reason)
    if state != "not_in_control":
        assert p["vehicle_id"] is None  # never substitutes slot 0 or any foreign car


# ---- session / generation -----------------------------------------------------------------------------------------

def info(session=10, track="T", et=100.0, phase=5):
    return {"session": session, "track": track, "current_et": et, "game_phase": phase}


def test_session_monitor_separates_session_changes_and_continuity_breaks():
    m = SessionMonitor(gap_s=2.0)
    assert m.update(info())[0]["kind"] == "session_started" and (m.gen, m.seg) == (1, 1)
    assert m.update(info(et=100.2)) == []
    ev = m.update(info(et=105.0))
    assert ev[0]["kind"] == "continuity_break" and (m.gen, m.seg) == (1, 2)
    ev = m.update(info(et=10.0))
    assert ev[0]["kind"] == "session_restarted" and (m.gen, m.seg) == (2, 3)
    ev = m.update(info(session=11, et=10.2))
    assert ev[0]["kind"] == "session_changed" and m.gen == 3
    ev = m.update(info(session=11, et=10.4, phase=8))
    assert ev[0]["kind"] == "game_phase_changed" and ev[0]["to_name"] == "session_over"


# ---- lap detection ------------------------------------------------------------------------------------------------

def car(vid=1, laps=1, start=0.0, last=90.0, finish=0, name="#1", flag=2, slot=0, player=0):
    return {"id": vid, "slot": slot, "vehicle_name": name, "driver": "h:x", "total_laps": laps, "lap_start_et": start,
            "last_lap_time": last, "last_sector1": 30.0, "last_sector2": 60.0, "count_lap_flag": flag,
            "finish_status": finish, "is_player": player, "in_pits": 0, "place": 1}


def laps_of(events, kind="lap_completed"):
    return [e for e in events if e["kind"] == kind]


def test_lap_completed_with_settled_time():
    t = LapTracker(settle_s=1.0)
    t.update([car(laps=1, start=10.0, last=90.0)], 99.8)
    assert t.update([car(laps=2, start=100.0, last=90.0)], 100.0) == []  # time not yet updated by the game
    assert t.update([car(laps=2, start=100.0, last=90.1)], 100.4) == []
    (lap,) = laps_of(t.update([car(laps=2, start=100.0, last=90.1)], 101.0))
    assert lap["lap_from"] == 1 and lap["lap_to"] == 2 and lap["settled"] and lap["time_valid"]
    assert lap["last_lap_time_at_transition"] == 90.0 and lap["last_lap_time"] == 90.1
    assert lap["time_changed_after_transition"] and not lap["possibly_stale_time"]
    assert lap["derived"]["lap_start_delta_s"] == pytest.approx(90.0)
    assert lap["derived"]["lap_time_minus_start_delta_s"] == pytest.approx(0.1)


@pytest.mark.parametrize("last, flag", [(-1.0, 1), (None, 2), (0.0, 0)])
def test_invalid_or_unknown_time_keeps_lap_completion(last, flag):
    t = LapTracker(settle_s=0)
    t.update([car(laps=3)], 1.0)
    (lap,) = laps_of(t.update([car(laps=4, last=last, flag=flag)], 1.2))
    assert lap["time_valid"] is False and lap["last_lap_time"] == last and lap["count_lap_flag"] == flag


def test_no_synthetic_laps_for_jumps_decreases_and_gaps():
    t = LapTracker(settle_s=0, absence_s=2.0)
    t.update([car(laps=1)], 1.0)
    ev = t.update([car(laps=4)], 1.2)
    assert laps_of(ev) == [] and laps_of(ev, "lap_counter_jump")[0]["missing_laps"] == 2
    ev = t.update([car(laps=2)], 1.4)
    assert laps_of(ev) == [] and laps_of(ev, "lap_counter_decrease")
    t.update([], 1.6)
    assert laps_of(t.update([car(laps=3)], 1.8)) == []  # reappearing ID starts from a fresh baseline
    ev = t.update([car(laps=4)], 9.0)  # same vehicle, but the samples are further apart than the gap
    assert laps_of(ev) == [] and laps_of(ev, "lap_counter_gap")


def test_slot_reuse_and_identity_change_do_not_leak_laps():
    t = LapTracker(settle_s=0)
    t.update([car(vid=1, laps=5, slot=0), car(vid=2, laps=7, slot=1)], 1.0)
    # slot 0 now holds a different car with a higher counter; vehicle 1 left
    ev = t.update([car(vid=3, laps=6, slot=0), car(vid=2, laps=7, slot=1)], 1.2)
    assert laps_of(ev) == []
    ev = t.update([car(vid=2, laps=8, slot=1, name="#9 other")], 1.4)
    assert laps_of(ev) == [] and laps_of(ev, "vehicle_identity_changed")


def test_finishing_lap_and_post_finish_counter():
    t = LapTracker(settle_s=0)
    t.update([car(laps=10)], 1.0)
    (lap,) = laps_of(t.update([car(laps=11, finish=1)], 1.2))
    assert lap["finishing_lap"] and lap["finish_status_name"] == "finished"
    ev = t.update([car(laps=12, finish=1)], 100.0 - 98.6)
    assert laps_of(ev) == [] and laps_of(ev, "post_finish_lap_counter")


def test_reset_flushes_pending_laps_unsettled():
    t = LapTracker(settle_s=5.0)
    t.update([car(laps=1)], 1.0)
    t.update([car(laps=2)], 1.2)
    (lap,) = t.reset("generation")
    assert lap["settled"] is False and lap["flush_reason"] == "generation"
    assert t.update([car(laps=3)], 1.4) == []  # baselines were dropped: no lap across the reset


def test_possibly_stale_time_is_flagged():
    t = LapTracker(settle_s=0)
    t.update([car(laps=1, last=90.0)], 1.0)
    (lap,) = laps_of(t.update([car(laps=2, last=90.0)], 1.2))
    assert lap["possibly_stale_time"] is True


def test_player_crossing_brackets_without_interpolation():
    c = PlayerCrossing(max_bracket_s=0.5)
    frame = {"elapsed_time": 99.99, "lap_number": 1, "lap_start_et": 10.0, "fuel_l": 20.0, "virtual_energy": 0.5,
             "lap_invalidated": 1, "in_pit_lane": False, "speed_ms": 70.0, "current_sector_raw": 0}
    assert c.update(10, 1, 1, frame) is None
    after = dict(frame, elapsed_time=100.01, lap_number=2, lap_start_et=100.0, fuel_l=19.9, lap_invalidated=0)
    ev = c.update(10, 1, 1, after)
    assert ev["bracket_ok"] and ev["bracket_s"] == pytest.approx(0.02)
    assert ev["before"]["fuel_l"] == 20.0 and ev["after"]["fuel_l"] == 19.9  # each value with its own sample time
    assert ev["derived"]["after_minus_lap_start_s"] == pytest.approx(0.01)
    assert ev["lap_invalidated_last_sample"] == 1
    assert c.update(10, 1, 2, dict(after, lap_number=3)) is None  # new segment: no crossing across the break
    assert c.update(11, 1, 2, dict(after, lap_number=4)) is None  # player changed: no crossing


# ---- engine end to end --------------------------------------------------------------------------------------------

def drive(world, engine, steps, start=0.0, dt=0.02, every=10):
    records = []
    src = BufferSource(world.image)
    for i in range(steps):
        world.tel(0).mElapsedTime += dt
        if i % every == 0:
            world.info.mCurrentET += dt * every
        records.extend(engine.process(src, start + i * dt))
    return records


def test_engine_end_to_end_lap_and_crossing():
    w = World()
    e = Engine(pseudo(), settle_s=0.4)
    records = drive(w, e, 20)
    w.veh(0).mTotalLaps = 2
    w.veh(0).mLapStartET = w.info.mCurrentET
    w.tel(0).mLapNumber = 2
    w.tel(0).mLapStartET = w.tel(0).mElapsedTime + 0.01
    records += drive(w, e, 60, start=1.0)
    kinds = [r.get("kind") for r in records if r["type"] == "event"]
    assert "session_started" in kinds and "player_telemetry_lap_change" in kinds
    laps = [r for r in records if r.get("kind") == "lap_completed"]
    assert len(laps) == 1 and laps[0]["vehicle_id"] == 10 and laps[0]["settled"]
    assert all(r["gen"] == 1 for r in records if r["type"].startswith("frame"))
    assert any(r["type"] == "frame_telemetry_field" for r in records)
    for r in records:
        assert scan_record(r) == [], r["type"]
        json.dumps(r, allow_nan=False)


def test_engine_restart_produces_no_false_lap():
    w = World()
    e = Engine(pseudo(), settle_s=0)
    drive(w, e, 20)
    w.info.mCurrentET = 5.0  # restart
    for slot in range(3):
        w.veh(slot).mTotalLaps = 2  # counter differs after restart: must not become a lap
    records = drive(w, e, 20, start=1.0)
    assert not [r for r in records if r.get("kind") == "lap_completed"]
    assert [r for r in records if r.get("kind") == "session_restarted"]


def test_engine_rejects_implausible_frames_and_post_finish_flag():
    w = World()
    e = Engine(pseudo())
    w.info.mNumVehicles = 500
    records = e.process(BufferSource(w.image), 0.0)
    assert [r for r in records if r["type"] == "frame_rejected"]
    assert not [r for r in records if r["type"] == "frame_scoring"]
    w.info.mNumVehicles = 3
    w.veh(0).mFinishStatus = 1
    records = drive(w, e, 15, start=1.0)
    tel = [r for r in records if r["type"] == "frame_telemetry_player"]
    assert tel and tel[-1]["post_finish"] is True


def test_spectator_mode_writes_no_player_telemetry():
    w = World()
    w.obj.telemetry.playerHasVehicle = 0
    e = Engine(pseudo())
    records = drive(w, e, 15)
    assert not [r for r in records if r["type"] == "frame_telemetry_player"]
    assert e.player_states["no_vehicle"] > 0


def test_player_change_is_reported():
    w = World()
    e = Engine(pseudo())
    drive(w, e, 15)
    w.veh(0).mIsPlayer, w.veh(1).mIsPlayer = 0, 1
    w.veh(1).mControl = 0
    w.obj.telemetry.playerVehicleIdx = 1
    records = drive(w, e, 15, start=1.0)
    changes = [r for r in records if r.get("kind") == "player_state_changed"]
    assert changes and changes[-1]["vehicle_id"] == 11 and changes[-1].get("player_changed")


# ---- capture writer and integrity ---------------------------------------------------------------------------------

@pytest.fixture
def capture_dir(tmp_path):
    return tmp_path / "captures"


def make_writer(directory, **kwargs):
    header = capture_header("run-test", {"synthetic": True})
    return CaptureWriter(directory, "run-test", header, **kwargs)


def record(i, kind="frame_scoring"):
    return {"type": kind, "t_mono": i / 10, "t_utc": "2026-01-01T00:00:00.000+00:00", "payload": os.urandom(100).hex()}


def test_capture_rotation_compression_checksums_and_verify(capture_dir):
    w = make_writer(capture_dir, rotate_bytes=4096)
    w.start()
    for i in range(400):
        while not w.submit(record(i)):
            pass
    assert w.close() == "complete"
    manifest = json.loads((capture_dir / "run-test.manifest.json").read_text())
    assert manifest["status"] == "complete" and len(manifest["files"]) > 1
    assert manifest["records_written"] >= 400 and manifest["drops_total"] == 0
    for entry in manifest["files"]:
        path = capture_dir / entry["name"]
        assert sha256_file(path) == entry["sha256"]
        meta = json.loads((capture_dir / (entry["name"] + ".meta.json")).read_text())
        assert meta["sha256"] == entry["sha256"]
        lines = [json.loads(x) for x in gzip.decompress(path.read_bytes()).splitlines()]
        assert lines[0]["type"] == "header" and lines[-1]["type"] == "footer"
    assert not list(capture_dir.glob("*.partial"))
    report = verify_directory(capture_dir)
    assert report["directory_ok"], report


def test_capture_rotation_by_time(capture_dir):
    now = {"t": 0.0}
    w = make_writer(capture_dir, rotate_s=1.0, clock=lambda: now["t"])
    w.start()
    for i in range(6):
        now["t"] = i * 0.6
        w.submit(record(i))
        for _ in range(500):  # let the writer thread process this record at this clock value
            if w.written["frame_scoring"] == i + 1:
                break
            threading.Event().wait(0.005)
    w.close()
    files = json.loads((capture_dir / "run-test.manifest.json").read_text())["files"]
    assert len(files) == 2  # records at 0.0..1.2 and 1.8..3.0: each file closes once it spans >= 1 s


def test_tampering_is_detected(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.close()
    path = next(capture_dir.glob("*.jsonl.gz"))
    data = bytearray(path.read_bytes())
    data[-5] ^= 0xFF
    path.write_bytes(bytes(data))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"]
    assert "sha256_mismatch" in report["runs"][0]["files"][0]["problems"]


def test_bounded_queue_drops_are_counted_and_visible(capture_dir):
    w = make_writer(capture_dir, queue_size=2)  # writer thread not started yet: queue fills
    w.directory.mkdir(parents=True)
    results = [w.submit(record(i, "frame_telemetry_player")) for i in range(5)]
    assert results == [True, True, False, False, False]
    assert w.drops["frame_telemetry_player"] == 3 and w.stats()["drops_total"] == 3


def test_disk_full_fails_controlled(capture_dir):
    class FullDisk:
        def __init__(self, path, mode):
            self._f = open(path, mode)
            self.writes = 0

        def write(self, data):
            self.writes += 1
            if self.writes > 1:
                raise OSError(28, "No space left on device")
            return self._f.write(data)

        def __getattr__(self, name):
            return getattr(self._f, name)

    w = make_writer(capture_dir, opener=FullDisk, flush_s=0.0)
    w.start()
    for i in range(200):
        w.submit(record(i))
    status = w.close()
    assert status == "failed" and w.failure == "disk_full"
    manifest = json.loads((capture_dir / "run-test.manifest.json").read_text())
    assert manifest["status"] == "failed" and manifest["stop_reason"] == "disk_full"
    assert any(f["status"] == "aborted" for f in manifest["files"])
    assert not w.submit(record(999))  # no further writes are accepted


def test_low_disk_space_stops_before_full(capture_dir):
    class Usage:
        free = 10
    w = make_writer(capture_dir, disk_usage=lambda _: Usage, min_free_bytes=1000)
    w.start()
    w.submit(record(1))
    for _ in range(200):
        if w.stop_requested:
            break
        threading.Event().wait(0.01)
    assert w.stop_requested == "low_disk_space" and not w.healthy
    assert w.close() == "aborted"
    assert verify_directory(capture_dir)["runs"][0]["status"] == "aborted"


def test_unclean_abort_is_identifiable(capture_dir):
    w = make_writer(capture_dir, flush_s=0.0)
    w.start()
    for i in range(20):
        w.submit(record(i))
    for _ in range(200):
        if w._file is not None and w.written["frame_scoring"] == 20:
            break
        threading.Event().wait(0.01)
    w._file["gz"].flush()
    w._file["raw"].flush()
    report = verify_directory(capture_dir)  # simulated crash: manifest running, active file still .partial
    assert report["runs"][0]["status"] == "unclean_abort"
    (orphan,) = report["orphans"]
    assert orphan["status"] == "unclosed_partial" and orphan["records"] >= 20
    w.close()


def test_writer_blocks_private_looking_values_before_persistence(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit({"type": "event", "kind": "x", "note": ".".join(["10", "20", "30", "40"])})
    w.submit({"type": "event", "kind": "x", "note": "fe80::1234"})
    w.submit({"type": "event", "kind": "ok"})
    assert w.close() == "complete"
    assert w.privacy_blocked["event"] == 2 and w.drops["event"] == 2
    lines = gzip.decompress(next(capture_dir.glob("*.jsonl.gz")).read_bytes())
    assert b"10.20" not in lines and b"fe80" not in lines
    assert verify_directory(capture_dir)["directory_ok"]


def write_capture(path, records):
    with gzip.open(path, "wb") as fh:
        for r in records:
            fh.write((json.dumps(r) + "\n").encode())


def test_verify_decodes_and_fails_unlisted_closed_captures(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.close()
    leak = [{"type": "header", "format": "stintara-lmu-native-capture", "format_version": 1},
            {"type": "event", "seq": 1, "note": ".".join(["10", "20", "30", "40"])}]
    write_capture(capture_dir / "stray.jsonl.gz", leak)
    report = verify_directory(capture_dir)
    assert not report["directory_ok"]
    (orphan,) = report["orphans"]
    assert orphan["status"] == "unlisted_closed" and "privacy_findings" in orphan["problems"]


def test_verify_checks_sequence_across_files_and_sidecar_metadata(capture_dir):
    w = make_writer(capture_dir, rotate_bytes=2048)
    w.start()
    for i in range(300):
        while not w.submit(record(i)):
            pass
    w.close()
    assert verify_directory(capture_dir)["directory_ok"]
    sidecars = sorted(capture_dir.glob("*.meta.json"))
    assert len(sidecars) > 1
    meta = json.loads(sidecars[0].read_text())
    meta["records"]["frame_scoring"] += 1
    sidecars[0].write_text(json.dumps(meta))
    report = verify_directory(capture_dir)
    assert any(p.startswith("sidecar_manifest_mismatch:records") for f in report["runs"][0]["files"]
               for p in f["problems"])


def test_non_finite_value_is_dropped_without_killing_the_writer(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit({"type": "event", "kind": "bad", "value": math.inf})
    w.submit(record(2))
    assert w.close() == "complete" and w.healthy is True
    assert w.encode_errors["event"] == 1 and w.drops["event"] == 1 and w.written["frame_scoring"] == 1
    assert verify_directory(capture_dir)["directory_ok"]


def test_writer_that_does_not_stop_is_reported_as_failed(capture_dir):
    release = threading.Event()

    class Blocking:
        def __init__(self, path, mode):
            self._f = open(path, mode)

        def write(self, data):
            release.wait(5)
            return self._f.write(data)

        def __getattr__(self, name):
            return getattr(self._f, name)

    w = make_writer(capture_dir, opener=Blocking)
    w.start()
    w.submit(record(1))
    assert w.close(timeout=0.3) == "failed" and w.failure == "writer_timeout"
    release.set()
    w._thread.join(5)
    assert w._file is None  # the late-finishing writer released its file handle


def test_sidecar_failure_keeps_the_real_file_name_in_the_manifest(capture_dir, monkeypatch):
    from tools.lmu_native_probe import capture as cap
    real = cap._atomic_json

    def flaky(path, payload):
        if path.name.endswith(".meta.json"):
            raise OSError(5, "sidecar write failed")
        return real(path, payload)

    monkeypatch.setattr(cap, "_atomic_json", flaky)
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    assert w.close() == "failed"
    manifest = json.loads((capture_dir / "run-test.manifest.json").read_text())
    (entry,) = manifest["files"]
    assert entry["name"] == "run-test-0001.jsonl.gz" and (capture_dir / entry["name"]).exists()
    assert sum(w.drops.values()) == 0  # the record itself was persisted: not a drop
    assert not list(capture_dir.glob("*.partial"))


def test_final_manifest_failure_is_reported(capture_dir, monkeypatch):
    from tools.lmu_native_probe import capture as cap
    real = cap._atomic_json
    state = {"closing": False}

    def flaky(path, payload):
        if state["closing"] and path.name.endswith(".manifest.json") and payload.get("status") != "running" \
                and "ended_utc" in payload:
            raise OSError(5, "manifest write failed")
        return real(path, payload)

    monkeypatch.setattr(cap, "_atomic_json", flaky)
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    state["closing"] = True
    assert w.close() == "failed" and w.failure == "manifest_write_error"


# ---- loop, CLI, network freedom -----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.001)


def test_run_loop_waits_never_creates_and_reopens(capture_dir):
    world = World()
    clock = FakeClock()
    attempts = {"n": 0}

    def open_source():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise MappingUnavailable("not_found", 2)
        return BufferSource(world.image)

    writer = make_writer(capture_dir, clock=clock)
    writer.start()
    engine = Engine(pseudo())
    lines = []
    reason = run(open_source, writer, engine, threading.Event(), stale_s=1.0, reopen_s=0.5, status_s=0.5,
                 max_duration_s=4.0, clock=clock, sleep=clock.sleep, out=lines.append)
    assert reason == "max_duration"
    writer.close()
    text = "\n".join(lines)
    assert "mapping unavailable: not_found" in text and "never creates" in text
    assert "mapping opened" in text and "data stale" in text and "mapping reopened" in text
    assert attempts["n"] >= 4


def test_output_must_stay_in_private_directory():
    assert cli.output_directory(None).is_relative_to(cli.private_root().resolve())
    with pytest.raises(ValueError):
        cli.output_directory("../outside")
    with pytest.raises(ValueError):
        cli.output_directory(str(Path(cli.private_root()).parent / "elsewhere"))


def test_invalid_arguments_are_rejected():
    lines = []
    assert cli.main(["run", "--rate-hz", "0"], out=lines.append) == 2


FORBIDDEN_IMPORTS = {"socket", "http", "urllib", "ssl", "asyncio", "websockets", "requests", "ftplib", "smtplib",
                     "xmlrpc", "subprocess", "mmap"}
FORBIDDEN_TEXT = ("CreateFileMapping", "FILE_MAP_WRITE", "FILE_MAP_ALL_ACCESS", "OpenEvent", "OpenProcess",
                  "SharedMemoryLock", "HoldEvent", "DataEvent", "WriteProcessMemory", "LoadLibrary")


def test_probe_sources_are_network_free_and_never_create_or_lock():
    files = sorted(PACKAGE.glob("*.py"))
    assert files
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] not in FORBIDDEN_IMPORTS, (path.name, name)
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("#", '"', "*")))
        for word in FORBIDDEN_TEXT:
            assert word not in code, (path.name, word)


def test_engine_runs_with_sockets_disabled(monkeypatch, capture_dir):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    test_engine_end_to_end_lap_and_crossing()
    test_capture_rotation_compression_checksums_and_verify(capture_dir)


# ---- review fixes (Codex round 1) ---------------------------------------------------------------------------------

def test_nonboolean_player_flag_and_negative_clock_are_rejected():
    w = World()
    e = Engine(pseudo())
    drive(w, e, 15)
    w.obj.telemetry.playerHasVehicle = 255
    records = drive(w, e, 5, start=1.0)
    assert [r for r in records if r["type"] == "frame_rejected" and "player_has_vehicle_not_boolean" in r["reasons"]]
    assert not [r for r in records if r["type"] == "frame_telemetry_player"]
    w.obj.telemetry.playerHasVehicle = 1
    w.tel(0).mElapsedTime = -5.0
    records = e.process(BufferSource(w.image), 2.0) + e.process(BufferSource(w.image), 2.02)
    assert [r for r in records if r["type"] == "frame_rejected" and "telemetry_clock_implausible" in r["reasons"]]
    assert not [r for r in records if r["type"] == "frame_telemetry_player"]


def test_free_form_text_with_paths_or_addresses_is_redacted():
    w = World()
    w.veh(0).mVehicleName = b"/srv/private/operator"
    w.veh(1).mVehicleName = b"fe80::1ff:fe23:4567:890a"
    w.veh(2).mVehicleName = b"#7 Team A/B"
    _, vehicles, _, _ = decode.scoring(w.image(), pseudo())
    assert [v["vehicle_name"] for v in vehicles] == ["[redacted]", "[redacted]", "#7 Team A/B"]


def test_rejected_scoring_breaks_lap_continuity_and_player_association():
    w = World()
    e = Engine(pseudo(), settle_s=0)
    drive(w, e, 20)
    w.info.mNumVehicles = 500
    records = drive(w, e, 15, start=1.0)
    assert not [r for r in records if r["type"] == "frame_telemetry_player"]  # no player from stale scoring
    w.info.mNumVehicles = 3
    for slot in range(3):
        w.veh(slot).mTotalLaps = 2
    records = drive(w, e, 15, start=2.0)
    assert not [r for r in records if r.get("kind") == "lap_completed"]


def test_pending_lap_keeps_its_own_generation_on_session_change():
    w = World()
    e = Engine(pseudo(), settle_s=5.0)
    drive(w, e, 20)
    for slot in range(3):
        w.veh(slot).mTotalLaps = 2
    drive(w, e, 15, start=1.0)
    w.info.mSession = 5
    w.info.mCurrentET = 1.0
    records = drive(w, e, 15, start=2.0)
    flushed = [r for r in records if r.get("kind") == "lap_completed"]
    assert flushed and all(r["gen"] == 1 and r["settled"] is False for r in flushed)
    assert [r for r in records if r.get("kind") == "session_changed" and r["gen"] == 2]


def test_finish_status_is_latched():
    t = LapTracker(settle_s=0)
    t.update([car(laps=10, finish=1)], 1.0)
    t.update([car(laps=10, finish=0)], 1.2)
    ev = t.update([car(laps=11, finish=0)], 1.4)
    assert laps_of(ev) == [] and laps_of(ev, "post_finish_lap_counter")


def test_crossing_with_extreme_clocks_has_finite_derived_values():
    c = PlayerCrossing()
    frame = {"elapsed_time": 1e308, "lap_number": 1, "lap_start_et": 0.0, "fuel_l": 1.0, "virtual_energy": 0.5,
             "lap_invalidated": 0, "in_pit_lane": False, "speed_ms": 1.0, "current_sector_raw": 0}
    c.update(1, 1, 1, frame)
    ev = c.update(1, 1, 1, dict(frame, elapsed_time=-1e308, lap_number=2))
    json.dumps(ev, allow_nan=False)
    assert ev["bracket_s"] is None and ev["bracket_ok"] is False


# ---- review fixes (Codex round 2) ---------------------------------------------------------------------------------

def test_privacy_gap_cases_and_no_false_positives():
    from tools.lmu_native_probe.privacy import looks_private
    for private in ("[fd00::1234]:64297", "/private path/operator/log", "fd00::1", "2001:db8::1"):
        assert looks_private(private), private
    for fine in ("10:20:30", "Hypercar #7", "#7 Team A/B", "Circuit de la Sarthe", "LMGT3", "12:34"):
        assert not looks_private(fine), fine


def test_finish_latch_survives_a_rejected_frame():
    w = World()
    e = Engine(pseudo(), settle_s=0)
    w.veh(0).mFinishStatus = 1
    drive(w, e, 15)
    w.info.mNumVehicles = 500
    drive(w, e, 15, start=1.0)
    w.info.mNumVehicles = 3
    w.veh(0).mFinishStatus = 0
    drive(w, e, 15, start=2.0)
    w.veh(0).mTotalLaps = 2
    records = drive(w, e, 15, start=3.0)
    assert not [r for r in records if r.get("kind") == "lap_completed"]


def test_redacted_names_do_not_hide_identity_changes():
    t = LapTracker(settle_s=0)
    a = car(vid=5, laps=3, name="[redacted]")
    b = car(vid=5, laps=4, name="[redacted]")
    a["identity"], b["identity"] = "h:old", "h:new"
    t.update([a], 1.0)
    ev = t.update([b], 1.2)
    assert laps_of(ev) == [] and laps_of(ev, "vehicle_identity_changed")


def test_verify_rejects_unsafe_manifest_names(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.close()
    path = capture_dir / "run-test.manifest.json"
    manifest = json.loads(path.read_text())
    manifest["files"][0]["name"] = chr(92) * 2 + "server" + chr(92) + "share" + chr(92) + "x.jsonl.gz"
    path.write_text(json.dumps(manifest))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"] and report["runs"][0]["files"][0]["problems"] == ["invalid_file_name"]
    manifest["files"][0]["name"] = "../x.jsonl.gz"
    path.write_text(json.dumps(manifest))
    assert verify_directory(capture_dir)["runs"][0]["files"][0]["problems"] == ["invalid_file_name"]


def test_uncompressed_size_metadata_is_measured(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.close()
    for path in (capture_dir / "run-test.manifest.json", *capture_dir.glob("*.meta.json")):
        data = json.loads(path.read_text())
        target = data["files"][0] if "files" in data else data
        target["bytes_uncompressed"] = -1
        path.write_text(json.dumps(data))
    problems = verify_directory(capture_dir)["runs"][0]["files"][0]["problems"]
    assert "metadata_mismatch:bytes_uncompressed" in problems


def test_non_finite_options_are_rejected():
    for option in ("--max-minutes", "--stale-seconds", "--rate-hz"):
        lines = []
        assert cli.main(["run", option, "inf"], out=lines.append) == 2


def test_counter_updates_are_not_lost_under_contention(capture_dir):
    w = make_writer(capture_dir)

    def hammer():
        for _ in range(5000):
            w._bump(w.drops, "x")

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert w.drops["x"] == 20000


# ---- review fixes (Codex round 3) ---------------------------------------------------------------------------------

def test_privacy_gate_covers_rooted_and_embedded_paths():
    from tools.lmu_native_probe.privacy import looks_private
    for private in (chr(92) + "Users" + chr(92) + "Synthetic User" + chr(92) + "private.dat", "path:/srv/private/capture"):
        assert looks_private(private), private


def test_identity_fingerprint_uses_raw_bytes():
    w = World()
    w.veh(0).mVehicleName = b"#1 Team \xe4"
    a = decode.scoring(w.image(), pseudo())[1][0]
    w.veh(0).mVehicleName = b"#1 Team \xf6"
    b = decode.scoring(w.image(), pseudo())[1][0]
    assert a["vehicle_name"] == b["vehicle_name"] and a["identity"] != b["identity"]


def test_vehicle_replacement_and_lost_association_reset_the_crossing_baseline():
    c = PlayerCrossing()
    frame = {"elapsed_time": 10.0, "lap_number": 1, "lap_start_et": 0.0, "fuel_l": 1.0, "virtual_energy": 0.5,
             "lap_invalidated": 0, "in_pit_lane": False, "speed_ms": 1.0, "current_sector_raw": 0}
    c.update(5, 1, 1, frame, identity="h:a")
    assert c.update(5, 1, 1, dict(frame, elapsed_time=10.02, lap_number=2), identity="h:b") is None


def test_post_finish_flag_belongs_to_the_resolved_vehicle():
    w = World()
    e = Engine(pseudo())
    w.veh(1).mFinishStatus = 1  # another car finished; the player has not
    records = drive(w, e, 15)
    tel = [r for r in records if r["type"] == "frame_telemetry_player"]
    assert tel and tel[-1]["post_finish"] is False
    w.veh(0).mFinishStatus = 1
    records = drive(w, e, 15, start=1.0)
    assert [r for r in records if r["type"] == "frame_telemetry_player"][-1]["post_finish"] is True


def test_close_succeeds_with_a_full_queue_after_a_stalled_write(capture_dir):
    release = threading.Event()

    class Blocking:
        def __init__(self, path, mode):
            self._f = open(path, mode)

        def write(self, data):
            release.wait(5)
            return self._f.write(data)

        def __getattr__(self, name):
            return getattr(self._f, name)

    w = make_writer(capture_dir, opener=Blocking, queue_size=2)
    w.start()
    for i in range(10):
        w.submit(record(i))
    assert w.close(timeout=0.3) == "failed"
    release.set()
    w._thread.join(5)
    assert not w._thread.is_alive() and w._file is None


# ---- review fixes (Codex round 4) ---------------------------------------------------------------------------------

def test_privacy_gate_covers_single_component_root_paths():
    from tools.lmu_native_probe.privacy import looks_private
    assert looks_private("/private.txt") and looks_private(chr(92) + "private.txt")
    assert not looks_private("#7 Team A/B") and not looks_private("LMGT3")


def test_exhausted_scoring_witness_breaks_lap_baselines():
    w = World()
    e = Engine(pseudo(), settle_s=0)
    drive(w, e, 20)
    a = w.image()
    w.advance()
    b = w.image()
    torn = BufferSource(scripted(lambda i: a if i % 2 == 0 else b))
    records = e.process(torn, 1.0)
    assert [r for r in records if r.get("kind") == "continuity_break"]
    for slot in range(3):
        w.veh(slot).mTotalLaps = 2
    records = drive(w, e, 15, start=2.0)
    assert not [r for r in records if r.get("kind") == "lap_completed"]


def test_negative_lap_counter_creates_no_lap():
    t = LapTracker(settle_s=0)
    t.update([car(laps=-1)], 1.0)
    assert laps_of(t.update([car(laps=0)], 1.2)) == []


def test_shutdown_flushes_pending_laps_unsettled():
    e = Engine(pseudo(), settle_s=5.0)
    w = World()
    drive(w, e, 20)
    for slot in range(3):
        w.veh(slot).mTotalLaps = 2
    drive(w, e, 15, start=1.0)
    flushed = [r for r in e.flush(2.0) if r.get("kind") == "lap_completed"]
    assert flushed and all(r["settled"] is False and r["flush_reason"] == "shutdown" for r in flushed)


def test_pending_lap_does_not_absorb_a_later_counter():
    t = LapTracker(settle_s=1.0)
    t.update([car(laps=1, last=80.0)], 1.0)
    t.update([car(laps=2, last=80.0)], 1.2)
    ev = t.update([car(laps=4, last=95.0)], 1.4)
    lap2 = [e for e in laps_of(ev) if e["lap_to"] == 2]
    assert lap2 and lap2[0]["settled"] is False and lap2[0]["last_lap_time"] == 80.0
    assert laps_of(ev, "lap_counter_jump")


# ---- review fixes (Codex round 5) ---------------------------------------------------------------------------------

def test_embedded_single_component_root_paths_are_caught():
    from tools.lmu_native_probe.privacy import looks_private
    assert looks_private("note /private.txt") and looks_private("note " + chr(92) + "private.txt")
    assert not looks_private("Hypercar / LMGT3")


def test_finish_evidence_from_a_negative_counter_row_is_kept():
    t = LapTracker(settle_s=0)
    t.update([car(laps=10)], 1.0)
    t.update([car(laps=-1, finish=1)], 1.2)
    t.update([car(laps=10)], 1.4)
    ev = t.update([car(laps=11)], 1.6)
    assert laps_of(ev) == [] and laps_of(ev, "post_finish_lap_counter")


def test_bracketed_and_angle_delimited_paths_are_caught():
    from tools.lmu_native_probe.privacy import looks_private
    slash, back = chr(47), chr(92)
    for text in (f"note[{slash}srv{slash}private{slash}capture]", f"note[{back}Users{back}Synthetic{back}capture]",
                 f"x{{{slash}srv{slash}private}}", f"<{slash}srv{slash}private>", f"a|{slash}srv{slash}private{slash}b"):
        assert looks_private(text), text
        assert scan_record({"v": text})
        assert decode.text(text.encode()) == "[redacted]"
    assert not looks_private("Team [PRO/AM] #7") and not looks_private("Hypercar [ LMGT3 ]")


def _complete_run(capture_dir, count=5):
    w = make_writer(capture_dir)
    w.start()
    for i in range(count):
        w.submit(record(i))
    assert w.close() == "complete"
    (manifest_path,) = capture_dir.glob("*.manifest.json")
    return manifest_path, json.loads(manifest_path.read_text())


def test_verify_reconciles_run_level_accounting(capture_dir):
    manifest_path, manifest = _complete_run(capture_dir)
    assert verify_directory(capture_dir)["directory_ok"]
    inflated = dict(manifest, records_written=manifest["records_written"] + 100,
                    records_submitted=manifest["records_submitted"] + 100)
    manifest_path.write_text(json.dumps(inflated))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"] and "records_written_mismatch" in report["runs"][0]["problems"]
    manifest_path.write_text(json.dumps(dict(manifest, records_submitted=manifest["records_submitted"] + 3)))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"] and "records_submitted_unreconciled" in report["runs"][0]["problems"]
    manifest_path.write_text(json.dumps(dict(manifest, records_written="many")))
    assert "accounting_fields_invalid" in verify_directory(capture_dir)["runs"][0]["problems"]
    manifest_path.write_text(json.dumps(dict(manifest, files=[], records_written=0)))
    assert not verify_directory(capture_dir)["directory_ok"]


def test_verify_accounts_for_counted_drops(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.submit({"type": "event", "kind": "bad", "value": math.inf})
    w.submit(record(2))
    assert w.close() == "complete"
    assert verify_directory(capture_dir)["directory_ok"]


def test_status_line_reports_the_current_player_state():
    from tools.lmu_native_probe.probe import status_line
    health = {"mapping": "open", "game_version": None, "gen": 1, "seg": 0, "stats": {}, "witness_retry_rate": 0.0,
              "player_states": {"driving": 5000, "no_vehicle": 1}, "player_state": "no_vehicle",
              "writer": {"drops_total": 0, "bytes_compressed": 0, "write_rate_bytes_per_s": 0.0}}
    assert "player=no_vehicle" in status_line(health)
    assert "player=-" in status_line(dict(health, player_state=None))


def test_packaged_verify_hint_uses_the_powershell_relative_form(monkeypatch, tmp_path):
    lines = []
    monkeypatch.setattr(cli.sys, "frozen", True, raising=False)
    monkeypatch.setattr(cli, "private_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "run", lambda *a, **k: "operator_stop")
    assert cli.main(["run", "--min-free-mb", "0"], out=lines.append) == 0
    expected = "[probe] verify with: " + chr(46) + chr(92) + "StintaraLmuNativeProbe.exe verify"
    assert any(line.startswith(expected) for line in lines)


def test_path_detection_does_not_depend_on_a_delimiter_whitelist():
    from tools.lmu_native_probe.privacy import looks_private
    slash, tick, back = chr(47), chr(96), chr(92)
    for text in (f"note{tick}{slash}srv{slash}private{slash}capture{tick}", f"x→{slash}srv{slash}private{slash}y",
                 f"a {slash}srv{slash}p{slash}q", f"[{back}Users{back}Synthetic{back}capture]", f"~{slash}srv{slash}x{slash}"):
        assert looks_private(text), text
        assert decode.text(text.encode()) == "[redacted]"
    for benign in ("AM/PRO/GT3", "Hypercar / LMGT3", "Team 7 (A/B)", "v1.2/3", "LMP2-Elite/Pro"):
        assert not looks_private(benign), benign


def test_verify_rejects_submitted_below_highest_sequence(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    w.submit({"type": "event", "kind": "bad", "value": math.inf})  # counted drop: seq 2 never persists
    w.submit(record(3))
    assert w.close() == "complete"
    (manifest_path,) = capture_dir.glob("*.manifest.json")
    manifest = json.loads(manifest_path.read_text())
    assert verify_directory(capture_dir)["directory_ok"]
    assert manifest["records_submitted"] == 3 and manifest["drops_total"] == 1
    manifest_path.write_text(json.dumps(dict(manifest, records_submitted=2)))  # below the highest persisted seq
    report = verify_directory(capture_dir)
    assert not report["directory_ok"] and "records_submitted_unreconciled" in report["runs"][0]["problems"]


def state(engine, now):
    return engine.health(now, {}, "open")["player_state"]


def test_current_player_state_drops_to_unavailable_when_telemetry_is_unusable():
    w = World()
    e = Engine(pseudo())
    drive(w, e, 15)
    assert state(e, 5.0) == "driving"
    w.obj.telemetry.playerHasVehicle = 255
    drive(w, e, 3, start=1.0)
    assert state(e, 6.0) == "telemetry_unavailable"
    w.obj.telemetry.playerHasVehicle = 1
    drive(w, e, 15, start=2.0)
    assert state(e, 7.0) == "driving"
    e.break_continuity(8.0, "test")
    assert state(e, 8.0) == "telemetry_unavailable"


def test_discarded_characters_and_embedded_steam_ids_do_not_hide_private_values():
    slash, back = chr(47), chr(92)
    steam = "7656119" + "0000012345"
    for text in (f"note {slash}srv{slash}private{slash}capture", f"x	{back}Users{back}Synthetic{back}capture",
                 f"Team_{steam}", f"ID{steam}", f"{steam}x"):
        assert decode.text(text.encode()) == "[redacted]", text
        assert scan_record({"v": text}), text
    assert decode.text(("Car " + steam + "0").encode()) == "Car " + steam + "0"  # 18 digits: not a Steam ID


def test_addresses_adjacent_to_letters_are_still_found():
    from tools.lmu_native_probe.privacy import looks_private
    v4 = ".".join(["203", "0", "113", "42"])
    v6 = ":".join(["2001", "db8", "", "1"])
    for text in (f"Team_{v4}", f"ID{v4}", f"{v4}x", f"ID{v6}", f"Team_{v6}", f"x{v6}y"):
        assert looks_private(text), text
        assert decode.text(text.encode()) == "[redacted]", text
        assert scan_record({"v": text}), text
    for benign in ("Lap 12:34:56", "Car 7: Team A", "v1.2.3", "1:23.456", "GT3 #5: Pro"):
        assert not looks_private(benign), benign


def test_ipv6_substrings_keys_tuples_and_oversized_strings_fail_closed():
    import time

    from tools.lmu_native_probe.privacy import looks_private
    v6 = ":".join(["2001", "db8", "", "1"])
    for text in (v6 + "abcd", "ab" + v6 + "cd", f"[{v6}]:64297", "z" * 80 + v6 + "q" * 80):
        assert looks_private(text), text
        assert scan_record({"v": text}), text
    private = chr(47) + "srv" + chr(47) + "private" + chr(47) + "x"
    assert scan_record({private: 1}) and scan_record({"ok": (private,)}) and scan_record({"ok": [(1, private)]})
    findings = scan_record({private: 1})
    assert all(private not in where for where, _ in findings)  # a private key is never echoed into reports
    assert ("$.ok#key", "oversized_string") not in scan_record({"ok": 1})
    assert any(what == "oversized_string" for _, what in scan_record({"v": "a" * 5000}))
    assert any(what == "unsupported_type" for _, what in scan_record({"v": {1, 2}}))
    assert any(what == "unsupported_type" for _, what in scan_record({"v": b"bytes"}))
    for hostile in ("a" * 2000, ":" * 2000, "f:" * 1000, "1." * 1000):
        started = time.perf_counter()
        scan_record({"v": hostile})
        assert time.perf_counter() - started < 1.0


def _plain_run(capture_dir):
    w = make_writer(capture_dir)
    w.start()
    for i in range(3):
        w.submit(record(i))
    assert w.close() == "complete"
    return w


def test_verify_scans_metadata_duplicates_and_bookkeeping_names(capture_dir):
    private = chr(47) + "srv" + chr(47) + "private" + chr(47) + "x"
    steam = "7656119" + "0000012345"
    _plain_run(capture_dir)
    (manifest_path,) = capture_dir.glob("*.manifest.json")
    manifest = json.loads(manifest_path.read_text())
    assert verify_directory(capture_dir)["directory_ok"]
    manifest_path.write_text(json.dumps(dict(manifest, note=private)))
    assert not verify_directory(capture_dir)["directory_ok"]
    manifest_path.write_text(json.dumps(manifest))
    (sidecar,) = list(capture_dir.glob("*.meta.json"))[:1]
    meta = json.loads(sidecar.read_text())
    sidecar.write_text(json.dumps(dict(meta, note=steam)))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"]
    sidecar.write_text(json.dumps(meta))
    assert verify_directory(capture_dir)["directory_ok"]
    stray = capture_dir / "stray.jsonl.gz.meta.json"
    stray.write_text(json.dumps({"note": private}))
    report = verify_directory(capture_dir)
    assert not report["directory_ok"] and any(o["status"] == "unlisted_sidecar" for o in report["orphans"])
    stray.unlink()
    manifest_path.write_text('{"status": "complete", "status": "x"}')  # duplicate member
    assert not verify_directory(capture_dir)["directory_ok"]


def test_verify_scans_duplicate_members_and_reserved_names_in_records(capture_dir):
    private = chr(47) + "srv" + chr(47) + "private" + chr(47) + "x"
    header = {"type": "header", "format": "stintara-lmu-native-capture", "format_version": 1}
    duplicate = (b'{"type": "event", "seq": 1, "note": "' + private.encode() + b'", "note": "safe"}\n')
    capture_dir.mkdir(parents=True, exist_ok=True)
    path = capture_dir / "dup.jsonl.gz"
    with gzip.open(path, "wb") as handle:
        handle.write(json.dumps(header).encode() + b"\n" + duplicate)
    from tools.lmu_native_probe.verify import verify_file
    assert not verify_file(path)["ok"]
    for name in ("__bytes__", "__truncated__"):
        write_capture(path, [header, {"type": "event", "seq": 1, name: private}])
        result = verify_file(path)
        assert not result["ok"] and result["privacy_findings"], name


def test_finding_paths_never_echo_private_keys():
    steam = "7656119" + "0000012345"
    findings = scan_record({steam: 1, "fine": {"x": 1}})
    assert findings and all(steam not in where for where, _ in findings)


def test_verifier_rejects_null_tails_missing_checksums_and_sequences(capture_dir):
    from tools.lmu_native_probe.verify import verify_file
    private = chr(47) + "srv" + chr(47) + "private" + chr(47) + "x"
    header = {"type": "header", "format": "stintara-lmu-native-capture", "format_version": 1}
    capture_dir.mkdir(parents=True, exist_ok=True)
    path = capture_dir / "x.jsonl.gz"
    write_capture(path, [header, {"type": "event", "seq": 1}])
    with gzip.open(path, "ab") as handle:
        handle.write(b"null\n" + json.dumps({"type": "event", "seq": 2, "note": private}).encode() + b"\n")
    result = verify_file(path)
    assert not result["ok"] and "record_not_an_object" in result["problems"] and result["privacy_findings"]
    write_capture(path, [header, {"type": "event"}, {"type": "event", "seq": True}, {"type": "event", "seq": 0}])
    problems = verify_file(path)["problems"]
    assert "missing_sequence" in problems and "sequence_invalid" in problems
    for hostile in ({"type": []}, {"type": "event", "seq": "1"}, {"type": "event", "seq": [1]}):
        write_capture(path, [header, hostile])
        assert not verify_file(path)["ok"]  # reported, never raised
    write_capture(path, [header])
    assert "missing_or_invalid_sha256" in verify_file(path, expected={"records": {}})["problems"]
    assert "missing_or_invalid_sha256" in verify_file(path, expected={"sha256": "nothex"})["problems"]


def test_verify_directory_reports_malformed_manifests_without_raising(capture_dir):
    _plain_run(capture_dir)
    (manifest_path,) = capture_dir.glob("*.manifest.json")
    manifest = json.loads(manifest_path.read_text())
    for bad in (dict(manifest, files=None), dict(manifest, files=[None]), dict(manifest, files="x")):
        manifest_path.write_text(json.dumps(bad))
        assert not verify_directory(capture_dir)["directory_ok"]
    entries = manifest["files"]
    for removed in ("sha256",):
        stripped = [{k: v for k, v in e.items() if k != removed} for e in entries]
        manifest_path.write_text(json.dumps(dict(manifest, files=stripped)))
        for sidecar in capture_dir.glob("*.meta.json"):
            meta = json.loads(sidecar.read_text())
            meta.pop(removed, None)
            sidecar.write_text(json.dumps(meta))
        assert not verify_directory(capture_dir)["directory_ok"]


def test_steam_id_range_covers_the_whole_individual_range():
    from tools.lmu_native_probe.privacy import looks_private
    for steam in ("76561190000000000", "76561197960265728", "76561202255233023"):
        assert looks_private(f"Name {steam}") and scan_record({"v": steam}) and scan_record({"v": int(steam)}), steam
    assert not looks_private("Car 76561203000000000") and not looks_private("12345678901234567")


def test_verifier_rejects_invalid_status_and_inconsistent_drops_and_deep_nesting(capture_dir):
    from tools.lmu_native_probe.verify import verify_file
    _plain_run(capture_dir)
    (manifest_path,) = capture_dir.glob("*.manifest.json")
    manifest = json.loads(manifest_path.read_text())
    assert verify_directory(capture_dir)["directory_ok"]
    for bad in (dict(manifest, status=None), dict(manifest, status=[]), dict(manifest, status="done"),
                dict(manifest, drops_total=999), dict(manifest, drops={"event": 5}),
                dict(manifest, drops={"event": -1}, drops_total=-1)):
        manifest_path.write_text(json.dumps(bad))
        assert not verify_directory(capture_dir)["directory_ok"], bad
    manifest_path.write_text("[" * 5000 + "]" * 5000)
    assert not verify_directory(capture_dir)["directory_ok"]
    manifest_path.write_text(json.dumps(manifest))
    (sidecar,) = list(capture_dir.glob("*.meta.json"))[:1]
    sidecar.write_text("[" * 5000 + "]" * 5000)
    assert not verify_directory(capture_dir)["directory_ok"]
    assert not verify_file(next(capture_dir.glob("*.jsonl.gz")), expected=[])["ok"]


def test_rejected_footer_fails_the_run_instead_of_reporting_a_complete_capture(capture_dir, monkeypatch):
    from tools.lmu_native_probe import capture as capture_module
    real = capture_module.scan_record
    monkeypatch.setattr(capture_module, "scan_record",
                        lambda rec: [("$", "forced")] if rec.get("type") == "footer" else real(rec))
    w = make_writer(capture_dir)
    w.start()
    w.submit(record(1))
    status = w.close()
    assert status == "failed" and w.failure == "write_error"
    manifest = json.loads(next(capture_dir.glob("*.manifest.json")).read_text())
    assert manifest["status"] == "failed"
    assert not [f for f in manifest["files"] if f["status"] == "complete"]
    (run,) = verify_directory(capture_dir)["runs"]
    assert run["status"] == "failed" and all(f["status"] == "aborted" for f in run["files"])


def test_late_write_error_after_close_timeout_still_refreshes_the_manifest(capture_dir):
    release = threading.Event()

    class FailsLate:
        def __init__(self, path, mode):
            self._f = open(path, mode)

        def write(self, data):
            release.wait(5)
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._f, name)

    w = make_writer(capture_dir, opener=FailsLate)
    w.start()
    w.submit(record(1))
    assert w.close(timeout=0.3) == "failed"
    release.set()
    w._thread.join(5)
    assert w.failure == "disk_full" and w._file is None
    manifest = json.loads(next(capture_dir.glob("*.manifest.json")).read_text())
    assert manifest["status"] == "failed" and manifest["stop_reason"] == "disk_full"
    assert manifest["files"] and manifest["files"][0]["status"] == "aborted"
    assert manifest["drops_total"] >= 1


def test_manifest_finalisation_is_serialised_between_close_and_a_late_worker(capture_dir, monkeypatch):
    from tools.lmu_native_probe import capture as cap
    release = threading.Event()
    inside, overlap = [0], []

    class FailsLate:
        def __init__(self, path, mode):
            self._f = open(path, mode)

        def write(self, data):
            release.wait(5)
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._f, name)

    real = cap._atomic_json

    def observed(path, payload):
        if str(path).endswith(".manifest.json"):
            inside[0] += 1
            overlap.append(inside[0])
            release.set()  # let the worker race the caller's own manifest write
            threading.Event().wait(0.2)
            real(path, payload)
            inside[0] -= 1
        else:
            real(path, payload)

    w = make_writer(capture_dir, opener=FailsLate)
    w.start()
    w.submit(record(1))
    monkeypatch.setattr(cap, "_atomic_json", observed)
    assert w.close(timeout=0.3) == "failed"
    w._thread.join(5)
    assert max(overlap) == 1  # never two manifest writers at the same time
    manifest = json.loads(next(capture_dir.glob("*.manifest.json")).read_text())
    assert manifest["status"] == "failed" and manifest["files"]


def test_steam2_and_steam3_identifiers_are_redacted():
    from tools.lmu_native_probe.privacy import looks_private
    for text in ("STEAM_0:1:6172", "steam_1:0:12345", "[U:1:12345]", "Team [U:1:12345:2]", "U:1:12345"):
        assert looks_private(text), text
        assert decode.text(text.encode()) == "[redacted]", text
        assert scan_record({"v": text}), text
    for benign in ("Lap 1:23:45", "Pro/Am [GT3]", "U2 Racing", "Q:3 lap", "Team U:A"):
        assert not looks_private(benign), benign


def test_a_sampling_gap_breaks_lap_baselines():
    w = World()
    e = Engine(pseudo(), settle_s=0.0, gap_s=5.0)
    drive(w, e, 20)
    before = e.session.seg
    w.info.mCurrentET += 0.2  # the game was paused while the probe process was suspended
    records = e.process(BufferSource(w.image), 40.0)
    assert e.session.seg == before + 1 and e.rejections["sampling_gap"] == 1
    assert not [r for r in records if r["type"] == "event" and r.get("kind") == "lap_completed"]


def test_manifest_lock_wait_is_bounded(capture_dir):
    w = make_writer(capture_dir)
    w.manifest_lock_timeout_s = 0.2
    w.start()
    w.submit(record(1))
    held, done = threading.Event(), threading.Event()

    def hold():
        with w._manifest_lock:
            held.set()
            done.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    started = time.monotonic()
    assert w.close(timeout=2.0) == "failed"
    assert time.monotonic() - started < 3.0 and w.failure in ("writer_timeout", "manifest_write_error")
    done.set()
    holder.join(5)
