"""#101 PR B: the lap checkpoint writer (validity, completion-clock evidence, upgrades, several agents). Synthetic only.

Two agents of two drivers observe the same race: "owner" drives car 0, "observer" drives car 1.
`lap_start_et` is the provider clock at which the reported lap was completed.
"""
import asyncio
import itertools
import logging

import pytest

from server.app import main
from server.app.fuel import consumption_estimate
from server.app.lap_timing import forget_discontinuities, observe_lap
from server.app.protocol import LapSnapshots
from server.app.resource_strategy import energy_checkpoint_estimate
from server.app.uuid7 import uuid7
from tests.conftest import make_agent
from tests.test_convergence import deliver, roster, scoring
from tests.test_lap_sensors_db import (
    EPOCH,
    PLACEHOLDER,
    assert_owner_values,
    assert_unknown,
    checkpoint,
    field,
    frame,
    lap_row,
    send,
    start_lap,
)

T4, T5 = 90.0, 91.0          # lap times of lap 4 and lap 5
ET4, ET5 = 400.0, 491.0      # completion clocks: ET5 - ET4 == T5


def snap(lap=5, time=T5, et=ET5, car=0, wheels=PLACEHOLDER, **extra):
    return checkpoint(car, lap=lap, lap_time=time, lap_start_et=et, wheels=wheels, **extra)


async def previous(agent, time=T4, et=ET4, car=0, **extra):
    """The agent saw lap 4 of the car, the baseline of every completion-clock check of lap 5."""
    await send(agent, snap(4, time, et, car, **extra))


async def ready(db):
    """The two agents with a scoring frame of one provider connection: only then can completion clocks count."""
    owner, observer, sid = await field(db)
    await frame(owner, 0, 4)
    await frame(observer, 1, 4)
    return owner, observer, sid


async def ready_three(db):
    """A third agent joins before any session clock moves, so its binding never depends on the test's speed."""
    owner, observer, sid = await field(db)
    third = await make_agent(db, "third" + uuid7().hex[:6])
    assert await deliver(third, scoring(roster(), kind="Race", player=2), track="Synthetic Circuit") == sid
    for car, agent in enumerate((owner, observer, third)):
        await frame(agent, car, 4)
    return owner, observer, third, sid


def timing(row):
    return (row["lap_time"], row["lap_time_status"], row["sector1"], row["lap_completed_et"])


async def count(db):
    async with db.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM laps")


# ---------------------------------------------------------------- every completed lap is a checkpoint

@pytest.mark.parametrize("reported", [None, -1.0, 0.0])
async def test_a_lap_without_a_time_keeps_its_checkpoint(db, reported):
    owner, observer, sid = await ready(db)
    await start_lap(owner, 0, 5)
    await send(owner, snap(time=reported, wheels=checkpoint(0)["drivers"][0]["wheels"]))
    row = await lap_row(db, sid, 0)
    assert timing(row) == (None, "unknown", 30.0, ET5)
    assert_owner_values(row)                              # the owner's own insert needs no valid time
    assert (row["position"], row["pitstops"], row["compound_front"]) == (1, 1, "Medium")


async def test_lap_zero_has_no_checkpoint_and_non_positive_provider_values_become_unknown(db):
    owner, observer, sid = await ready(db)
    await send(owner, snap(lap=0, time=None))
    assert await count(db) == 0
    payload = snap(time=-1.0, et=-1.0)
    payload["drivers"][0].update(last_sector1=-1.0, last_sector2=0.0, last_sector3=29.0)
    await send(owner, payload)
    row = await lap_row(db, sid, 0)
    assert (row["lap_time"], row["lap_time_status"], row["lap_completed_et"]) == (None, "unknown", None)
    assert (row["sector1"], row["sector2"], row["sector3"]) == (None, None, 29.0)


# ---------------------------------------------------------------- initial insert

async def test_first_seen_time_is_kept_and_a_repeat_of_the_previous_time_is_not(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=T4, et=None, lap=4))       # no baseline: reported time kept
    await send(observer, snap(time=T4 + .004, et=None))       # same time again without evidence: stale suspicion
    assert timing(await lap_row(db, sid, 0, 4))[:2] == (T4, "valid")
    assert timing(await lap_row(db, sid, 0, 5))[:2] == (None, "unknown")


