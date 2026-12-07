"""#101 PR A: `laps.lap_time_status`, `lap_completed_et`, their constraints and the status-aware readers (PostgreSQL).

Synthetic data only. Legacy states are produced by removing the new objects from a freshly migrated schema, so
the startup migration (`main.apply_schema`) runs against the shape older versions left behind.
"""
import asyncio
import logging

import asyncpg
import pytest

from server.app import main
from server.app.lap_times import effective_status, scoring_time, valid_lap_time
from server.app.uuid7 import uuid7
from tests.conftest import make_agent, scoring_session

NAN, INF = float("nan"), float("inf")


async def participant(db):
    agent = await make_agent(db, "p" + uuid7().hex[:8])
    async with db.acquire() as conn:
        sid, pid = uuid7(), uuid7()
        await conn.execute("INSERT INTO sessions(id,simulator_provider,session_type,track_name,status) "
                           "VALUES($1,'lmu','Race','Synthetic','live')", sid)
        await conn.execute("INSERT INTO session_participants(id,session_id,provider,local_vehicle_id,display_name,driver_id)"
                           " VALUES($1,$2,'lmu',1,'Me',$3)", pid, sid, agent["driver_id"])
    return pid


async def add(conn, pid, lap, time, status=None, et=None):
    cols, vals = ["id", "session_participant_id", "lap_number", "lap_time"], [uuid7(), pid, lap, time]
    if status is not None:
        cols.append("lap_time_status")
        vals.append(status)
    if et is not None:
        cols.append("lap_completed_et")
        vals.append(et)
    await conn.execute(f"INSERT INTO laps({','.join(cols)}) VALUES({','.join(f'${i + 1}' for i in range(len(vals)))})", *vals)


async def strip(conn):
    """The laps table as releases before #101 left it."""
    await conn.execute("""ALTER TABLE laps DROP CONSTRAINT IF EXISTS ck_laps_time_status,
        DROP CONSTRAINT IF EXISTS ck_laps_completed_et, DROP COLUMN IF EXISTS lap_time_status,
        DROP COLUMN IF EXISTS lap_completed_et""")


async def constraints(conn):
    rows = await conn.fetch("SELECT conname, convalidated FROM pg_constraint WHERE conrelid='laps'::regclass "
                            "AND conname IN ('ck_laps_time_status','ck_laps_completed_et') ORDER BY 1")
    return {r["conname"]: r["convalidated"] for r in rows}


@pytest.mark.parametrize("status,time,ok", [
    ("valid", 92.5, True), ("invalid", None, True), ("unknown", None, True),
    ("valid", None, False), ("valid", 0.0, False), ("valid", -1.0, False), ("valid", NAN, False),
    ("valid", INF, False), ("valid", -INF, False),
    ("invalid", -1.0, False), ("invalid", 92.5, False), ("invalid", NAN, False),
    ("unknown", 0.0, False), ("unknown", 92.5, False), ("unknown", NAN, False), ("unknown", INF, False),
    ("bogus", None, False), ("bogus", 92.5, False), ("VALID", 92.5, False), ("", None, False),
])
async def test_constraint_accepts_only_the_contract(db, status, time, ok):
    pid = await participant(db)
    async with db.acquire() as conn:
        if ok:
            await add(conn, pid, 1, time, status)
            assert await conn.fetchval("SELECT lap_time_status FROM laps") == status
        else:
            with pytest.raises(asyncpg.CheckViolationError):
                await add(conn, pid, 1, time, status)


async def test_status_cannot_be_null(db):
    pid = await participant(db)
    async with db.acquire() as conn:
        with pytest.raises(asyncpg.NotNullViolationError):
            await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time,lap_time_status) "
                               "VALUES($1,$2,1,92.5,NULL)", uuid7(), pid)


@pytest.mark.parametrize("value,ok", [(None, True), (0.0, True), (123.4, True), (-5.0, True), (NAN, False), (INF, False), (-INF, False)])
async def test_completed_et_must_be_finite_when_present(db, value, ok):
    pid = await participant(db)
    async with db.acquire() as conn:
        if ok:
            await add(conn, pid, 1, 92.5, "valid", value)
        else:
            with pytest.raises(asyncpg.CheckViolationError):
                await add(conn, pid, 1, 92.5, "valid", value)


async def test_old_writer_default_is_valid_and_a_timeless_insert_without_status_fails_loudly(db):
    pid = await participant(db)
    async with db.acquire() as conn:
        await add(conn, pid, 1, 92.5)                              # an old writer: no status column in its INSERT
        assert await conn.fetchval("SELECT lap_time_status FROM laps WHERE lap_number=1") == "valid"
        with pytest.raises(asyncpg.CheckViolationError):
            await add(conn, pid, 2, None)                          # NULL time without an explicit status is not silently valid


