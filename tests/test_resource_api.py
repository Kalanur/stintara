"""Synthetic database evidence for energy transport and read-only planning."""
import json

import httpx
import pytest

from agent.pitwall import normalize
from server.app import main
from server.app.protocol import Telemetry
from server.app.uuid7 import uuid7
from tests.test_pit_finish import setup_field


async def prepared(db, available=True):
    agent, sid, scoring = await setup_field(db)
    scoring['vehicles'][0]['energy_current_fraction'] = .63
    await main.handle_message(agent, 'lmu', 'scoring', scoring)
    await main.handle_message(agent, 'lmu', 'session_info', dict(track_name='Synthetic Circuit', session_laps=38))
    async with db.acquire() as conn:  # limits are captured at INSERT and immutable; this fixture sets the lap limit
        await conn.execute('UPDATE sessions SET session_laps=38,session_laps_confirmed=true WHERE id=$1', sid)
    kind, payload = normalize(dict(type='TelemetryUpdate', current_et=100, fuel=42, fuel_capacity=100,
                                   ve_available=available, ve_history=[1, .898, .796, .694, .592, .49, .4]))
    await main.handle_message(agent, 'lmu', kind, Telemetry.model_validate(payload).model_dump())
    async with db.acquire() as conn:
        pid = await conn.fetchval('SELECT id FROM session_participants WHERE session_id=$1', sid)
        for lap in range(20, 26):
            await conn.execute('''INSERT INTO laps(id,session_participant_id,lap_number,lap_time,fuel_remaining_l)
                VALUES($1,$2,$3,100,$4)''', uuid7(), pid, lap, 100-lap*2.8)
    return agent, sid, pid


async def test_resource_ingestion_api_readonly_membership_and_persisted_energy(db):
    _, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        row = await conn.fetchrow('SELECT * FROM strategy_samples WHERE session_participant_id=$1', pid)
        assert row['energy_current_fraction'] == .63 and row['energy_available'] is True
        assert row['energy_kind'] == 'VIRTUAL_ENERGY'
        assert json.loads(row['energy_history']) == [1, .898, .796, .694, .592, .49]
        before = [await conn.fetch('SELECT * FROM '+table+' ORDER BY id')
                  for table in ['strategy_samples', 'session_participants', 'laps']]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://localhost') as client:
        path = f'/api/sessions/{sid}/participants/{pid}/strategy'
        response = await client.get(path, params={'planned_stop_lap': 32})
        assert response.status_code == 200
        p = response.json()
        assert p['status'] == 'stop_required' and p['planned_stop_safe']
        assert p['resources'][0]['consumption_per_lap'] == pytest.approx(2.8)
        assert p['resources'][1]['consumption_per_lap'] == pytest.approx(.102)
        assert p['limiting_resource'] == 'energy' and p['reserve_laps'] == 1
        assert p['provider_pit_settings']['ve_target_percent'] == 72
        assert p['provider_pit_settings']['fuel_ratio_l_per_percent_ve'] == .28
        for value in ['0', '-1', '31.5', 'NaN']:
            assert (await client.get(path, params={'planned_stop_lap':value})).status_code == 422
        assert (await client.get(path, params={'planned_stop_lap':28})).json()['status'] == 'invalid_plan'
        assert (await client.get(f'/api/sessions/{uuid7()}/participants/{pid}/strategy')).status_code == 404
        assert (await client.get(f'/api/sessions/{sid}/participants/{uuid7()}/strategy')).status_code == 404
        assert (await client.post(path)).status_code == 405
    async with db.acquire() as conn:
        after = [await conn.fetch('SELECT * FROM '+table+' ORDER BY id')
                 for table in ['strategy_samples', 'session_participants', 'laps']]
        assert before == after


@pytest.mark.parametrize('available', [False, None])
async def test_resource_capability_fuel_only_unknown(db, available):
    _, sid, pid = await prepared(db, available)
    p = await main.api_participant_strategy(sid, pid, 32)
    if available is None:
        assert p['status'] == 'capability_unknown' and p['provider_pit_settings'] is None
    else:
        assert len(p['resources']) == 1
        assert p['provider_pit_settings']['fuel_service_mode'] == 'TARGET_LEVEL'
        assert 've_target_percent' not in p['provider_pit_settings']