async def test_an_identical_time_that_matches_the_completion_clocks_is_valid(db):
    owner, observer, sid = await ready(db)
    await previous(owner, time=T5, et=400.0)
    await send(owner, snap(time=T5, et=491.0))
    assert timing(await lap_row(db, sid, 0))[:2] == (T5, "valid")


async def test_the_baseline_clock_of_one_agent_is_never_used_for_another(db):
    owner, observer, sid = await ready(db)
    await previous(owner, time=T5)                            # stored lap 4 = T5, clock seen by the owner only
    await send(observer, snap())                              # observer: no baseline, time repeats lap 4
    assert timing(await lap_row(db, sid, 0))[:2] == (None, "unknown")


# ---------------------------------------------------------------- upgrades

async def test_only_a_proven_snapshot_upgrades_and_it_replaces_the_whole_timing_group(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None, et=490.0))
    await send(observer, snap(time=T5, et=ET5))               # no baseline: no upgrade, however plausible
    assert timing(await lap_row(db, sid, 0)) == (None, "unknown", 30.0, 490.0)
    await previous(owner)
    payload = snap()
    payload["drivers"][0].update(last_sector1=32.5, last_sector2=None, position=7, tire_compound_front_name="Hard")
    await send(owner, payload)
    row = await lap_row(db, sid, 0)
    assert timing(row) == (T5, "valid", 32.5, ET5)
    assert (row["sector2"], row["position"], row["compound_front"]) == (None, 1, "Medium")   # context: first writer


@pytest.mark.parametrize("error,upgraded", [(0.0, True), (0.024, True), (-0.024, True), (0.027, False), (-0.027, False),
                                            (5000.0, False)])
async def test_completion_clock_tolerance(db, error, upgraded):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await previous(owner)
    await send(owner, snap(et=ET5 + error))
    assert (await lap_row(db, sid, 0))["lap_time_status"] == ("valid" if upgraded else "unknown")


@pytest.mark.parametrize("error,upgraded", [(0.009, True), (0.012, False)])
async def test_a_repeated_previous_time_needs_the_stricter_tolerance(db, error, upgraded):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await previous(owner, time=T5, et=400.0)
    await send(owner, snap(time=T5, et=400.0 + T5 + error))
    assert (await lap_row(db, sid, 0))["lap_time_status"] == ("valid" if upgraded else "unknown")


@pytest.mark.parametrize("error,upgraded", [(0.009, True), (0.020, False)])
async def test_the_stored_previous_lap_tightens_the_tolerance_too(db, error, upgraded):
    """Another agent stored lap 4; this agent saw its completion clock but no time for it."""
    owner, observer, sid = await ready(db)
    await send(observer, snap(4, T5, None))
    await send(observer, snap(time=None))
    await previous(owner, time=None, et=ET4)
    await send(owner, snap(et=ET4 + T5 + error))
    assert (await lap_row(db, sid, 0))["lap_time_status"] == ("valid" if upgraded else "unknown")


async def test_replaced_sectors_of_an_upgrade_are_counted(db, caplog):
    owner, observer, sid = await ready(db)
    first = snap(time=None)
    first["drivers"][0]["last_sector1"] = 32.1
    await send(observer, first)
    await previous(owner)
    with caplog.at_level(logging.INFO, logger="stintara.ingest"):
        await send(owner, snap())
        await send(owner, snap())
    assert timing(await lap_row(db, sid, 0))[:3] == (T5, "valid", 30.0)
    assert [r.getMessage() for r in caplog.records if "lap timing" in r.getMessage()] == [
        "lap timing conflict: different_sectors"]


async def test_a_different_stop_counter_blocks_the_upgrade_and_is_counted_once(db, caplog):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None, stops=2))
    await previous(owner)
    with caplog.at_level(logging.INFO, logger="stintara.ingest"):
        for _ in range(3):
            await send(owner, snap(stops=1))
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"
    assert [r.getMessage() for r in caplog.records if "lap timing" in r.getMessage()] == [
        "lap timing conflict: upgrade_blocked"]


async def test_a_valid_row_never_changes_its_timing_group(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap())
    await previous(owner)
    await send(owner, snap(time=93.0, et=493.0))              # proven, but the row is already valid
    await send(owner, snap(time=None))
    assert timing(await lap_row(db, sid, 0)) == (T5, "valid", 30.0, ET5)


