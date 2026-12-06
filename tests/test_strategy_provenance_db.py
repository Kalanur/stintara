"""#108: strategy samples need a current, verified binding to the player vehicle (synthetic data, PostgreSQL).

A telemetry message carries no vehicle identity. The server therefore stores it as the driver's strategy sample only
while the agent's current scoring frame shows a player vehicle that is the participant bound to that driver, the
driver binding is unique, the Pitwall connection (source epoch) is the one that delivered that scoring frame, the
agent is enabled and its observation of the session is open. Everything else fails closed.
"""
import time

from server.app import main
from server.app.uuid7 import uuid7
from tests.conftest import make_agent

FIELD = [{"id": 7, "driver_name": "Me", "position": 1, "total_laps": 3},
         {"id": 8, "driver_name": "Other", "position": 2, "total_laps": 3}]


def frame(player, t=100.0, vehicles=FIELD, session_type="Race"):
    return {"session_type": session_type, "session_time": t, "player_vehicle_id": player, "vehicles": vehicles}


async def start(agent, player=7, epoch="e1", t=100.0):
    await main.handle_message(agent, "lmu", "connection",
                              {"telemetry_valid": True, "game_connected": True, "plugin_version": "x"}, epoch)
    await main.handle_message(agent, "lmu", "session_info", {"track_name": "Synthetic"}, epoch)
    await main.handle_message(agent, "lmu", "scoring", frame(player, t), epoch)


async def scoring(agent, player, t, epoch="e1", vehicles=FIELD):
    await main.handle_message(agent, "lmu", "scoring", frame(player, t, vehicles), epoch)


async def telemetry(db, agent, fuel, t=100.5, epoch="e1"):
    """One telemetry message; the 1 Hz sampling gates are cleared so each call is judged on provenance alone."""
    main.runtime[str(agent["id"])]["last_sample_at"] = None
    async with db.acquire() as conn:
        await conn.execute("UPDATE strategy_samples SET recorded_at=recorded_at - interval '5 seconds'")
    await main.handle_message(agent, "lmu", "telemetry",
                              {"current_et": t, "fuel": fuel, "fuel_capacity": 100.0, "tires": []}, epoch)


async def samples(db):
    async with db.acquire() as conn:
        rows = await conn.fetch("""SELECT ss.fuel_l, sp.local_vehicle_id FROM strategy_samples ss
            JOIN session_participants sp ON sp.id=ss.session_participant_id ORDER BY ss.recorded_at, ss.id""")
    return [(r["fuel_l"], r["local_vehicle_id"]) for r in rows]