@pytest.mark.parametrize('finish', [1, 2, 3, 99])
async def test_resource_finish_no_recommendation(db, finish):
    _, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        await conn.execute('UPDATE session_participants SET finish_status=$2 WHERE id=$1', pid, finish)
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['status'] == 'inactive' and p['provider_pit_settings'] is None
    assert p['resources'][0]['current'] == 42


async def test_resource_stale_session_clock_and_samples(db):
    agent, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        await conn.execute("UPDATE strategy_samples SET recorded_at=recorded_at-interval '30 seconds'")
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['provider_pit_settings'] is None
    assert p['resources'][0]['range_laps'] is None
    main.runtime[str(agent['id'])]['last_scoring_at'] -= 30
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['status'] == 'inactive' and p['planned_stop_lap'] is None


async def test_resource_timed_projection_api(db):
    _, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        await conn.execute('UPDATE sessions SET session_end_et_seconds=1200 WHERE id=$1', sid)
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['finish_projection'] == dict(kind='timed_estimate', finish_lap=40, finish_lap_min=39, finish_lap_max=41,
                                          uncertain=True, pace_seconds=100)


async def test_timed_pace_excludes_only_identified_pit_context(db):
    _, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        await conn.execute('UPDATE sessions SET session_end_et_seconds=1200 WHERE id=$1', sid)
        await conn.execute('DELETE FROM laps WHERE session_participant_id=$1', pid)
        for lap, seconds, in_pits in [(20, 90, False), (21, 100, False), (22, 110, False), (23, 400, True)]:
            await conn.execute('''INSERT INTO laps(id,session_participant_id,lap_number,lap_time,in_pits)
                VALUES($1,$2,$3,$4,$5)''', uuid7(), pid, lap, seconds, in_pits)
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['finish_projection']['pace_seconds'] == 100
    async with db.acquire() as conn:
        # The same slow lap without positive pit evidence must not be guessed away.
        await conn.execute('UPDATE laps SET in_pits=false WHERE lap_number=23 AND session_participant_id=$1', pid)
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['finish_projection']['pace_seconds'] == 105
    async with db.acquire() as conn:
        await conn.execute('UPDATE laps SET in_pits=true WHERE lap_number>=22 AND session_participant_id=$1', pid)
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['finish_projection']['kind'] == 'unavailable'  # Only two eligible laps remain.


async def checkpoints_for(db, pid, levels, start=1, **extra):
    async with db.acquire() as conn:
        await conn.execute('DELETE FROM laps WHERE session_participant_id=$1', pid)
        for lap, level in enumerate(levels, start):
            await conn.execute('''INSERT INTO laps(id,session_participant_id,lap_number,lap_time,fuel_remaining_l,
                energy_remaining_fraction) VALUES($1,$2,$3,100,$4,$5)''', uuid7(), pid, lap, 100 - lap * 2.8, level)


async def test_real_world_null_ve_history_uses_lap_checkpoint_energy(db):
    """Pitwall ve_history is null in real captures: VE consumption must come from lap checkpoints."""
    agent, sid, pid = await prepared(db)
    async with db.acquire() as conn:
        await conn.execute("UPDATE strategy_samples SET energy_history='[]'::jsonb")
    p = await main.api_participant_strategy(sid, pid, 32)
    assert p['status'] == 'collecting_or_stale' and p['provider_pit_settings'] is None
    assert p['resources'][1]['current'] == .63 and p['resources'][1]['state'] == 'collecting'
    await checkpoints_for(db, pid, [.9, .86, .83, .79, .76, .72])
    p = await main.api_participant_strategy(sid, pid, 32)
    energy = p['resources'][1]
    assert energy['state'] == 'ready' and energy['consumption_per_lap'] == pytest.approx(.04)
    assert p['diagnostics']['energy']['source'] == 'lap_checkpoints'
    assert p['provider_pit_settings']['energy_kind'] == 'VIRTUAL_ENERGY'