async def test_a_row_with_sensors_is_upgraded_only_with_agreeing_sectors(db):
    owner, observer, sid = await ready(db)
    real = checkpoint(0)["drivers"][0]["wheels"]
    await previous(observer)
    await start_lap(owner, 0, 5)
    await send(owner, snap(time=None, wheels=real))           # owner row: unknown time with sensors
    other = snap()
    other["drivers"][0]["last_sector1"] = 32.5
    await send(observer, other)                               # proven, but another sector 1: not the same lap record
    assert timing(await lap_row(db, sid, 0))[:3] == (None, "unknown", 30.0)
    await send(observer, snap())                              # agreeing sectors: upgrade, sensors untouched
    row = await lap_row(db, sid, 0)
    assert timing(row)[:2] == (T5, "valid")
    assert_owner_values(row)


async def test_upgrade_and_sensor_completion_in_one_step(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await previous(owner)
    await start_lap(owner, 0, 5)
    await previous(owner)
    await send(owner, snap(wheels=checkpoint(0)["drivers"][0]["wheels"]))
    row = await lap_row(db, sid, 0)
    assert timing(row)[:2] == (T5, "valid")
    assert_owner_values(row)


async def test_a_foreign_checkpoint_without_a_time_gets_no_owner_sensors_yet(db):
    """PR D: without a valid time on both sides there is no proven lap identity for another observer's row."""
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await start_lap(owner, 0, 5)
    for reported in (None, T5):                               # unproven in both cases
        await send(owner, snap(time=reported, wheels=checkpoint(0)["drivers"][0]["wheels"]))
        assert_unknown(await lap_row(db, sid, 0))


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
async def test_legacy_violating_rows_are_never_touched(db, bad):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=T5, et=None))
    async with db.acquire() as conn:
        await conn.execute("ALTER TABLE laps DROP CONSTRAINT ck_laps_time_status")
        await conn.execute("UPDATE laps SET lap_time=$1", bad)
        await main.apply_schema(conn)                         # constraint comes back NOT VALID
    await previous(owner)
    await start_lap(owner, 0, 5)
    await previous(owner)
    for reported in (T5, bad if bad == -1.0 else None):
        await send(owner, snap(time=reported, wheels=checkpoint(0)["drivers"][0]["wheels"]))
    row = await lap_row(db, sid, 0)
    assert row["lap_time_status"] == "valid" and row["has_telemetry"] is False and row["tyre_snapshot"] is None
    data = await main.api_session_live(sid)
    me = next(p for p in data["participants"] if p["local_vehicle_id"] == 0)
    assert me["sector_lap_status"] == "unknown"


# ---------------------------------------------------------------- what forgets the completion clocks

@pytest.mark.parametrize("break_", ["epoch", "silence", "restart", "session_clock", "lap_jump", "no_epoch"])
async def test_discontinuities_remove_the_evidence(db, break_):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    epoch = EPOCH
    await frame(owner, 0, 4)
    await previous(owner)
    if break_ == "epoch":
        epoch = "pitwall-connection-2"
        await frame(owner, 0, 4, epoch)
    elif break_ == "silence":
        main.runtime[str(owner["id"])]["last_scoring_at"] -= 30
        await frame(owner, 0, 4)
    elif break_ == "restart":
        del main.runtime[str(owner["id"])]["lap_et_memory"]
    elif break_ == "session_clock":
        await frame(owner, 0, 4, session_clock=main.runtime[str(owner["id"])]["scoring"]["session_time"] - 1)
    elif break_ == "lap_jump":
        await frame(owner, 0, 9)
    else:
        epoch = None
        await frame(owner, 0, 4, epoch)
    await send(owner, snap(), epoch)
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"


