"""Snapshot processing engine and the polling loop.

``Engine.process`` is pure with respect to I/O: it turns one witness-bracketed snapshot into capture records. The
``run`` loop owns the mapping lifecycle: wait (never create) while the mapping is missing, release it when the data
goes stale so the game can drop it after exit, and reopen with an explicit continuity event.
"""
import platform
import sys
import time
from collections import Counter
from datetime import datetime, timezone

from . import decode
from .decode import ET_LIMIT
from .layout import DATA_END, MAX_VEHICLES, OBJECT_SIZE, OFF_SCORING_ET, layout_fingerprint, verify_layout
from .shm import MappingUnavailable, read_snapshot
from .tracking import LapTracker, PlayerCrossing, SessionMonitor, resolve_player
from .version import PROBE_VERSION


def _identity(v):
    return v.get("identity") or v["vehicle_name"]


def _vehicle_key(v):
    return v["id"], _identity(v)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Engine:
    def __init__(self, pseudo, field_interval_s=1.0, telemetry_interval_s=0.0, gap_s=2.0, settle_s=1.0,
                 max_bracket_s=0.5, retries=5):
        self.pseudo = pseudo
        self.field_interval_s = field_interval_s
        self.telemetry_interval_s = telemetry_interval_s
        self.retries = retries
        self.session = SessionMonitor(gap_s=gap_s)
        self.laps = LapTracker(settle_s=settle_s, absence_s=gap_s)
        self.crossing = PlayerCrossing(max_bracket_s=max_bracket_s)
        self.stats = Counter()
        self.player_states = Counter()
        self.current_player_state = None
        self.rejections = Counter()
        self.game_version = None
        self._events_raw = None
        self._last_scoring_et_bits = None
        self._last_player_elapsed = None
        self._last_player_write = -1e18
        self._last_field = -1e18
        self._vehicles = []  # latest valid scoring vehicles of the current segment
        self._vehicles_mono = None
        self.sampling_gap_s = gap_s  # the probe itself was not sampling (suspended process): no baseline spans it
        self._last_process_mono = None
        self.max_scoring_age_s = gap_s  # older scoring can no longer be used to resolve the player
        self._info = None
        self._player = None
        self._player_finish_seen = None  # (vehicle key, status) of the single scoring player row
        self._finish_by_vehicle = {}  # vehicle key -> latched finish status; kept through continuity breaks
        self.last_change_mono = None
        self.association = Counter()

    # ---- helpers --------------------------------------------------------------------------------------------------
    def _record(self, record_type, now, **payload):
        record = {"type": record_type, "t_mono": round(now, 6), "t_utc": utc_now(), "gen": self.session.gen,
                  "seg": self.session.seg}
        record.update(payload)
        return record

    def _event(self, now, event, scoring_et=None, telemetry_et=None):
        record = self._record("event", now, scoring_et=scoring_et, telemetry_et=telemetry_et)
        record.update(event)  # the event's own clock values (e.g. from_et/to_et, scoring_et) take precedence
        return record

    def flush(self, now):
        """Emit pending laps as unsettled (shutdown)."""
        return [self._event(now, e, scoring_et=e.get("obs_scoring_et")) for e in self.laps.reset("shutdown")]

    def break_continuity(self, now, reason):
        records = [self._event(now, e) for e in self.laps.reset(reason)]
        records.append(self._event(now, self.session.break_continuity(reason)))
        self.crossing.reset()
        self._vehicles = []
        self._last_scoring_et_bits = None
        self._last_player_elapsed = None
        self.current_player_state = "telemetry_unavailable"
        return records

    # ---- main entry -----------------------------------------------------------------------------------------------
    def process(self, source, now):
        snap = read_snapshot(source, self.retries)
        self.stats["snapshots"] += 1
        self.stats["witness_attempts"] += snap.attempts
        self.stats["witness_retries"] += snap.attempts - 1
        if not snap.scoring_consistent:
            self.stats["scoring_inconsistent"] += 1
        if not snap.telemetry_consistent:
            self.stats["telemetry_inconsistent"] += 1
        data = snap.data
        records = []
        if self._last_process_mono is not None and now - self._last_process_mono > self.sampling_gap_s:
            self.rejections["sampling_gap"] += 1
            records.extend(self.break_continuity(now, "sampling_gap"))
        self._last_process_mono = now

        version = decode.game_version(data)
        events_raw = decode.generic_events(data)
        if version != self.game_version or events_raw != self._events_raw:
            if self.game_version is not None and version != self.game_version:
                records.append(self._event(now, {"kind": "game_version_changed", "from": self.game_version,
                                                 "to": version}))
            self.game_version, self._events_raw = version, events_raw
            records.append(self._record("generic", now, game_version=version, events_raw=events_raw))

        scoring_et_bits = data[OFF_SCORING_ET:OFF_SCORING_ET + 8]
        if snap.scoring_consistent and scoring_et_bits != self._last_scoring_et_bits:
            records.extend(self._scoring(data, now, scoring_et_bits))
        elif not snap.scoring_consistent:
            self.rejections["scoring_witness"] += 1
            records.extend(self.break_continuity(now, "scoring_witness_exhausted"))  # no baseline spans the gap
        if snap.telemetry_consistent:
            records.extend(self._telemetry(data, now))
        else:
            self.rejections["telemetry_witness"] += 1
            self.current_player_state = "telemetry_unavailable"
            self.crossing.reset()
            self._last_player_elapsed = None
        return records

    def _scoring(self, data, now, et_bits):
        info, vehicles, structural, issues = decode.scoring(data, self.pseudo)
        if structural:
            self.rejections.update(structural)
            self.stats["scoring_rejected"] += 1
            records = self.break_continuity(now, "scoring_rejected")  # no tracking state survives a rejected frame
            records.append(self._record("frame_rejected", now, source="scoring", reasons=structural))
            return records
        records = []
        self._last_scoring_et_bits = et_bits
        self.last_change_mono = now
        et = info["current_et"]
        gen_before, seg_before = self.session.gen, self.session.seg
        session_events = self.session.update(info)
        if (self.session.gen, self.session.seg) != (gen_before, seg_before) and gen_before:
            reason = "generation" if self.session.gen != gen_before else "segment"
            if self.session.gen != gen_before:
                self._player_finish_seen = None
                self._finish_by_vehicle = {}
            for flushed in self.laps.reset(reason):
                record = self._event(now, flushed, scoring_et=flushed.get("obs_scoring_et"))
                record["gen"], record["seg"] = gen_before, seg_before  # the lap belongs to the state it was seen in
                records.append(record)
            self.crossing.reset()
        records.extend(self._event(now, e, scoring_et=et) for e in session_events)
        self._info, self._vehicles, self._vehicles_mono = info, vehicles, now
        self.stats["scoring_frames"] += 1
        records.append(self._record("frame_scoring", now, scoring_et=et, valid=True, info=info, vehicles=vehicles,
                                    issues=issues))
        records.extend(self._event(now, e, scoring_et=et) for e in self.laps.update(vehicles, et))
        for v in vehicles:
            if v["finish_status"] != 0:
                self._finish_by_vehicle[_vehicle_key(v)] = v["finish_status"]
        players = [v for v in vehicles if v["is_player"] == 1]
        if len(players) == 1:  # an ambiguous frame (several player rows) never feeds the player's finish state
            v = players[0]
            seen = self._player_finish_seen
            if seen is not None and seen[0] == _vehicle_key(v) and seen[1] != v["finish_status"]:
                records.append(self._event(now, {"kind": "player_finish_status_changed", "vehicle_id": v["id"],
                                                 "from": seen[1], "to": v["finish_status"]}, scoring_et=et))
            self._player_finish_seen = (_vehicle_key(v), v["finish_status"])
        else:
            self._player_finish_seen = None
        if any(r.get("kind") == "vehicle_identity_changed" for r in records):
            self.crossing.reset()
        return records

    def _telemetry(self, data, now):
        records = []
        header = decode.telemetry_header(data)
        reasons = []
        if header["active_vehicles"] > MAX_VEHICLES:
            reasons.append("active_vehicles_out_of_range")
        if header["player_has_vehicle"] not in (0, 1):
            reasons.append("player_has_vehicle_not_boolean")
        if reasons:
            self.rejections.update(reasons)
            self._player = None
            self.current_player_state = "telemetry_unavailable"
            self.crossing.reset()
            return [self._record("frame_rejected", now, source="telemetry", reasons=reasons)]
        ids = decode.telemetry_ids(data, header["active_vehicles"])
        if self._vehicles and now - self._vehicles_mono > self.max_scoring_age_s:
            self._vehicles = []  # stale: fail closed until fresh valid scoring arrives
            self.crossing.reset()
        if self._vehicles:
            scoring_ids = {v["id"] for v in self._vehicles}
            telemetry_ids = set(ids)
            self.association["matched"] += len(scoring_ids & telemetry_ids)
            self.association["scoring_only"] += len(scoring_ids - telemetry_ids)
            self.association["telemetry_only"] += len(telemetry_ids - scoring_ids)
        player = resolve_player(header, ids, self._vehicles) if self._vehicles else {
            "state": "telemetry_unavailable", "vehicle_id": None, "reason": "no_valid_scoring_frame"}
        self.player_states[player["state"]] += 1
        self.current_player_state = player["state"]
        player_identity = None
        if player["state"] in ("driving", "not_in_control"):
            player_identity = next((_identity(v) for v in self._vehicles if v["id"] == player["vehicle_id"]), None)
        else:
            self.crossing.reset()  # association lost: no bracket may bridge the gap
        previous = self._player
        if previous is None or (previous["state"], previous.get("vehicle_id")) != (player["state"],
                                                                                 player.get("vehicle_id")):
            event = {"kind": "player_state_changed", "from": previous and previous["state"], "to": player["state"],
                     "vehicle_id": player.get("vehicle_id"), "reason": player.get("reason"),
                     "control": player.get("control")}
            if previous and previous.get("vehicle_id") not in (None, player.get("vehicle_id")) \
                    and player.get("vehicle_id") is not None:
                event["player_changed"] = True
                self.crossing.reset()
            records.append(self._event(now, event))
        self._player = player

        if player["state"] in ("driving", "not_in_control"):
            issues = []
            frame = decode.telemetry_vehicle(data, player["telemetry_slot"], issues)
            elapsed = frame["elapsed_time"]
            if elapsed is None or not 0 <= elapsed <= ET_LIMIT:
                self.rejections["telemetry_clock_implausible"] += 1
                self.crossing.reset()
                self._player = None
                self.current_player_state = "telemetry_unavailable"
                records.append(self._record("frame_rejected", now, source="telemetry",
                                            reasons=["telemetry_clock_implausible"]))
            elif elapsed != self._last_player_elapsed:
                if self._last_player_elapsed is not None and elapsed < self._last_player_elapsed:
                    records.append(self._event(now, {"kind": "telemetry_clock_backwards",
                                                     "from": self._last_player_elapsed, "to": elapsed},
                                               telemetry_et=elapsed))
                self._last_player_elapsed = elapsed
                self.last_change_mono = now
                crossing = self.crossing.update(player["vehicle_id"], self.session.gen, self.session.seg, frame,
                                                identity=player_identity)
                if crossing:
                    records.append(self._event(now, crossing, telemetry_et=elapsed))
                if now - self._last_player_write >= self.telemetry_interval_s:
                    self._last_player_write = now
                    self.stats["telemetry_player_frames"] += 1
                    finish = self._finish_by_vehicle.get((player["vehicle_id"], player_identity))
                    records.append(self._record(
                        "frame_telemetry_player", now, telemetry_et=elapsed, valid=True,
                        scoring_et=self._info["current_et"] if self._info else None, player_state=player["state"],
                        post_finish=finish not in (None, 0), vehicle=frame, issues=issues))
        if now - self._last_field >= self.field_interval_s and header["active_vehicles"]:
            self._last_field = now
            issues = []
            rows = [decode.telemetry_vehicle(data, i, issues, full=False) for i in range(header["active_vehicles"])]
            self.stats["telemetry_field_frames"] += 1
            records.append(self._record("frame_telemetry_field", now, valid=True, header=header, vehicles=rows,
                                        issues=issues))
        return records

    def health(self, now, writer_stats, mapping_state):
        attempts = max(1, self.stats["witness_attempts"])
        snapshots = max(1, self.stats["snapshots"])
        return self._record(
            "health", now, mapping=mapping_state, game_version=self.game_version, stats=dict(self.stats),
            witness_retry_rate=self.stats["witness_retries"] / attempts,
            scoring_inconsistent_rate=self.stats["scoring_inconsistent"] / snapshots,
            telemetry_inconsistent_rate=self.stats["telemetry_inconsistent"] / snapshots,
            rejections=dict(self.rejections), player_states=dict(self.player_states),
            player_state=self.current_player_state, association=dict(self.association), writer=writer_stats)