async def test_writer_names_the_status_of_every_checkpoint(db):
    """PR B writer: a positive time is stored as `valid`, a lap without a time still gets its (unknown) checkpoint."""
    agent, sid, _ = await scoring_session(db, "writer")
    snapshot = {"session_type": "Race", "session_time": 100.0,
                "drivers": [{"id": 7, "total_laps": 3, "last_lap_time": 90.5, "num_pitstops": 0}]}
    await main.handle_message(agent, "lmu", "lap_snapshots", snapshot, None)
    async with db.acquire() as conn:
        assert [(r["lap_time"], r["lap_time_status"]) for r in await conn.fetch("SELECT * FROM laps")] == [(90.5, "valid")]
    snapshot["drivers"][0].update(total_laps=4, last_lap_time=None)
    await main.handle_message(agent, "lmu", "lap_snapshots", snapshot, None)
    async with db.acquire() as conn:
        assert [(r["lap_time"], r["lap_time_status"]) for r in await conn.fetch("SELECT * FROM laps ORDER BY lap_number")
                ] == [(90.5, "valid"), (None, "unknown")]


# ---------------------------------------------------------------- migration

async def test_migration_is_idempotent_and_validates(db):
    async with db.acquire() as conn:
        for _ in range(3):
            await main.apply_schema(conn)
        assert await constraints(conn) == {"ck_laps_completed_et": True, "ck_laps_time_status": True}
        assert await conn.fetchval("SELECT column_default FROM information_schema.columns "
                                   "WHERE table_name='laps' AND column_name='lap_time_status' AND table_schema=current_schema()"
                                   ) == "'valid'::text"


async def test_legacy_rows_get_valid_and_the_constraint_validates_without_rewrite(db):
    pid = await participant(db)
    async with db.acquire() as conn:
        await strip(conn)
        for lap in range(1, 4):
            await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time) VALUES($1,$2,$3,$4)",
                               uuid7(), pid, lap, 90.0 + lap)
        before = await conn.fetchval("SELECT relfilenode FROM pg_class WHERE oid='laps'::regclass")
        await main.apply_schema(conn)
        assert await conn.fetchval("SELECT relfilenode FROM pg_class WHERE oid='laps'::regclass") == before
        assert [r["lap_time_status"] for r in await conn.fetch("SELECT * FROM laps ORDER BY lap_number")] == ["valid"] * 3
        assert await constraints(conn) == {"ck_laps_completed_et": True, "ck_laps_time_status": True}


@pytest.mark.parametrize("bad", [-1.0, 0.0, NAN, INF, -INF])
async def test_legacy_violations_never_block_startup_and_stay_guarded(db, bad, caplog):
    pid = await participant(db)
    async with db.acquire() as conn:
        await strip(conn)
        await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time) VALUES($1,$2,1,92.5),($3,$2,2,$4)",
                           uuid7(), pid, uuid7(), bad)
        with caplog.at_level(logging.WARNING, logger="stintara.ingest"):
            await main.apply_schema(conn)                          # no exception: the server can start
        assert any("not validated" in r.getMessage() for r in caplog.records)
        assert (await constraints(conn))["ck_laps_time_status"] is False
        with pytest.raises(asyncpg.CheckViolationError):           # new rows are still checked
            await add(conn, pid, 3, bad, "valid")
        with pytest.raises(asyncpg.CheckViolationError):           # and so is a change of the legacy row
            await conn.execute("UPDATE laps SET fuel_remaining_l=1 WHERE lap_number=2")
        await conn.execute("UPDATE laps SET fuel_remaining_l=1 WHERE lap_number=1")     # clean rows stay writable
        await main.apply_schema(conn)                              # still idempotent while dirty
        assert (await constraints(conn))["ck_laps_time_status"] is False
        await conn.execute("DELETE FROM laps WHERE lap_number=2")  # an operator decision, outside this change
        await main.apply_schema(conn)
        assert (await constraints(conn))["ck_laps_time_status"] is True


async def test_counter_check_unconditional_validate_would_have_rolled_everything_back(db):
    pid = await participant(db)
    async with db.acquire() as conn:
        await strip(conn)
        await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time) VALUES($1,$2,1,-1)", uuid7(), pid)
        script = main.SCHEMA_FILE.read_text().replace("AND NOT convalidated)\n     AND NOT EXISTS", "AND NOT convalidated)\n     OR NOT EXISTS")
        assert script != main.SCHEMA_FILE.read_text()
        with pytest.raises(asyncpg.CheckViolationError):
            async with conn.transaction():
                await conn.execute(script)
        assert await conn.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_name='laps' "
                                   "AND column_name='lap_time_status' AND table_schema=current_schema()") == 0