async def test_without_a_discontinuity_the_same_sequence_upgrades(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await frame(owner, 0, 4)
    await previous(owner)
    await frame(owner, 0, 5)
    await send(owner, snap())
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "valid"


def test_memory_forgets_a_car_on_any_break_of_its_own_sequence():
    memory = {}

    def car(lap, time, et):
        return {"total_laps": lap, "last_lap_time": time, "lap_start_et": et}
    assert observe_lap(memory, 0, car(4, T4, ET4)) is False
    assert observe_lap(memory, 0, car(5, T5, ET5)) is True
    assert observe_lap(memory, 0, car(5, T5, ET5)) is True              # the frozen snapshot repeats
    assert observe_lap(memory, 0, car(5, T5, ET5 + 100)) is False       # another clock under the same lap
    assert memory[0] == {5: (ET5 + 100, T5)}
    observe_lap(memory, 0, car(4, T4, ET4))                             # the count went back
    assert memory[0] == {4: (ET4, T4)}
    observe_lap(memory, 0, car(0, None, None))
    assert 0 not in memory
    frames = {"session_type": "Race", "session_time": 10, "vehicles": [{"id": 1, "total_laps": 3}]}
    memory = {1: {3: (1.0, T4)}, 2: {3: (1.0, T4)}}
    forget_discontinuities(memory, frames, 0.0, {**frames, "session_time": 11}, 1.0)
    assert list(memory) == [1]                                          # a car missing from the frame is forgotten
    forget_discontinuities(memory, frames, 0.0, {**frames, "session_type": "Qualifying"}, 1.0)
    assert memory == {}


@pytest.mark.parametrize("snapshot_epoch", [None, "pitwall-connection-2"])
async def test_snapshots_without_the_connection_of_the_scoring_prove_nothing(db, snapshot_epoch):
    """Two clocks of an agent without an epoch, or of another connection than its scoring, are no evidence."""
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    if snapshot_epoch is None:
        await frame(owner, 0, 4, None)
    await send(owner, snap(4, T4, ET4), snapshot_epoch)
    await send(owner, snap(), snapshot_epoch)
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"


async def test_a_connection_change_between_two_snapshots_forgets_the_clocks(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await previous(owner)
    await send(owner, snap(4, T4, ET4, car=3), "pitwall-connection-2")   # no scoring frame in between
    await send(owner, snap())
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"


async def test_scoring_silence_expires_the_clocks_before_the_next_snapshot_uses_them(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None))
    await previous(owner)
    main.runtime[str(owner["id"])]["last_scoring_at"] -= 20      # no scoring frame in between
    await send(owner, snap())
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"
    await frame(owner, 0, 5)                                    # scoring is back: lap 4 stays forgotten
    await send(owner, snap())
    assert (await lap_row(db, sid, 0))["lap_time_status"] == "unknown"


async def test_a_differing_time_without_evidence_is_still_counted_once(db, caplog):
    owner, observer, sid = await ready(db)
    await send(owner, snap())
    with caplog.at_level(logging.INFO, logger="stintara.ingest"):
        for _ in range(3):
            await send(observer, snap(time=93.0))
    assert [r.getMessage() for r in caplog.records if "lap timing" in r.getMessage()] == [
        "lap timing conflict: different_valid_time"]
    assert (await lap_row(db, sid, 0))["lap_time"] == T5


# ---------------------------------------------------------------- several agents, every arrival order

async def run_order(db, order, variants):
    """Deliver lap 5 from each named variant in the given order; every agent first gets its own lap-4 baseline."""
    owner, observer, third, sid = await ready_three(db)
    agents = {"a": owner, "b": observer, "c": third}
    for name, (baseline, _) in variants.items():
        if baseline is not None:
            await send(agents[name], baseline)
    for name in order:
        await send(agents[name], variants[name][1]())
    return await lap_row(db, sid, 0)


BASE = snap(4, T4, ET4)


@pytest.mark.parametrize("order", list(itertools.permutations("abc")))
async def test_a_proven_time_wins_over_unknown_in_every_order(db, order):
    variants = {"a": (BASE, lambda: snap()), "b": (None, lambda: snap(time=None, et=490.0)),
                "c": (None, lambda: snap(time=None))}
    assert timing(await run_order(db, order, variants)) == (T5, "valid", 30.0, ET5)
    assert await count(db) == 2


@pytest.mark.parametrize("order,expected", [("ab", (T5, "valid")), ("ba", (None, "unknown"))])
async def test_an_unproven_time_against_unknown_depends_on_the_order(db, order, expected):
    variants = {"a": (None, lambda: snap()), "b": (None, lambda: snap(time=None))}
    assert timing(await run_order(db, order, variants))[:2] == expected


@pytest.mark.parametrize("order,expected", [("ab", T5), ("ba", 93.0)])
async def test_two_different_valid_times_keep_the_first_writer(db, order, expected):
    variants = {"a": (None, lambda: snap()), "b": (None, lambda: snap(time=93.0))}
    assert (await run_order(db, order, variants))["lap_time"] == expected


@pytest.mark.parametrize("order,expected", [("ab", "valid"), ("ba", "unknown")])
async def test_the_stale_check_depends_on_a_stored_previous_lap(db, order, expected):
    """'a' brings lap 5 repeating the time of lap 4; 'b' brings lap 4. Only a stored lap 4 raises the suspicion."""
    owner, observer, sid = await ready(db)
    sends = {"a": (owner, snap(time=T4)), "b": (observer, snap(4, T4, ET4))}
    for name in order:
        await send(*sends[name])
    assert (await lap_row(db, sid, 0))["lap_time_status"] == expected


async def test_upgrade_and_completion_queued_on_one_row_lock_lose_nothing(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None, et=None))            # the stored row: no time, no sensors
    await start_lap(owner, 0, 5)
    await previous(owner)
    await previous(observer)
    async with db.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        await holder.fetchrow("SELECT 1 FROM laps WHERE lap_number=5 FOR UPDATE")
        writers = [asyncio.create_task(send(owner, snap(wheels=checkpoint(0)["drivers"][0]["wheels"]))),
                   asyncio.create_task(send(observer, snap()))]
        await asyncio.sleep(.3)
        assert not any(w.done() for w in writers), "writers wait for the row lock"
        await transaction.commit()
    await asyncio.gather(*writers)
    row = await lap_row(db, sid, 0)
    assert timing(row) == (T5, "valid", 30.0, ET5)
    assert_owner_values(row)
    assert await count(db) == 2


