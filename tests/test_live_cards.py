"""#70: verified Stintara drivers on the live session cards (`/api/sessions/live` -> `verified_drivers`).

Synthetic data only. The driver of a card comes exclusively from the token-authenticated agent binding
(`VERIFIED_BINDING_SQL`): participant bound to the driver, an enabled agent of that same driver and that agent's fresh,
not ended observation of the session. Participant display names never produce a chip.
"""
import time

import httpx
import pytest

from server.app import main
from server.app.uuid7 import uuid7
from tests.conftest import make_agent

CARD_KEYS = {"id", "track_name", "session_type", "simulator_provider", "started_at", "participant_count",
             "verified_drivers"}


async def get(path, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as client:
        return await client.get(path, **kwargs)


async def cards():
    response = await get("/api/sessions/live")
    assert response.status_code == 200
    return {item["id"]: item for item in response.json()}


def chips(card):
    return [d["slug"] for d in card["verified_drivers"]]


async def live_session(db, track="Synthetic Ring", stype="Race", status="live"):
    sid = uuid7()
    async with db.acquire() as conn:
        await conn.execute("""INSERT INTO sessions(id,simulator_provider,session_type,track_name,status)
            VALUES($1,'lmu',$2,$3,$4)""", sid, stype, track, status)
    return sid


async def participant(db, sid, vehicle, name="Same Name", driver=None):
    pid = uuid7()
    async with db.acquire() as conn:
        await conn.execute("""INSERT INTO session_participants(id,session_id,driver_id,provider,local_vehicle_id,
            display_name,position) VALUES($1,$2,$3,'lmu',$4,$5,$4)""",
                           pid, sid, driver["driver_id"] if driver else None, vehicle, name)
    return pid


async def observe(db, sid, agent, age=1.0, ended=False):
    async with db.acquire() as conn:
        await conn.execute("""INSERT INTO session_observations(id,session_id,agent_id,last_seen_at,ended_at)
            VALUES($1,$2,$3,now() - make_interval(secs => $4),CASE WHEN $5 THEN now() END)""",
                           uuid7(), sid, agent["id"], age, ended)


async def bound_session(db, *drivers, track="Synthetic Ring"):
    """A live session with one bound participant and one fresh observation per driver, plus one unbound entrant."""
    sid = await live_session(db, track)
    for number, driver in enumerate(drivers, start=1):
        await participant(db, sid, number, name=driver["display_name"], driver=driver)
        await observe(db, sid, driver)
    await participant(db, sid, 99, name="Unbound Entrant")
    return sid


async def spectator(db, sid, name="spectator"):
    """A fresh observation by an agent whose driver is not a participant: keeps the session live, binds nobody."""
    agent = await make_agent(db, name)
    await observe(db, sid, agent)
    return agent


# --- splits and convergence --------------------------------------------------------------------------------------

@pytest.mark.parametrize("order", [("one", "two"), ("two", "one")])
async def test_parallel_splits_of_same_track_type_and_size_show_only_their_own_driver(db, order):
    """Real ingest: two agents in two splits with identical track, type, field size and participant names."""
    agents = {name: await make_agent(db, name) for name in order}
    sessions = {}
    for name in order:
        agent = agents[name]
        await main.handle_message(agent, "lmu", "session_info", {"track_name": "Imola"})
        await main.handle_message(agent, "lmu", "scoring", {
            "session_type": "Race", "session_time": 100.0, "player_vehicle_id": 7,
            "vehicles": [{"id": 7, "driver_name": "Same Name", "position": 1, "total_laps": 1},
                         {"id": 8, "driver_name": "Same Name", "position": 2, "total_laps": 1}]})
        sessions[name] = main.runtime[str(agent["id"])]["session_id"]
    assert sessions["one"] != sessions["two"]                     # split isolation is unchanged
    listed = await cards()
    assert chips(listed[str(sessions["one"])]) == ["one"]
    assert chips(listed[str(sessions["two"])]) == ["two"]
    assert listed[str(sessions["one"])]["participant_count"] == listed[str(sessions["two"])]["participant_count"] == 2


async def test_agent_observing_another_split_never_lends_its_driver_to_this_card(db):
    """Driver B is bound to a participant here, but B's agent observes a different session (cross-assignment)."""
    a, b = await make_agent(db, "alpha"), await make_agent(db, "bravo")
    here = await live_session(db)
    await participant(db, here, 1, driver=a)
    await participant(db, here, 2, driver=b)
    await observe(db, here, a)
    elsewhere = await bound_session(db, b)
    listed = await cards()
    assert chips(listed[str(here)]) == ["alpha"]
    assert chips(listed[str(elsewhere)]) == ["bravo"]


async def test_converged_session_with_two_agents_lists_both_sorted_and_deduplicated(db):
    zeta = await make_agent(db, "zeta", "Zeta Driver")
    alpha = await make_agent(db, "alpha", "Alpha Driver")
    sid = await bound_session(db, zeta, alpha)
    second_agent_of_alpha = uuid7()                         # a second fresh agent of the same driver: still one chip
    async with db.acquire() as conn:
        await conn.execute("INSERT INTO agents(id,driver_id,name,token_sha256) VALUES($1,$2,'alpha-2',$3)",
                           second_agent_of_alpha, alpha["driver_id"], main.token_hash("test-token-alpha-2"))
    await observe(db, sid, {"id": second_agent_of_alpha})
    card = (await cards())[str(sid)]
    assert card["verified_drivers"] == [{"slug": "alpha", "display_name": "Alpha Driver"},
                                        {"slug": "zeta", "display_name": "Zeta Driver"}]


# --- no binding, names, ambiguity --------------------------------------------------------------------------------

async def test_session_without_binding_has_no_chip_even_when_names_match(db):
    driver = await make_agent(db, "named", "Exact Name")
    sid = await live_session(db)
    await participant(db, sid, 1, name="Exact Name")         # same display name, but no driver_id binding
    await observe(db, sid, driver)                           # the driver's agent even observes this session
    card = (await cards())[str(sid)]
    assert card["verified_drivers"] == []
    assert "Exact Name" not in str(card)


async def test_ambiguous_double_binding_is_fail_closed(db):
    """#63: one driver bound to two participants of one session shows no chip; an unambiguous driver still does."""
    twice, once = await make_agent(db, "twice"), await make_agent(db, "once")
    sid = await live_session(db)
    await participant(db, sid, 1, driver=twice)
    await participant(db, sid, 2, driver=twice)
    await participant(db, sid, 3, driver=once)
    await observe(db, sid, twice)
    await observe(db, sid, once)
    assert chips((await cards())[str(sid)]) == ["once"]
    # The public driver<->session listing applies the same fail-closed rule.
    assert sorted(row["slug"] for row in (await get("/api/live")).json()) == ["once"]
    # Driver Live keeps following the session (its own view must not go offline for the rest of a #63 session) but
    # has no focus participant; the pre-race evidence stays empty. Both are the unchanged ambiguity handling.
    live = (await get("/api/drivers/twice/live")).json()
    assert live["live"] is True and live["session"]["id"] == str(sid) and live["focus"] is None
    prerace = (await get("/api/drivers/twice/prerace")).json()
    assert prerace["evidence"] is None and prerace["context"] is None


# --- freshness, ended, disabled ----------------------------------------------------------------------------------

@pytest.mark.parametrize("age,shown", [(1.0, True), (14.0, True), (16.0, False), (600.0, False)])
async def test_stale_observation_removes_the_chip(db, age, shown):
    driver = await make_agent(db, "stale")
    sid = await live_session(db)
    await participant(db, sid, 1, driver=driver)
    await observe(db, sid, driver, age=age)
    await spectator(db, sid)                                 # keeps the session itself live
    assert chips((await cards())[str(sid)]) == (["stale"] if shown else [])


async def test_ended_observation_removes_the_chip(db):
    driver = await make_agent(db, "ended")
    sid = await live_session(db)
    await participant(db, sid, 1, driver=driver)
    await observe(db, sid, driver, ended=True)
    await spectator(db, sid)
    assert chips((await cards())[str(sid)]) == []


async def test_only_stale_observations_hide_the_whole_card(db):
    driver = await make_agent(db, "gone")
    sid = await live_session(db)
    await participant(db, sid, 1, driver=driver)
    await observe(db, sid, driver, age=16.0)
    assert str(sid) not in await cards()


async def test_disabled_agent_removes_the_chip_everywhere(db):
    driver = await make_agent(db, "disabled")
    sid = await bound_session(db, driver)
    await spectator(db, sid)
    assert chips((await cards())[str(sid)]) == ["disabled"]
    async with db.acquire() as conn:
        await conn.execute("UPDATE agents SET enabled=false WHERE id=$1", driver["id"])
    assert chips((await cards())[str(sid)]) == []
    assert [row for row in (await get("/api/live")).json() if row["slug"] == "disabled"] == []
    assert (await get("/api/drivers/disabled/live")).json()["live"] is False
    assert (await get("/api/drivers/disabled/prerace")).json()["context"] is None


async def test_enabled_second_agent_keeps_the_binding_when_one_agent_is_disabled(db):
    driver = await make_agent(db, "two-agents")
    sid = await bound_session(db, driver)
    other = uuid7()
    async with db.acquire() as conn:
        await conn.execute("INSERT INTO agents(id,driver_id,name,token_sha256) VALUES($1,$2,'two-agents-b',$3)",
                           other, driver["driver_id"], main.token_hash("test-token-two-agents-b"))
        await conn.execute("UPDATE agents SET enabled=false WHERE id=$1", driver["id"])
    await observe(db, sid, {"id": other})
    assert chips((await cards())[str(sid)]) == ["two-agents"]


@pytest.mark.parametrize("status", ["complete", "archived"])
async def test_non_live_sessions_are_not_listed_even_with_a_fresh_observation(db, status):
    driver = await make_agent(db, "done")
    sid = await live_session(db, status=status)
    await participant(db, sid, 1, driver=driver)
    await observe(db, sid, driver)
    assert str(sid) not in await cards()


# --- contract ----------------------------------------------------------------------------------------------------

async def test_card_allowlist_carries_only_public_driver_fields(db):
    driver = await make_agent(db, "allow", "Allow Driver")
    sid = await bound_session(db, driver)
    async with db.acquire() as conn:
        await conn.execute("UPDATE sessions SET external_session_id='ext-private', game_version='9.8.7' WHERE id=$1",
                           sid)
    response = await get("/api/sessions/live")
    assert response.headers["cache-control"] == "no-store"
    card = {item["id"]: item for item in response.json()}[str(sid)]
    assert set(card) == CARD_KEYS
    assert card["verified_drivers"] == [{"slug": "allow", "display_name": "Allow Driver"}]
    text = response.text
    for secret in (str(driver["id"]), str(driver["driver_id"]), main.token_hash("test-token-allow"), "test-token",
                   "ext-private", "9.8.7", "Unbound Entrant", "token", "agent", "driver_id"):
        assert secret not in text, secret


async def test_cards_and_api_live_apply_the_same_binding_rule(db):
    """Every (session, driver) pair of /api/live is on the cards and vice versa, ambiguous bindings included."""
    a, b, c, d, e, f = [await make_agent(db, name) for name in ("rule-a", "rule-b", "rule-c", "rule-d", "rule-e", "rule-f")]
    await bound_session(db, a, b)                            # converged, two drivers
    await bound_session(db, c, track="Other Track")
    stale = await live_session(db)                           # stale binding next to a fresh spectator
    await participant(db, stale, 1, driver=d)
    await observe(db, stale, d, age=20.0)
    await spectator(db, stale, "rule-spectator")
    disabled = await bound_session(db, e)
    async with db.acquire() as conn:
        await conn.execute("UPDATE agents SET enabled=false WHERE id=$1", e["id"])
    await spectator(db, disabled, "rule-spectator-2")
    ambiguous = await bound_session(db, f, track="Ambiguous Track")
    await participant(db, ambiguous, 2, driver=f)               # #63: rule-f is bound twice in this session
    from_cards = {(sid, d["slug"]) for sid, card in (await cards()).items() for d in card["verified_drivers"]}
    from_live = {(row["session_id"], row["slug"]) for row in (await get("/api/live")).json()}
    assert from_cards == from_live
    assert {slug for _, slug in from_cards} == {"rule-a", "rule-b", "rule-c"}


async def test_driver_live_still_follows_its_verified_session(db):
    """Regression of the shared predicate: Driver Live and the pre-race evidence keep selecting the bound session."""
    driver = await make_agent(db, "follow")
    old = await bound_session(db, driver, track="Old Track")
    async with db.acquire() as conn:
        await conn.execute("UPDATE session_observations SET ended_at=now() WHERE session_id=$1", old)
    await spectator(db, old)
    new = await bound_session(db, driver, track="New Track")
    live = (await get("/api/drivers/follow/live")).json()
    assert live["live"] is True and live["session"]["id"] == str(new)
    assert live["driver"] == {"slug": "follow", "display_name": "Same Name"}
    prerace = (await get("/api/drivers/follow/prerace")).json()
    assert prerace["context"]["session_id"] == str(new)


# --- query count and cost ----------------------------------------------------------------------------------------

class CountingPool:
    """Counts the statements the endpoint sends; proves one query regardless of the number of sessions."""

    def __init__(self, pool):
        self.pool, self.calls = pool, 0

    def acquire(self):
        outer = self

        class Acquire:
            async def __aenter__(self):
                self.ctx = outer.pool.acquire()
                conn = await self.ctx.__aenter__()

                class Conn:
                    def __getattr__(self, name):
                        attribute = getattr(conn, name)
                        if name in ("fetch", "fetchrow", "fetchval", "execute"):
                            async def counted(*args, **kwargs):
                                outer.calls += 1
                                return await attribute(*args, **kwargs)
                            return counted
                        return attribute
                return Conn()

            async def __aexit__(self, *exc):
                return await self.ctx.__aexit__(*exc)
        return Acquire()


async def test_one_query_for_many_sessions_and_drivers(db, monkeypatch):
    for n in range(30):
        drivers = [await make_agent(db, f"load-{n}-{k}") for k in range(3)]
        sid = await bound_session(db, *drivers, track=f"Track {n}")
        for k in range(20):
            await participant(db, sid, 100 + k, name=f"Field {k}")
    counting = CountingPool(db)
    monkeypatch.setattr(main, "pool", counting)
    started = time.perf_counter()
    listed = await cards()
    elapsed = time.perf_counter() - started
    assert counting.calls == 1
    assert len(listed) == 30 and all(len(card["verified_drivers"]) == 3 for card in listed.values())
    print(f"/api/sessions/live with 30 sessions x 24 participants x 3 drivers: {elapsed * 1000:.1f} ms")
    assert elapsed < 1.0


# --- short link --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("slug,location", [
    ("known", "/drivers/known/live"),
    ("nobody-here", "/drivers/nobody-here/live"),
    ("a b?c=1&d", "/drivers/a%20b%3Fc%3D1%26d/live"),
    ("<script>", "/drivers/%3Cscript%3E/live"),
])
async def test_short_driver_link_redirects_identically_for_known_and_unknown_slugs(db, slug, location):
    await make_agent(db, "known")
    from urllib.parse import quote
    response = await get(f"/live/{quote(slug, safe='')}", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == location
    assert response.headers["cache-control"] == "no-store"
    assert response.content == b""