def capture_header(run_id, args_summary):
    return {"run_id": run_id, "probe_version": PROBE_VERSION, "started_utc": utc_now(),
            "layout_fingerprint": layout_fingerprint(), "layout_data_end": DATA_END, "layout_object_size": OBJECT_SIZE,
            "python": platform.python_version(), "platform": sys.platform, "config": args_summary}


def abi_check(engine, source, now):
    return engine._record("abi_check", now, static_errors=verify_layout(), layout_fingerprint=layout_fingerprint(),
                          mapping_region_size=getattr(source, "region_size", None), data_end=DATA_END,
                          game_version=engine.game_version)


def run(open_source, writer, engine, stop, rate_hz=50.0, stale_s=10.0, reopen_s=2.0, status_s=5.0,
        max_duration_s=None, clock=time.monotonic, sleep=time.sleep, out=print):
    """Polling loop. ``open_source()`` returns an opened reader or raises ``MappingUnavailable``."""
    period = 1.0 / rate_hz
    start = clock()
    source = None
    opened_once = False
    mapping_state = "waiting"
    last_reason = None
    next_open = start
    last_status = start
    last_abi = start
    stop_reason = "operator_stop"
    try:
        while not stop.is_set():
            now = clock()
            if max_duration_s is not None and now - start >= max_duration_s:
                stop_reason = "max_duration"
                break
            if not writer.healthy:
                stop_reason = writer.failure or writer.stop_requested
                break
            if source is None and now >= next_open:
                try:
                    source = open_source()
                except MappingUnavailable as exc:
                    if exc.reason != last_reason:
                        out(f"[probe] mapping unavailable: {exc.reason} (waiting; the probe never creates it)")
                        writer.submit(engine._event(now - start, {"kind": "mapping_unavailable",
                                                                  "reason": exc.reason}))
                        last_reason = exc.reason
                    mapping_state = f"waiting:{exc.reason}"
                    next_open = now + reopen_s
                else:
                    kind = "mapping_reopened" if opened_once else "mapping_opened"
                    out(f"[probe] {kind.replace('_', ' ')}")
                    writer.submit(engine._event(now - start, {"kind": kind}))
                    if opened_once:
                        for r in engine.break_continuity(now - start, "mapping_reopened"):
                            writer.submit(r)
                    opened_once = True
                    last_reason = None
                    mapping_state = "open"
                    engine.last_change_mono = now - start
                    writer.submit(abi_check(engine, source, now - start))
            if source is not None:
                try:
                    for record in engine.process(source, now - start):
                        writer.submit(record)
                except MappingUnavailable as exc:
                    source.close()
                    source = None
                    mapping_state = f"lost:{exc.reason}"
                if source is not None and now - start - engine.last_change_mono >= stale_s:
                    out("[probe] data stale; releasing the mapping and reopening later")
                    writer.submit(engine._event(now - start, {"kind": "mapping_released", "reason": "stale"}))
                    source.close()
                    source = None
                    mapping_state = "released:stale"
                    next_open = now + reopen_s
                if source is not None and now - last_abi >= 60.0:
                    last_abi = now
                    writer.submit(abi_check(engine, source, now - start))
            if now - last_status >= status_s:
                last_status = now
                stats = writer.stats()
                record = engine.health(now - start, stats, mapping_state)
                writer.submit(record)
                out(status_line(record))
            delay = period - (clock() - now)
            if delay > 0:
                sleep(delay)
    except KeyboardInterrupt:
        stop_reason = "operator_stop"
    finally:
        try:
            for record in engine.flush(clock() - start):
                writer.submit(record)
        finally:
            if source is not None:
                source.close()
    return stop_reason


def status_line(health):
    w = health["writer"]
    stats = health["stats"]
    player = health.get("player_state") or "-"
    return (f"[probe] mapping={health['mapping']} game_version={health['game_version']} gen={health['gen']} "
            f"seg={health['seg']} player={player} scoring={stats.get('scoring_frames', 0)} "
            f"telemetry={stats.get('telemetry_player_frames', 0)} retry_rate={health['witness_retry_rate']:.4f} "
            f"drops={w['drops_total']} written={w['bytes_compressed'] / 1e6:.1f}MB "
            f"rate={w['write_rate_bytes_per_s'] / 1e3:.1f}kB/s")