async def test_unique_own_binding_stores_samples(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await telemetry(db, agent, 50.0)
    await telemetry(db, agent, 49.0, 101.0)
    assert await samples(db) == [(50.0, 7), (49.0, 7)]


async def test_no_player_vehicle_at_session_start(db):
    agent = await make_agent(db, "spectator")
    await start(agent, player=-1)
    await telemetry(db, agent, 12.0)
    assert await samples(db) == []


async def test_player_lost_mid_session(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await telemetry(db, agent, 50.0)
    await scoring(agent, -1, 101.0)
    await telemetry(db, agent, 12.0, 101.2)
    assert await samples(db) == [(50.0, 7)]


async def test_player_none_is_not_a_player(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await scoring(agent, None, 101.0)
    await telemetry(db, agent, 12.0, 101.2)
    assert await samples(db) == []


async def test_player_id_absent_from_the_field(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await scoring(agent, 99, 101.0)       # a player id that is not a vehicle of this frame
    await telemetry(db, agent, 12.0, 101.2)
    assert await samples(db) == []


async def test_bound_player_slot_missing_from_the_current_frame(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await scoring(agent, 7, 101.0, vehicles=[FIELD[1]])    # slot 7 is still the player id, but not part of this frame
    await telemetry(db, agent, 12.0, 101.2)
    assert await samples(db) == []


async def test_vehicle_change_to_an_unbound_slot_and_back(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await scoring(agent, 8, 101.0)
    await telemetry(db, agent, 33.0, 101.2)               # new vehicle: never attributed to the old participant
    assert await samples(db) == []
    await scoring(agent, 7, 102.0)                        # back in the originally bound vehicle
    await telemetry(db, agent, 44.0, 102.2)
    assert await samples(db) == [(44.0, 7)]


async def test_ambiguous_driver_binding_stores_nothing(db):
    agent = await make_agent(db, "me")
    await start(agent)
    async with db.acquire() as conn:                       # a stale mapping binds the driver to a second slot
        await conn.execute("UPDATE session_participants SET driver_id=$1 WHERE local_vehicle_id=8", agent["driver_id"])
    await telemetry(db, agent, 50.0)
    assert await samples(db) == []


async def test_slot_reused_by_another_drivers_agent(db):
    owner = await make_agent(db, "owner")
    await start(owner)                                     # slot 7 is bound to the owner
    other = await make_agent(db, "other")
    await start(other)                                     # the other agent's player vehicle is also slot 7
    shared = main.runtime[str(owner["id"])]["session_id"]
    async with db.acquire() as conn:                       # the same session: the other agent observes the owner's field
        await conn.execute("INSERT INTO session_observations(id,session_id,agent_id) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                           uuid7(), shared, other["id"])
    main.runtime[str(other["id"])]["session_id"] = shared
    await telemetry(db, other, 12.0)
    assert await samples(db) == []                         # slot 7 belongs to the owner, not to this agent's driver
    await telemetry(db, owner, 50.0)
    assert await samples(db) == [(50.0, 7)]


async def test_scoring_from_another_connection_epoch(db):
    agent = await make_agent(db, "me")
    await start(agent, epoch="e1")
    await telemetry(db, agent, 50.0, 100.5, epoch="e2")    # telemetry of a Pitwall connection that sent no scoring yet
    assert await samples(db) == []
    await scoring(agent, 7, 101.0, epoch="e2")
    await telemetry(db, agent, 49.0, 101.2, epoch="e2")    # the new connection's own scoring confirms the binding
    assert await samples(db) == [(49.0, 7)]


async def test_legacy_agent_without_epochs_keeps_working(db):
    agent = await make_agent(db, "me")
    await start(agent, epoch=None)
    await telemetry(db, agent, 50.0, epoch=None)
    assert await samples(db) == [(50.0, 7)]


async def test_telemetry_without_epoch_after_epoched_scoring(db):
    agent = await make_agent(db, "me")
    await start(agent, epoch="e1")
    await telemetry(db, agent, 50.0, epoch=None)
    assert await samples(db) == []


async def test_stale_scoring_stores_nothing(db):
    agent = await make_agent(db, "me")
    await start(agent)
    main.runtime[str(agent["id"])]["last_scoring_at"] = time.monotonic() - 16
    await telemetry(db, agent, 50.0)
    assert await samples(db) == []


async def test_delayed_telemetry_from_the_past_is_dropped(db):
    agent = await make_agent(db, "me")
    await start(agent, t=200.0)
    await telemetry(db, agent, 50.0, t=190.0)              # more than 2 s behind the scoring clock
    assert await samples(db) == []


async def test_disabled_agent_stores_nothing(db):
    agent = await make_agent(db, "me")
    await start(agent)
    async with db.acquire() as conn:
        await conn.execute("UPDATE agents SET enabled=false WHERE id=$1", agent["id"])
    await telemetry(db, agent, 50.0)
    assert await samples(db) == []


async def test_ended_observation_stores_nothing(db):
    agent = await make_agent(db, "me")
    await start(agent)
    async with db.acquire() as conn:
        await conn.execute("UPDATE session_observations SET ended_at=now() WHERE agent_id=$1", agent["id"])
    await telemetry(db, agent, 50.0)
    assert await samples(db) == []


async def test_invalid_telemetry_stores_nothing(db):
    agent = await make_agent(db, "me")
    await start(agent)
    main.runtime[str(agent["id"])]["telemetry_valid"] = False
    await telemetry(db, agent, 50.0)
    assert await samples(db) == []


async def test_driver_live_does_not_present_an_old_sample_as_current(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await telemetry(db, agent, 50.0)
    live = await main.api_driver_live("me")
    assert live["strategy"]["fuel_l"] == 50.0 and live["strategy_last_known"] is None
    async with db.acquire() as conn:                       # the car was lost long ago; the stored sample is history
        await conn.execute("UPDATE strategy_samples SET recorded_at=now() - interval '60 seconds'")
    live = await main.api_driver_live("me")
    assert live["strategy"] is None and live["strategy_last_known"]["fuel_l"] == 50.0
    async with db.acquire() as conn:                       # stored history itself is untouched
        assert await conn.fetchval("SELECT count(*) FROM strategy_samples") == 1


async def test_telemetry_from_before_a_session_reset_is_dropped(db):
    agent = await make_agent(db, "me")
    await start(agent, t=900.0)
    await telemetry(db, agent, 50.0, t=900.5)
    await scoring(agent, 7, 1.0)                           # the session restarted: the scoring clock is back at 1 s
    await telemetry(db, agent, 12.0, t=900.7)              # delayed telemetry of the previous session
    assert await samples(db) == [(50.0, 7)]
    await telemetry(db, agent, 49.0, t=1.5)                # telemetry of the new clock is accepted again
    assert (49.0, 7) in await samples(db)


async def test_telemetry_ahead_of_scoring_is_dropped(db):
    agent = await make_agent(db, "me")
    await start(agent, t=100.0)
    await telemetry(db, agent, 12.0, t=160.0)
    assert await samples(db) == []


async def test_persisted_vehicle_change_makes_the_binding_ambiguous_and_stays_closed(db):
    """Once the scoring persistence has bound the new slot too, the driver is bound twice (#63): fail closed."""
    agent = await make_agent(db, "me")
    await start(agent)
    main.runtime[str(agent["id"])]["last_persisted_scoring"] = None     # the 1 Hz persistence runs for the next frame
    await scoring(agent, 8, 101.0)
    async with db.acquire() as conn:
        bound = [r["local_vehicle_id"] for r in await conn.fetch(
            "SELECT local_vehicle_id FROM session_participants WHERE driver_id=$1 ORDER BY 1", agent["driver_id"])]
    assert bound == [7, 8]
    await telemetry(db, agent, 33.0, 101.2)
    await scoring(agent, 7, 102.0)
    await telemetry(db, agent, 44.0, 102.2)
    assert await samples(db) == []


async def test_lap_sensor_ownership_is_unchanged(db):
    """#59 is independent of this guard. Positive control: with an observed crossing the owner's values persist; once
    the player vehicle is lost no crossing can be observed and the next checkpoint carries no sensor values."""
    from tests.test_lap_sensors_db import checkpoint, field, frame, lap_row, send, start_lap
    owner, _observer, sid = await field(db)
    await start_lap(owner, 0, 5)
    await send(owner, checkpoint(0, lap=5))
    assert (await lap_row(db, sid, 0, 5))["fuel_remaining_l"] == 41.5
    await frame(owner, -1, 5)
    await send(owner, checkpoint(0, lap=6, lap_time=91.0))
    row = await lap_row(db, sid, 0, 6)
    assert row is not None and row["fuel_remaining_l"] is None


async def test_counter_check_unrelated_participant_is_never_chosen(db):
    """The participant comes from the verified slot, not from `driver_id = agent LIMIT 1`."""
    agent = await make_agent(db, "me")
    await start(agent)
    async with db.acquire() as conn:
        await conn.execute("INSERT INTO session_participants(id,session_id,provider,local_vehicle_id,display_name,driver_id)"
                           " SELECT $1,session_id,'lmu',55,'Phantom',NULL FROM session_participants LIMIT 1", uuid7())
    await telemetry(db, agent, 50.0)
    assert await samples(db) == [(50.0, 7)]


async def test_fresh_sample_after_player_loss_is_last_known_not_current(db):
    """A sample younger than 15 s is still stored history once the agent's frame no longer shows the player car."""
    agent = await make_agent(db, "me")
    await start(agent)
    await telemetry(db, agent, 50.0)
    await scoring(agent, -1, 101.0)
    live = await main.api_driver_live("me")
    assert live["strategy"] is None and live["strategy_last_known"]["fuel_l"] == 50.0
    await scoring(agent, 7, 102.0)                         # the player car is back: the same sample is current again
    live = await main.api_driver_live("me")
    assert live["strategy"]["fuel_l"] == 50.0 and live["strategy_last_known"] is None


async def test_driver_live_without_any_sample(db):
    agent = await make_agent(db, "me")
    await start(agent)
    live = await main.api_driver_live("me")
    assert live["strategy"] is None and live["strategy_last_known"] is None


async def test_telemetry_without_a_clock_is_not_attributed(db):
    agent = await make_agent(db, "me")
    await start(agent)
    main.runtime[str(agent["id"])]["last_sample_at"] = None
    await main.handle_message(agent, "lmu", "telemetry", {"current_et": None, "fuel": 12.0, "fuel_capacity": 100.0, "tires": []}, "e1")
    await main.handle_message(agent, "lmu", "telemetry", {"fuel": 12.0, "fuel_capacity": 100.0, "tires": []}, "e1")
    assert await samples(db) == []


async def test_scoring_without_a_clock_does_not_attribute_telemetry(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await main.handle_message(agent, "lmu", "scoring",
                              {"session_type": "Race", "session_time": None, "player_vehicle_id": 7, "vehicles": FIELD}, "e1")
    await telemetry(db, agent, 12.0)
    assert await samples(db) == []


async def test_reconnect_before_new_scoring_cancels_current(db):
    agent = await make_agent(db, "me")
    await start(agent, epoch="e1")
    await telemetry(db, agent, 50.0)
    assert (await main.api_driver_live("me"))["strategy"]["fuel_l"] == 50.0
    # A new Pitwall connection announces itself (any message) before its first scoring frame arrives.
    await main.handle_message(agent, "lmu", "race_control", {}, "e2")
    live = await main.api_driver_live("me")
    assert live["strategy"] is None and live["strategy_last_known"]["fuel_l"] == 50.0


async def test_conflicting_agent_states_resolve_conservatively(db):
    agent = await make_agent(db, "me")
    await start(agent)
    await telemetry(db, agent, 50.0)
    sid = main.runtime[str(agent["id"])]["session_id"]
    other_state = {"driver_slug": "me", "session_id": sid, "last_scoring_at": time.monotonic(),
                   "scoring": frame(-1, 101.0), "scoring_epoch": "e1", "source_epoch": "e1"}
    main.runtime["second-agent-state"] = other_state       # a second state of the same driver reports player loss
    try:
        live = await main.api_driver_live("me")
        assert live["strategy"] is None and live["strategy_last_known"]["fuel_l"] == 50.0
        other_state["last_scoring_at"] = time.monotonic() - 60      # once that state is stale it no longer counts
        assert (await main.api_driver_live("me"))["strategy"]["fuel_l"] == 50.0
    finally:
        main.runtime.pop("second-agent-state", None)
