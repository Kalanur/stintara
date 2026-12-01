"""SEC-002: seven-day public window for completed sessions. Synthetic data only; the database clock is injected."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from server.app import history, main, visibility
from server.app.lifecycle import attach_observation, end_observation
from server.app.uuid7 import uuid7
from tests.conftest import make_agent, scoring_session

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
WINDOW = timedelta(hours=168)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    state = {"now": NOW}

    async def fake_now(conn):
        return state["now"]
    monkeypatch.setattr(visibility, "db_now", fake_now)
    return state


async def get(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as client:
        return await client.get(path)


async def session(db, *, age=None, status="complete", stype="Race", track="Synthetic Ring", last_seen_age=None,
                  previous=None, ended_at="auto", observed=False):
    """A session completed `age` ago (None: no completion time). `last_seen_age` defaults to the completion age."""
    sid = uuid7()
    ended = NOW - age if age is not None and ended_at == "auto" else (None if ended_at == "auto" else ended_at)
    seen = NOW - (last_seen_age if last_seen_age is not None else (age or timedelta(0)))
    async with db.acquire() as conn:
        await conn.execute("""INSERT INTO sessions(id,simulator_provider,session_type,track_name,status,started_at,
            ended_at,last_seen_at,previous_session_id) VALUES($1,'lmu',$2,$3,$4,$5,$6,$7,$8)""",
                           sid, stype, track, status, seen - timedelta(minutes=40), ended, seen, previous)
        pid = uuid7()
        await conn.execute("""INSERT INTO session_participants(id,session_id,provider,local_vehicle_id,display_name,
            position,finish_status) VALUES($1,$2,'lmu',1,'Synthetic One',1,1)""", pid, sid)
        if observed:
            agent = await make_agent(db, "obs-" + str(sid)[:8])
            await conn.execute("""INSERT INTO session_observations(id,session_id,agent_id,last_seen_at)
                VALUES($1,$2,$3,$4)""", uuid7(), sid, agent["id"], NOW - timedelta(seconds=5))
    return sid, pid


async def reachable(sid, pid):
    """HTTP status of every per-session endpoint."""
    return {"live": (await get(f"/api/sessions/{sid}/live")).status_code,
            "fuel": (await get(f"/api/sessions/{sid}/participants/{pid}/fuel")).status_code,
            "strategy": (await get(f"/api/sessions/{sid}/participants/{pid}/strategy")).status_code}


async def listed(path="/api/sessions/history?limit=100"):
    return {x["id"] for x in (await get(path)).json()["items"]}


# --- window boundary ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("age,public", [
    (timedelta(minutes=1), True),
    (timedelta(days=6), True),
    (WINDOW - timedelta(seconds=1), True),
    (WINDOW - timedelta(microseconds=1), True),
    (WINDOW, False),                                   # exactly 168 h: blocked
    (WINDOW + timedelta(microseconds=1), False),
    (timedelta(days=30), False),
])
async def test_completed_session_window_boundary_on_every_endpoint(db, age, public):
    sid, pid = await session(db, age=age)
    codes = await reachable(sid, pid)
    assert set(codes.values()) == ({200} if public else {404})
    assert (str(sid) in await listed()) is public
    assert (str(sid) in await listed("/api/sessions/recent-results")) is public


async def test_blocked_session_is_indistinguishable_from_unknown_id(db):
    sid, pid = await session(db, age=timedelta(days=9))
    blocked = await get(f"/api/sessions/{sid}/live")
    unknown = await get(f"/api/sessions/{uuid7()}/live")
    assert blocked.status_code == unknown.status_code == 404 and blocked.json() == unknown.json()
    other = await get(f"/api/sessions/{uuid7()}/participants/{pid}/fuel")
    assert (await get(f"/api/sessions/{sid}/participants/{pid}/fuel")).json() == other.json()
    assert str(sid) not in blocked.text


async def test_expired_session_data_is_kept_not_deleted(db):
    sid, pid = await session(db, age=timedelta(days=30))
    await reachable(sid, pid)
    async with db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM sessions WHERE id=$1", sid) == 1
        assert await conn.fetchval("SELECT count(*) FROM session_participants WHERE id=$1", pid) == 1


async def test_window_follows_the_clock_without_any_state_change(db, clock):
    sid, pid = await session(db, age=timedelta(days=6))
    assert (await reachable(sid, pid))["live"] == 200
    clock["now"] = NOW + timedelta(days=2)
    assert (await reachable(sid, pid))["live"] == 404 and str(sid) not in await listed()


# --- unknown, stale, future --------------------------------------------------------------------------------------

async def test_complete_without_completion_time_is_blocked_everywhere(db):
    sid, pid = await session(db, age=None, last_seen_age=timedelta(minutes=1))   # recently seen, but no verified end
    assert set((await reachable(sid, pid)).values()) == {404}
    assert str(sid) not in await listed() and str(sid) not in await listed("/api/sessions/recent-results")


@pytest.mark.parametrize("status", ["archived", "", "COMPLETE", "deleted"])
async def test_unknown_status_is_blocked(db, status):
    sid, pid = await session(db, age=timedelta(minutes=1), status=status)
    assert set((await reachable(sid, pid)).values()) == {404} and str(sid) not in await listed()


async def test_completion_in_the_future_is_blocked(db):
    sid, pid = await session(db, ended_at=NOW + timedelta(hours=1), last_seen_age=timedelta(0))
    assert set((await reachable(sid, pid)).values()) == {404}
    near, npid = await session(db, ended_at=NOW + timedelta(minutes=1), last_seen_age=timedelta(0))   # tolerated skew
    assert (await reachable(near, npid))["live"] == 200


async def test_active_live_session_with_fresh_observation_is_public(db):
    sid, pid = await session(db, status="live", age=None, last_seen_age=timedelta(seconds=5), observed=True)
    assert set((await reachable(sid, pid)).values()) == {200} and str(sid) in await listed()


async def test_live_session_stays_public_even_when_started_long_ago(db):
    sid, pid = await session(db, status="live", age=None, last_seen_age=timedelta(seconds=5), observed=True)
    async with db.acquire() as conn:
        await conn.execute("UPDATE sessions SET started_at=$2 WHERE id=$1", sid, NOW - timedelta(days=30))
    assert (await reachable(sid, pid))["live"] == 200


async def test_stale_live_row_is_anchored_at_last_seen_and_expires(db, clock):
    fresh, p1 = await session(db, status="live", age=None, last_seen_age=timedelta(hours=2))   # no observation at all
    old, p2 = await session(db, status="live", age=None, last_seen_age=WINDOW + timedelta(seconds=1))
    edge, p3 = await session(db, status="live", age=None, last_seen_age=WINDOW)
    assert (await reachable(fresh, p1))["live"] == 200
    assert (await reachable(old, p2))["live"] == 404 and (await reachable(edge, p3))["live"] == 404
    assert {str(old), str(edge)}.isdisjoint(await listed()) and str(fresh) in await listed()
    clock["now"] = NOW + WINDOW   # the stale row ages out as well
    assert (await reachable(fresh, p1))["live"] == 404


async def test_ended_observation_does_not_count_as_active(db):
    sid, pid = await session(db, status="live", age=None, last_seen_age=WINDOW + timedelta(hours=1), observed=True)
    async with db.acquire() as conn:
        await conn.execute("UPDATE session_observations SET ended_at=$2 WHERE session_id=$1", sid, NOW)
    assert (await reachable(sid, pid))["live"] == 404


async def test_stale_observation_beyond_timeout_is_not_active(db):
    sid, pid = await session(db, status="live", age=None, last_seen_age=WINDOW + timedelta(hours=1), observed=True)
    async with db.acquire() as conn:
        await conn.execute("UPDATE session_observations SET last_seen_at=$2 WHERE session_id=$1",
                           sid, NOW - timedelta(seconds=main.SESSION_TIMEOUT_SECONDS + 1))
    assert (await reachable(sid, pid))["live"] == 404


# --- lifecycle: LIVE -> COMPLETE -> archive, disconnect, reconnect -----------------------------------------------

async def test_live_to_complete_to_archive_with_real_lifecycle(db, clock):
    agent, sid, _ = await scoring_session(db, "life")
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 LIMIT 1", sid)
        clock["now"] = await conn.fetchval("SELECT clock_timestamp()")
    assert set((await reachable(sid, pid)).values()) == {200}
    async with db.acquire() as conn, conn.transaction():
        await end_observation(conn, sid, agent["id"])                       # agent stops: the server sets ended_at
        row = await conn.fetchrow("SELECT status, ended_at FROM sessions WHERE id=$1", sid)
    assert row["status"] == "complete" and row["ended_at"] is not None
    clock["now"] = row["ended_at"] + WINDOW - timedelta(seconds=1)
    assert (await reachable(sid, pid))["live"] == 200
    clock["now"] = row["ended_at"] + WINDOW
    assert (await reachable(sid, pid))["live"] == 404


async def test_disconnect_reconnect_within_timeout_keeps_one_public_session(db, clock):
    agent, sid, _ = await scoring_session(db, "reconn")
    async with db.acquire() as conn:
        clock["now"] = await conn.fetchval("SELECT clock_timestamp()")
        await conn.execute("UPDATE session_observations SET last_seen_at=now()-interval '60 seconds' WHERE session_id=$1", sid)
    assert (await get(f"/api/sessions/{sid}/live")).status_code == 200          # disconnected, still within timeout
    async with db.acquire() as conn, conn.transaction():
        await attach_observation(conn, sid, agent["id"])                         # reconnect revives the same session
    async with db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM sessions") == 1
    assert (await get(f"/api/sessions/{sid}/live")).status_code == 200


async def test_a_completed_session_cannot_become_live_again_to_escape_the_window(db):
    sid, _ = await session(db, age=timedelta(days=9))
    agent = await make_agent(db, "late")
    async with db.acquire() as conn, conn.transaction():
        with pytest.raises(ValueError):
            await attach_observation(conn, sid, agent["id"])
    assert (await get(f"/api/sessions/{sid}/live")).status_code == 404


# --- lists, filters, pagination, navigation ----------------------------------------------------------------------

async def test_history_filters_and_pagination_never_leak_expired_sessions(db):
    visible = [(await session(db, age=timedelta(days=i), track="Public Ring"))[0] for i in range(1, 5)]
    expired = [(await session(db, age=timedelta(days=8 + i), track="Secret Ring", stype="Practice"))[0] for i in range(6)]
    seen, cursor = [], None
    for _ in range(20):
        url = "/api/sessions/history?limit=1" + (f"&cursor={cursor}" if cursor else "")
        data = (await get(url)).json()
        seen += [x["id"] for x in data["items"]]
        cursor = data["next_cursor"]
        if not data["has_more"]:
            break
    assert sorted(seen) == sorted(str(x) for x in visible) and {str(x) for x in expired}.isdisjoint(seen)
    for query in ("?track=Secret%20Ring", "?session_type=Practice", "?status=complete&provider=lmu&track=Secret%20Ring"):
        assert (await get("/api/sessions/history" + query)).json()["items"] == []
    options = (await get("/api/sessions/history/filters")).json()
    assert options == {"providers": ["lmu"], "tracks": ["Public Ring"], "session_types": ["Race"]}
    assert "Secret Ring" not in json.dumps((await get("/api/sessions/recent-results")).json())


async def test_cursor_pointing_into_expired_territory_returns_nothing_expired(db):
    new, _ = await session(db, age=timedelta(days=1))
    old, _ = await session(db, age=timedelta(days=20))
    async with db.acquire() as conn:
        started = await conn.fetchval("SELECT started_at FROM sessions WHERE id=$1", old)
    cursor = history.encode_cursor(started + timedelta(seconds=1), uuid7())   # forged cursor just after the old one
    assert (await get(f"/api/sessions/history?cursor={cursor}")).json()["items"] == []
    assert str(new) in await listed()


async def test_navigation_never_names_an_expired_neighbour(db):
    prev, _ = await session(db, age=timedelta(days=9), stype="Qualifying")
    race, _ = await session(db, age=timedelta(days=1), previous=prev)
    nxt, _ = await session(db, age=timedelta(hours=1), stype="Race", previous=race)
    response = await get(f"/api/sessions/{race}/live")
    detail = response.json()["session"]
    assert detail["previous_session"] is None and detail["next_session"]["id"] == str(nxt)
    assert str(prev) not in response.text
    item = next(x for x in (await get("/api/sessions/history")).json()["items"] if x["id"] == str(race))
    assert item["previous_session"] is None
    assert (await get(f"/api/sessions/{nxt}/live")).json()["session"]["previous_session"]["id"] == str(race)


# --- time zones --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("zone,offset", [("UTC", 0), ("Europe/Berlin", 2), ("Pacific/Auckland", 13),
                                         ("America/Los_Angeles", -7), ("Asia/Kolkata", 5.5)])
async def test_boundary_is_independent_of_database_time_zone_and_dst(db, zone, offset):
    # 2026-03-29 is the European DST change: a calendar-based "7 days" would be 167 h or 169 h long here.
    now = datetime(2026, 3, 30, 12, 0, tzinfo=timezone.utc)
    window = visibility.public_window(now)
    async with db.acquire() as conn:
        await conn.execute(f"SET TIME ZONE '{zone}'")
        results = {}
        for label, delta in (("just_inside", WINDOW - timedelta(seconds=1)), ("exact", WINDOW),
                             ("just_outside", WINDOW + timedelta(seconds=1))):
            sid = uuid7()
            ended = (now - delta).astimezone(timezone(timedelta(hours=offset)))   # same instant, expressed in the local zone
            await conn.execute("""INSERT INTO sessions(id,simulator_provider,session_type,status,started_at,ended_at,
                last_seen_at) VALUES($1,'lmu','Race','complete',$2,$2,$2)""", sid, ended)
            results[label] = await visibility.session_visible(conn, sid, window)
        await conn.execute("RESET TIME ZONE")
    assert results == {"just_inside": True, "exact": False, "just_outside": False}


def test_window_requires_a_timezone_aware_clock():
    with pytest.raises(ValueError):
        visibility.public_window(datetime(2026, 1, 1))
    assert visibility.PUBLIC_WINDOW == timedelta(hours=168)


# --- response contents -------------------------------------------------------------------------------------------

FORBIDDEN = ("token", "secret", "password", "sha256", "database_url", "bootstrap", "api_key", "credential")
INTERNAL_KEYS = {"driver_id", "session_participant_id", "external_session_id", "game_version",
                 "previous_session_id", "token_sha256", "agent_id"}


def walk_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_keys(item)


async def test_public_responses_carry_no_credentials_or_internal_identifiers(db, clock):
    agent, sid, _ = await scoring_session(db, "leak")
    async with db.acquire() as conn:
        pid = await conn.fetchval("SELECT id FROM session_participants WHERE session_id=$1 AND driver_id=$2",
                                  sid, agent["driver_id"])
        await conn.execute("INSERT INTO strategy_samples(id,session_participant_id,fuel_l) VALUES($1,$2,40)",
                           uuid7(), pid)
        await conn.execute("UPDATE sessions SET external_session_id='ext-private', game_version='1.2.3' WHERE id=$1", sid)
        clock["now"] = await conn.fetchval("SELECT clock_timestamp()")
    paths = ["/api/live", "/api/sessions/live", "/api/sessions/history", "/api/sessions/history/filters",
             "/api/sessions/recent-results", f"/api/sessions/{sid}/live", f"/api/sessions/{sid}/vehicles",
             f"/api/sessions/{sid}/participants/{pid}/fuel", f"/api/sessions/{sid}/participants/{pid}/strategy",
             f"/api/drivers/{agent['slug']}/live", f"/api/drivers/{agent['slug']}/prerace"]
    for path in paths:
        response = await get(path)
        assert response.status_code == 200, path
        text = response.text.lower()
        assert not [word for word in FORBIDDEN if word in text], path
        assert "ext-private" not in text and "1.2.3" not in text, path
        assert not INTERNAL_KEYS & set(walk_keys(response.json())), path
    driver_live = (await get(f"/api/drivers/{agent['slug']}/live")).json()
    assert set(driver_live["driver"]) == {"slug", "display_name"}
    assert set(driver_live["session"]) == {"id", "track_name", "session_type", "simulator_provider", "started_at",
                                           "status", "weather"}
    assert driver_live["strategy"]["fuel_l"] == 40 and "id" not in driver_live["strategy"]


async def test_offline_driver_response_has_no_internal_id(db):
    agent = await make_agent(db, "offline")
    assert (await get(f"/api/drivers/{agent['slug']}/live")).json() == {
        "driver": {"slug": "offline", "display_name": "Same Name"}, "live": False}


# --- caching -----------------------------------------------------------------------------------------------------

async def test_every_public_response_is_no_store(db):
    sid, pid = await session(db, age=timedelta(days=1))
    expired, _ = await session(db, age=timedelta(days=10))
    for path in ["/health", "/", "/history", f"/sessions/{sid}/live", "/drivers/x/live", "/api/live",
                 "/api/sessions/live", "/api/sessions/history", "/api/sessions/history/filters",
                 "/api/sessions/recent-results", f"/api/sessions/{sid}/live", f"/api/sessions/{expired}/live",
                 f"/api/sessions/{sid}/vehicles", f"/api/sessions/{sid}/participants/{pid}/fuel",
                 f"/api/sessions/{sid}/participants/{pid}/strategy", "/api/drivers/nobody/live"]:
        assert (await get(path)).headers.get("cache-control") == "no-store", path


# --- frontend contract -------------------------------------------------------------------------------------------

def test_session_page_has_a_fallback_for_unavailable_sessions():
    page = (main.STATIC_DIR / "session.html").read_text(encoding="utf-8")
    assert "response.status === 404" in page and "Session not available" in page
    assert 'href="/history"' in page and "if (!sessionGone) setTimeout(refresh" in page


# --- unhandled errors keep the cache rule ------------------------------------------------------------------------

class ExplodingPool:
    """Every database access fails with a message that must never reach the client."""
    def acquire(self):
        raise RuntimeError("synthetic-db-failure with-sensitive-detail")


async def test_unhandled_exception_responses_are_no_store_and_do_not_leak(monkeypatch):
    monkeypatch.setattr(main, "pool", ExplodingPool())
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        for path in ("/health", "/api/sessions/history", "/api/sessions/recent-results",
                     f"/api/sessions/{uuid7()}/live"):
            response = await client.get(path)
            assert response.status_code == 500, path
            assert response.headers.get("cache-control") == "no-store", path
            assert response.text == "Internal Server Error", path
            assert "sensitive-detail" not in response.text and "synthetic-db-failure" not in response.text, path
        for path, status in (("/api/sessions/not-a-uuid/live", 422), ("/api/sessions/history?limit=0", 422),
                             ("/no-such-route", 404)):
            response = await client.get(path)
            assert response.status_code == status and response.headers.get("cache-control") == "no-store", path


async def test_http_exception_handling_is_unchanged_by_the_catch_all_handler(db):
    response = await get(f"/api/sessions/{uuid7()}/live")
    assert response.status_code == 404 and response.json() == {"detail": "session not found"}
    assert response.headers["cache-control"] == "no-store"