async def test_failed_startup_migration_is_atomic_and_the_retry_succeeds(db, monkeypatch):
    async with db.acquire() as conn:
        await strip(conn)

        async def boom(_conn):
            raise RuntimeError("simulated failure after the schema script")
        monkeypatch.setattr(main, "migrate_sample_ids", boom)
        with pytest.raises(RuntimeError):
            await main.apply_schema(conn)
        assert await conn.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_name='laps' "
                                   "AND column_name IN ('lap_time_status','lap_completed_et') AND table_schema=current_schema()") == 0
        monkeypatch.undo()
        await main.apply_schema(conn)
        assert await constraints(conn) == {"ck_laps_completed_et": True, "ck_laps_time_status": True}


async def test_lock_timeout_fails_the_startup_migration_cleanly(db, monkeypatch):
    monkeypatch.setattr(main, "STARTUP_LOCK_TIMEOUT", "200ms")
    async with db.acquire() as holder, db.acquire() as conn:
        await strip(conn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE laps IN ACCESS SHARE MODE")      # blocks ALTER TABLE (needs ACCESS EXCLUSIVE)
            started = asyncio.get_running_loop().time()
            with pytest.raises(asyncpg.LockNotAvailableError):
                await asyncio.wait_for(main.apply_schema(conn), 5)      # without the timeout it would wait for the lock
            assert asyncio.get_running_loop().time() - started < 3
        assert await conn.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_name='laps' "
                                   "AND column_name='lap_time_status' AND table_schema=current_schema()") == 0
        await main.apply_schema(conn)                                          # the lock is gone: the retry migrates
        assert (await constraints(conn))["ck_laps_time_status"] is True


async def test_lock_timeout_does_not_leak_into_the_session(db):
    async with db.acquire() as conn:
        before = await conn.fetchval("SHOW lock_timeout")
        await main.apply_schema(conn)
        assert await conn.fetchval("SHOW lock_timeout") == before


# ---------------------------------------------------------------- readers and scoring times

def test_effective_status_and_valid_time_never_trust_a_violating_row():
    assert effective_status({"lap_time": 92.5, "lap_time_status": "valid"}) == "valid"
    assert effective_status({"lap_time": 92.5}) == "valid"                      # rows of pure unit tests carry no status
    for bad in (-1.0, 0.0, NAN, INF, None):
        assert effective_status({"lap_time": bad, "lap_time_status": "valid"}) == "unknown"
        assert valid_lap_time({"lap_time": bad, "lap_time_status": "valid"}) is None
    assert effective_status({"lap_time": None, "lap_time_status": "invalid"}) == "invalid"
    assert effective_status({"lap_time": 92.5, "lap_time_status": "invalid"}) == "unknown"
    assert effective_status({"lap_time": None, "lap_time_status": "unknown"}) == "unknown"
    assert effective_status({"lap_time": 92.5, "lap_time_status": "bogus"}) == "unknown"
    assert [scoring_time(v) for v in (-1, 0, -1.0, NAN, INF, None, True, "9", 91.2, 5)] == [None] * 8 + [91.2, 5]


async def legacy_dirty_participant(db):
    """A participant with legacy rows that violate the contract (as only an unvalidated constraint tolerates)."""
    pid = await participant(db)
    async with db.acquire() as conn:
        await strip(conn)
        for lap, (time, stops) in enumerate([(90.0, 0), (-1.0, 0), (91.0, 0), (NAN, 0), (92.0, 0), (INF, 0)], start=1):
            await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time,in_pits,pitstops) "
                               "VALUES($1,$2,$3,$4,false,$5)", uuid7(), pid, lap, time, stops)
        await main.apply_schema(conn)
    return pid


def test_pace_readers_use_effective_valid_rows_only():
    """Positive time with a non-valid status can only exist in a corrupted legacy state; readers still refuse it."""
    from server.app.lap_times import valid_pace_times
    from server.app.prerace import pace_evidence
    rows = [{"lap_number": n, "lap_time": t, "lap_time_status": st, "in_pits": False} for n, (t, st) in enumerate([
        (90.0, "valid"), (91.0, "invalid"), (92.0, "unknown"), (93.0, "valid"), (-1.0, "valid"), (NAN, "valid"),
        (94.0, "valid"), (95.0, "bogus"), (96.0, "valid")], start=1)]
    assert valid_pace_times(rows) == [90.0, 93.0, 94.0, 96.0]
    evidence = pace_evidence(rows)
    assert evidence["sample_count"] == 4 and evidence["value"] == pytest.approx(93.5)
    rows[0]["in_pits"] = True
    assert valid_pace_times(rows) == [93.0, 94.0, 96.0]