async def test_a_writer_waiting_for_the_lock_decides_on_the_committed_row(db):
    owner, observer, sid = await ready(db)
    await send(observer, snap(time=None, et=None))
    await previous(owner)
    async with db.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        await holder.fetchrow("SELECT 1 FROM laps WHERE lap_number=5 FOR UPDATE")
        writer = asyncio.create_task(send(owner, snap()))      # read the row as unknown, now waits to upgrade it
        await asyncio.sleep(.3)
        assert not writer.done()
        await holder.execute("UPDATE laps SET lap_time=88.0, lap_time_status='valid' WHERE lap_number=5")
        await transaction.commit()
    await writer
    assert timing(await lap_row(db, sid, 0))[:2] == (88.0, "valid")


# ---------------------------------------------------------------- the field reaches the server, readers

async def test_the_existing_agent_normalisation_delivers_the_completion_clock(db):
    from agent.pitwall import normalize
    owner, observer, sid = await ready(db)
    scoring_time_ = main.runtime[str(owner["id"])]["scoring"]["session_time"]
    kind, payload = normalize({"type": "AllDriversUpdate", "session_type": "Race", "session_time": scoring_time_,
                               "drivers": [{"id": 0, "total_laps": 5, "last_lap_time": -1.0, "lap_start_et": ET5,
                                            "last_sector1": 30.0, "last_sector2": 61.0, "has_telemetry": False}]})
    payload = LapSnapshots.model_validate(payload).model_dump()
    await main.handle_message(owner, "lmu", kind, payload, EPOCH)
    row = await lap_row(db, sid, 0)
    assert (row["lap_time"], row["lap_time_status"], row["lap_completed_et"]) == (None, "unknown", ET5)


async def test_the_pit_lap_without_a_time_is_found_and_sectors_carry_their_status(db):
    owner, observer, sid = await ready(db)
    await send(owner, snap(4, T4, ET4, stops=0))
    await send(owner, snap(5, None, ET5, stops=1))
    data = await main.api_session_live(sid)
    me = next(p for p in data["participants"] if p["local_vehicle_id"] == 0)
    assert me["last_pit_lap"] == 5
    assert (me["sector_lap_number"], me["sector_lap_status"], me["sector1"]) == (5, "unknown", 30.0)
    assert "sector_lap_time" not in me and "lap_completed_et" not in me


# ---------------------------------------------------------------- fuel / VE: nothing after the finish

def levels(finish_from=None):
    rows = [dict(lap_number=n, fuel_remaining_l=60.0 - 3 * n, energy_remaining_fraction=.9 - .1 * n, pitstops=0,
                 in_pits=False, finish_status=0) for n in range(1, 8)]
    for row in rows:
        if finish_from is not None and row["lap_number"] >= finish_from:
            row["finish_status"] = 1
    return rows