async def test_lap_snapshot_stores_fresh_scoring_ve_only(db):
    from tests.test_pit_finish import snapshot
    agent, sid, _ = await prepared_scoring(db)
    await snapshot(agent, lap=11)
    stale_state = main.runtime[str(agent['id'])]
    stale_state['last_scoring_at'] -= 30
    await snapshot(agent, lap=12)
    stale_state['last_scoring_at'] += 30
    stale_state['scoring']['vehicles'][0]['energy_current_fraction'] = None  # Unknown level is stored as NULL.
    await snapshot(agent, lap=13)
    async with db.acquire() as conn:
        rows = {r['lap_number']: r['energy_remaining_fraction']
                for r in await conn.fetch('SELECT lap_number,energy_remaining_fraction FROM laps')}
    assert rows == {11: pytest.approx(.63), 12: None, 13: None}


async def prepared_scoring(db):
    agent, sid, scoring = await setup_field(db)
    scoring['vehicles'][0]['energy_current_fraction'] = .63
    await main.handle_message(agent, 'lmu', 'scoring', scoring)
    return agent, sid, scoring


async def timed_race(db, end_et, lap_dist=None, track_length=3000, fuel_l=None):
    agent, sid, pid = await prepared(db, available=False)     # fuel only: 42 L at 2.8 L/lap = 15 laps of range
    async with db.acquire() as conn:
        await conn.execute('UPDATE sessions SET session_end_et_seconds=$2,session_laps=NULL,track_length_m=$3 WHERE id=$1',
                           sid, end_et, track_length)
        if fuel_l is not None:
            await conn.execute('UPDATE strategy_samples SET fuel_l=$1', fuel_l)
    vehicle = dict(id=7, driver_name='Synthetic Driver', position=1, total_laps=28, in_pits=False,
                   time_behind_leader=0, laps_behind_leader=0)
    if lap_dist is not None:
        vehicle['lap_dist'] = lap_dist
    await main.handle_message(agent, 'lmu', 'scoring', dict(session_type='Race', session_time=100,
                                                            player_vehicle_id=7, vehicles=[vehicle]))
    return await main.api_participant_strategy(sid, pid, None)


async def test_str001_reserve_only_with_known_lap_phase_gives_no_stop_instruction(db):
    # 1350 s left at 100 s/lap, half way through lap 29: earliest finish L42, planning bound L43; range 15 laps.
    p = await timed_race(db, 1450, lap_dist=1500)
    assert p['finish_projection'] == dict(kind='timed_estimate', finish_lap=43, finish_lap_min=42, finish_lap_max=44,
                                          uncertain=True, pace_seconds=100)
    assert p['lap_phase_known'] is True
    assert p['status'] == 'finish_reachable_low_reserve' and p['finish_certain'] is False
    assert p['planned_stop_lap'] is None and p['provider_pit_settings'] is None and p['shortfall'] == []
    assert [r['resource_kind'] for r in p['reserve_shortfall']] == ['fuel']


@pytest.mark.parametrize('lap_dist,track', [(None, 3000), (1500, None), (4000, 3000)])   # no position, no length, nonsense
async def test_str001_unknown_lap_phase_stays_conservative_but_advisory_only(db, lap_dist, track):
    p = await timed_race(db, 1450, lap_dist=lap_dist, track_length=track)
    assert p['lap_phase_known'] is False
    assert p['status'] == 'finish_reachable_low_reserve' and p['provider_pit_settings'] is None


async def test_str001_genuine_fuel_shortage_still_gets_a_stop_and_settings(db):
    p = await timed_race(db, 1450, lap_dist=1500, fuel_l=20)    # 7.1 laps of fuel for 14.5 needed
    assert p['status'] == 'stop_required' and p['limiting_resource'] == 'fuel'
    assert p['planned_stop_lap'] is not None and p['provider_pit_settings']['fuel_target_l'] > 0