async def test_strategy_endpoint_pace_ignores_legacy_and_non_valid_rows(db, monkeypatch):
    """The timed endpoint: dirty legacy rows (-1, NaN, Infinity) and a corrupted `invalid` row with a time are no pace."""
    agent, sid, _ = await scoring_session(db, "pace-driver")
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 AND driver_id=$2", sid, agent["driver_id"])
        await conn.execute("ALTER TABLE laps DROP CONSTRAINT ck_laps_time_status")
        for lap, (time, status) in enumerate([(100.0, "valid"), (100.0, "valid"), (100.0, "valid"), (1.0, "invalid"),
                                              (-1.0, "valid"), (NAN, "valid")], start=1):
            await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time,lap_time_status,in_pits) "
                               "VALUES($1,$2,$3,$4,$5,false)", uuid7(), pid, lap, time, status)
        await main.apply_schema(conn)          # constraint is back, NOT VALID because the rows above violate it
    seen = []
    original = main.finish_projection

    def spy(completed, timing, lap_times, *args, **kwargs):
        seen.append(list(lap_times))
        return original(completed, timing, lap_times, *args, **kwargs)
    monkeypatch.setattr(main, "finish_projection", spy)
    await main.api_participant_strategy(sid, pid)
    assert seen == [[100.0, 100.0, 100.0]]      # not the corrupted `invalid` row's 1.0 s, not -1, not NaN


async def test_scoring_times_never_expose_the_provider_sentinel(db):
    agent, sid, scoring = await scoring_session(db, "sentinel-driver")
    state = main.runtime[str(agent["id"])]
    for vehicle in scoring["vehicles"]:
        vehicle["last_lap_time"], vehicle["best_lap_time"] = -1.0, 0.0
    state["last_persisted_scoring"] = None                     # the 1 Hz persistence runs for this frame
    await main.handle_message(agent, "lmu", "scoring", scoring, None)
    async with db.acquire() as conn:                           # new writes are neutral
        assert await conn.fetchval("SELECT count(*) FROM session_participants WHERE last_lap_time IS NOT NULL "
                                   "OR best_lap_time IS NOT NULL") == 0
        await conn.execute("UPDATE session_participants SET last_lap_time=-1, best_lap_time=-1")   # legacy rows keep -1
    # The stored side alone (no live observation overlay): legacy -1 reads as unknown on every live endpoint.
    main.runtime.clear()
    live = await main.api_live()
    assert live and all(r["last_lap_time"] is None and r["best_lap_time"] is None for r in live)
    session = await main.api_session_live(sid)
    assert session["participants"] and all(p["last_lap_time"] is None and p["best_lap_time"] is None for p in session["participants"])


async def test_live_overlay_never_exposes_the_provider_sentinel(db):
    agent, sid, scoring = await scoring_session(db, "overlay-driver")
    async with db.acquire() as conn:
        await conn.execute("UPDATE session_participants SET last_lap_time=91.0, best_lap_time=90.0")
    for vehicle in scoring["vehicles"]:
        vehicle["last_lap_time"], vehicle["best_lap_time"] = -1.0, 0.0
    main.runtime[str(agent["id"])]["scoring"] = scoring        # the observed frame carries the sentinel
    live = await main.api_live()
    assert live and all(r["last_lap_time"] is None and r["best_lap_time"] is None for r in live)
    session = await main.api_session_live(sid)
    assert all(p["last_lap_time"] is None and p["best_lap_time"] is None for p in session["participants"])
    driver = await main.api_driver_live("overlay-driver")
    assert all(p["last_lap_time"] is None and p["best_lap_time"] is None for p in driver["participants"])
    assert driver["focus"]["last_lap_time"] is None and driver["focus"]["best_lap_time"] is None


async def test_valid_scoring_times_are_unchanged(db):
    agent, sid, scoring = await scoring_session(db, "valid-times")
    for vehicle in scoring["vehicles"]:
        vehicle["last_lap_time"], vehicle["best_lap_time"] = 91.25, 90.5
    await main.handle_message(agent, "lmu", "scoring", scoring, None)
    session = await main.api_session_live(sid)
    assert {(p["last_lap_time"], p["best_lap_time"]) for p in session["participants"]} == {(91.25, 90.5)}