def test_fuel_and_energy_use_the_final_lap_but_nothing_after_it():
    rows = levels(finish_from=5)                              # lap 5 is the finish lap
    transitions = consumption_estimate(rows)["samples"]
    assert [t["excluded_reason"] for t in transitions] == [None] * 4 + ["post_finish"] * 2
    assert energy_checkpoint_estimate(rows)["sample_count"] == 4
    assert energy_checkpoint_estimate(levels())["sample_count"] == 5          # window of five without a finish
    assert consumption_estimate(levels())["estimate"]["valid_sample_count_total"] == 6
    legacy = [{k: v for k, v in row.items() if k != "finish_status"} for row in rows]
    assert consumption_estimate(legacy)["estimate"]["valid_sample_count_total"] == 6


@pytest.mark.parametrize("path", ["strategy", "prerace"])
async def test_strategy_readers_load_the_finish_state(db, path, monkeypatch):
    seen = []
    real = main.fuel_report if path == "strategy" else main.prerace_evidence

    def spy(*args, **kwargs):
        laps = args[0] if path == "strategy" else args[1]
        seen.extend(row["finish_status"] for row in laps)
        return real(*args, **kwargs)
    monkeypatch.setattr(main, "fuel_report" if path == "strategy" else "prerace_evidence", spy)
    owner, observer, sid = await ready(db)
    await send(owner, snap(finish_status=1))
    async with db.acquire() as conn:
        pid, slug = await conn.fetchrow("""SELECT p.id, d.slug FROM session_participants p JOIN drivers d
            ON d.id=p.driver_id WHERE p.session_id=$1 AND p.local_vehicle_id=0""", sid)
    if path == "strategy":
        await main.api_participant_strategy(sid, pid, None)
    else:
        await main.api_driver_prerace(slug, sources=None)
    assert seen == [1]


async def test_the_fuel_endpoint_excludes_the_run_out(db):
    owner, observer, sid = await ready(db)
    await send(owner, snap(finish_status=1, time=None))
    await send(owner, snap(6, None, ET5 + 100, finish_status=1))
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 AND local_vehicle_id=0", sid)
        await conn.execute("UPDATE laps SET fuel_remaining_l=40-lap_number")
    report = await main.api_participant_fuel(sid, pid)
    assert [t["excluded_reason"] for t in report["samples"]] == ["post_finish"]


# ---------------------------------------------------------------- synthetic race replay

async def test_synthetic_race_replay(db):
    """One car through a race: timed laps, an invalid lap, a pit lap, two identical times, the final lap, run-out."""
    owner, observer, sid = await ready(db)
    race = [  # lap, duration, reported time, stops, finish
        (1, 95.0, 95.0, 0, 0), (2, 91.2, 91.2, 0, 0), (3, 91.9, -1.0, 0, 0), (4, 91.4, 91.4, 0, 0),
        (5, 130.0, None, 1, 0), (6, 91.3, 91.3, 1, 0), (7, 91.3, 91.3, 1, 0), (8, 91.0, 91.0, 1, 1)]
    clock_ = 100.0
    await frame(owner, 0, 0)
    for lap, duration, reported, stops, finish in race:
        clock_ += duration
        await frame(owner, 0, lap)
        for _ in range(3):                                    # the frozen snapshot repeats
            await send(owner, snap(lap, reported, clock_, stops=stops, finish_status=finish))
            await send(observer, snap(lap, reported, clock_, stops=stops, finish_status=finish))
    await frame(owner, 0, 0)                                  # post-finish reset to the garage
    await send(owner, snap(0, None, None))
    async with db.acquire() as conn:
        rows = await conn.fetch("""SELECT l.* FROM laps l JOIN session_participants p ON p.id=l.session_participant_id
            WHERE p.session_id=$1 AND p.local_vehicle_id=0 ORDER BY lap_number""", sid)
    assert [(r["lap_number"], r["lap_time"], r["lap_time_status"]) for r in rows] == [
        (1, 95.0, "valid"), (2, 91.2, "valid"), (3, None, "unknown"), (4, 91.4, "valid"),
        (5, None, "unknown"), (6, 91.3, "valid"), (7, 91.3, "valid"), (8, 91.0, "valid")]
    assert rows[-1]["finish_status"] == 1 and all(r["lap_completed_et"] is not None for r in rows)