async def test_driver_live_focus_reports_the_status_of_the_completed_lap_and_never_a_time(db):
    agent, sid, scoring = await scoring_session(db, "focus-status")
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 AND driver_id=$2", sid, agent["driver_id"])
        await add(conn, pid, 1, None, "invalid")
    main.runtime[str(agent["id"])]["scoring"]["vehicles"][0]["total_laps"] = 1
    focus = (await main.api_driver_live("focus-status"))["focus"]
    assert focus["last_lap_status"] == "invalid" and focus["last_lap"] is None and focus["last_lap_time"] is None
    async with db.acquire() as conn:
        await conn.execute("DELETE FROM laps")
        await add(conn, pid, 1, 91.0, "valid")
    main.runtime[str(agent["id"])]["scoring"]["vehicles"][0]["last_lap_time"] = 91.0
    focus = (await main.api_driver_live("focus-status"))["focus"]
    assert focus["last_lap_status"] == "valid" and focus["last_lap"]["lap_time"] == 91.0


OLD_SCHEMA_TAIL = "-- #101 PR A"


def previous_schema_script():
    """The schema script of the previous release: this one without the #101 block (what a rolled-back image runs)."""
    text = main.SCHEMA_FILE.read_text()
    start = text.index(OLD_SCHEMA_TAIL)
    end = text.index("END $$;\n", start) + len("END $$;\n")
    return text[:start] + text[end:]


async def test_previous_release_start_and_reads_against_the_migrated_schema(db):
    """Rollback: the previous image's schema script and its (unchanged) read queries on migrated, partly dirty data."""
    pid = await participant(db)
    async with db.acquire() as conn:
        await add(conn, pid, 1, 90.0, "valid")
        await add(conn, pid, 2, None, "invalid")
        await add(conn, pid, 3, None, "unknown")                    # the LATEST checkpoint has no time
        await conn.execute("ALTER TABLE laps DROP CONSTRAINT ck_laps_time_status")
        await add(conn, pid, 4, -1.0, "valid")
        await main.apply_schema(conn)                               # dirty legacy row: constraint stays NOT VALID
        await conn.execute("DELETE FROM laps WHERE lap_number=4")
        await add(conn, pid, 4, None, "unknown")
        before = await constraints(conn)
        await conn.execute(previous_schema_script())                # the previous image's startup script, unchanged
        await conn.execute("SELECT 1")
        assert await constraints(conn) == before
        old_history = """SELECT lap.lap_number, lap.lap_time, lap.sector1, lap.sector2, lap.sector3, pit.last_pit_lap
            FROM (SELECT 1) one
            LEFT JOIN LATERAL (SELECT lap_number,lap_time,sector1,sector2,sector3 FROM laps
                WHERE session_participant_id=$1 AND lap_number > 0 ORDER BY lap_number DESC LIMIT 1) lap ON true
            LEFT JOIN LATERAL (SELECT max(lap_number) AS last_pit_lap FROM (SELECT lap_number,pitstops,
                max(pitstops) OVER (ORDER BY lap_number ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS previous_max
                FROM laps WHERE session_participant_id=$1 AND lap_number > 0 AND pitstops >= 0) h
                WHERE pitstops > previous_max) pit ON true"""
        row = await conn.fetchrow(old_history, pid)
        assert row["lap_number"] == 4 and row["lap_time"] is None
        rows = await conn.fetch("SELECT lap_number,lap_time,fuel_remaining_l,pitstops,in_pits,energy_remaining_fraction "
                                "FROM laps WHERE session_participant_id=$1 ORDER BY lap_number", pid)
        assert [r["lap_time"] for r in rows] == [90.0, None, None, None]
        # The previous release's writer INSERT (no status column) still works with a positive time.
        await conn.execute("INSERT INTO laps(id,session_participant_id,lap_number,lap_time) VALUES($1,$2,5,91.0)", uuid7(), pid)
        assert await conn.fetchval("SELECT lap_time_status FROM laps WHERE lap_number=5") == "valid"


async def test_driver_live_makes_no_status_claim_when_scoring_contradicts_the_checkpoint(db):
    agent, sid, scoring = await scoring_session(db, "conflict-driver")
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 AND driver_id=$2", sid, agent["driver_id"])
        await add(conn, pid, 1, None, "invalid")
    vehicle = main.runtime[str(agent["id"])]["scoring"]["vehicles"][0]
    vehicle["total_laps"], vehicle["last_lap_time"] = 1, 90.0     # scoring shows a time for the lap stored as invalid
    focus = (await main.api_driver_live("conflict-driver"))["focus"]
    assert focus["last_lap_time"] == 90.0 and focus["last_lap_status"] is None and focus["last_lap"] is None
