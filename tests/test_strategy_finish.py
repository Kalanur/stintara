"""STR-001: finish range, reserve-only vs genuine shortage, last-lap and boundary behaviour. Wholly synthetic data."""
import math

import pytest

from server.app.lmu_resources import pit_settings
from server.app.prerace import plan_prerace
from server.app.resource_strategy import finish_projection, lap_fraction, plan_resources, resource

URGENT = {'stop_required', 'box_this_lap', 'unsafe_plan', 'finish_shortfall'}
CLOCK_END, LAPPED_PACE, LEADER_LAPS, LAPPED_LAPS = 4800.0, 117.5, 42, 41   # 80 min; leader 42, lapped car 41 laps
CONSUMPTION, VE_USE = 2.6, .05


def res(fuel_range, ve_range=None, fuel_use=CONSUMPTION, ve_use=VE_USE):
    ve_range = fuel_range if ve_range is None else ve_range
    return [resource('fuel', fuel_range * fuel_use, 100, fuel_use, True, 5, 'L', pit_service_mode='TARGET_LEVEL'),
            resource('energy', ve_range * ve_use, 1, ve_use, True, 5, 'fraction', energy_kind='VIRTUAL_ENERGY')]


def exact(end):
    return dict(kind='exact', finish_lap=end, finish_lap_min=end)


def timed(completed, remaining, pace=100.0, phase=None):
    return finish_projection(completed, dict(end_et_seconds=4800, remaining_seconds=remaining), [pace] * 5, True, phase)


# ---------------------------------------------------------------- finish projection contract

def test_timed_finish_is_a_range_and_upper_bound_is_unchanged():
    f = timed(28, 1920, 101.0)       # 19.01 laps left
    assert (f['finish_lap_min'], f['finish_lap'], f['uncertain'], f['lap_phase_known']) == (48, 49, True, False)


def test_lap_phase_makes_the_crossing_count_exact_and_stable_inside_a_lap():
    # Same lap, different positions in it: the earliest finish must not change while the car drives one lap.
    seen = set()
    for step in range(0, 100, 5):
        elapsed = 29 * LAPPED_PACE + step * LAPPED_PACE / 100
        f = timed(29, CLOCK_END - elapsed, LAPPED_PACE, phase=step / 100)
        seen.add((f['finish_lap_min'], f['finish_lap']))
        assert f['lap_phase_known']
    assert seen == {(LAPPED_LAPS, LAPPED_LAPS + 1)}
    # Without it the pace-only lower bound drops inside the lap (the old wobble); it is never above the exact value.
    lows = {timed(29, CLOCK_END - (29 + s / 100) * LAPPED_PACE, LAPPED_PACE)['finish_lap_min'] for s in range(0, 100, 5)}
    assert lows == {LAPPED_LAPS, LAPPED_LAPS - 1}


def test_expired_clock_keeps_the_range_until_the_leader_is_known_to_have_finished():
    f = timed(40, 0, phase=.3)
    assert (f['finish_lap_min'], f['finish_lap'], f['uncertain']) == (41, 42, True)
    assert timed(40, 0)['finish_lap'] == 42


def test_expired_clock_does_not_hide_a_possible_extra_lap():
    # Review finding: lap 40, 90 % driven, clock expired, 0.5 lap of range. The next crossing needs 0.1 lap, but a
    # car that crosses before the leader needs 1.1 laps: that must stay visible, and must not become an instruction.
    f = timed(40, 0, phase=.9)
    p = plan_resources(res(.5), 40, f, phase=.9)
    assert p['status'] == 'finish_reachable_low_reserve' and p['finish_certain'] is False
    assert {r['resource_kind'] for r in p['possible_shortfall']} == {'fuel', 'energy'}
    assert p['planned_stop_lap'] is None and pit_settings(p) is None


def test_exact_lap_race_has_no_range():
    f = finish_projection(5, dict(configured_laps=30), [], True, .5)
    assert (f['finish_lap_min'], f['finish_lap'], f['uncertain']) == (30, 30, False)


@pytest.mark.parametrize('bad', [None, -.1, 1.0, 2, math.nan, math.inf, True, '0.5'])
def test_untrusted_phase_is_ignored(bad):
    f = timed(29, 1000, 100.0, phase=bad)
    assert not f['lap_phase_known'] and (f['finish_lap_min'], f['finish_lap']) == (39, 40)


def test_lap_fraction_only_from_trusted_track_data():
    assert lap_fraction(1500, 3000) == .5
    for args in [(None, 3000), (1500, None), (1500, 0), (-1, 3000), (3000, 3000), (math.nan, 3000), (True, 3000)]:
        assert lap_fraction(*args) is None


# ---------------------------------------------------------------- the reported Daytona case

def daytona(range_at_29, phase_known, step=5):
    """One lapped car, 41 laps, one stop on lap ~29: sample every 5 s until it finishes."""
    statuses, t = [], 29 * LAPPED_PACE
    while int(t // LAPPED_PACE) < LAPPED_LAPS:
        completed = int(t // LAPPED_PACE)
        phase = t / LAPPED_PACE - completed if phase_known else None
        left = range_at_29 - (t - 29 * LAPPED_PACE) / LAPPED_PACE
        finish = finish_projection(completed, dict(end_et_seconds=CLOCK_END, remaining_seconds=max(0, CLOCK_END - t)),
                                   [LAPPED_PACE, LAPPED_PACE + .3, LAPPED_PACE - .2, LAPPED_PACE, LAPPED_PACE + .1],
                                   True, phase)
        statuses.append(plan_resources(res(left), completed, finish, phase=phase)['status'])
        t += step
    return statuses


@pytest.mark.parametrize('phase_known', [True, False])
@pytest.mark.parametrize('range_at_29', [13.0, 13.1, 13.6, 14.2, 15.0])
def test_lapped_car_reaching_the_flag_with_about_a_lap_spare_is_never_told_to_stop(range_at_29, phase_known):
    statuses = daytona(range_at_29, phase_known)
    assert len(statuses) > 250 and not URGENT & set(statuses)


@pytest.mark.parametrize('range_at_29', [13.1, 14.2, 15.0])
def test_known_lap_phase_does_not_flip_the_status(range_at_29):
    statuses = daytona(range_at_29, True)
    assert sum(a != b for a, b in zip(statuses, statuses[1:])) <= 1


def test_the_same_car_one_lap_short_is_warned_clearly():
    statuses = daytona(11.8, True)           # the range ends at lap 40.8: it cannot reach the lap-41 finish
    assert {'stop_required', 'finish_shortfall'} <= set(statuses) and statuses[0] == 'stop_required'


# ---------------------------------------------------------------- reserve-only versus genuine shortage

def test_reserve_only_shortfall_is_advisory_and_gives_no_stop_or_pit_settings():
    for laps_range in (30.0, 30.5, 30.99):      # finish reachable (needs 30), reserve (1.0) not covered
        p = plan_resources(res(laps_range), 10, exact(40))
        assert p['status'] == 'finish_reachable_low_reserve' and p['finish_certain'] is True
        assert p['planned_stop_lap'] is None and not p['shortfall'] and pit_settings(p) is None
        assert {r['resource_kind'] for r in p['reserve_shortfall']} == {'fuel', 'energy'}
        assert p['possible_shortfall'] == []
    assert plan_resources(res(31.0), 10, exact(40))['status'] == 'no_stop_required'


def test_genuine_shortage_still_demands_a_stop_with_settings():
    p = plan_resources(res(29.0), 10, exact(40))
    assert p['status'] == 'stop_required' and p['planned_stop_lap'] is not None
    assert pit_settings(p) is not None and p['finish_certain'] is None


@pytest.mark.parametrize('short', ['fuel', 'energy'])
def test_fuel_and_ve_are_judged_independently(short):
    fuel, ve = (25.0, 40.0) if short == 'fuel' else (40.0, 25.0)
    p = plan_resources(res(fuel, ve), 10, exact(40))
    assert p['status'] == 'stop_required' and p['limiting_resource'] == short
    assert p['planned_stop_lap'] is not None and p['planned_stop_safe']
    ok = plan_resources(res(fuel + 15 if short == 'fuel' else 40, ve + 15 if short == 'energy' else 40), 10, exact(40))
    assert ok['status'] == 'no_stop_required'
    # The scarce resource alone also decides the advisory reserve list.
    low = plan_resources(res(30.5, 40.0), 10, exact(40))
    assert low['status'] == 'finish_reachable_low_reserve'
    assert [r['resource_kind'] for r in low['reserve_shortfall']] == ['fuel']


def test_uncertain_finish_is_reported_as_possible_shortfall_not_as_an_instruction():
    f = timed(29, 1150, 100.0, phase=0.0)    # lap 41 earliest, lap 42 conservative
    assert (f['finish_lap_min'], f['finish_lap']) == (41, 42)
    p = plan_resources(res(12.5), 29, f, phase=0.0)    # reaches 41 (12 laps) but not 42 (13 laps)
    assert p['status'] == 'finish_reachable_low_reserve' and p['finish_certain'] is False
    assert [r['resource_kind'] for r in p['possible_shortfall']] == ['fuel', 'energy']
    assert p['planned_stop_lap'] is None and pit_settings(p) is None
    cannot = plan_resources(res(11.5), 29, f, phase=0.0)    # cannot even reach 41
    assert cannot['status'] in ('stop_required', 'box_this_lap', 'finish_shortfall')


# ---------------------------------------------------------------- last lap and race end

def test_no_stop_is_prescribed_on_the_last_feasible_lap():
    p = plan_resources(res(.5), 40, exact(41))    # lap 41 is the last: a stop at its end would be after the flag
    assert p['status'] == 'finish_shortfall' and p['planned_stop_lap'] is None
    assert p['shortfall'][0]['includes_reserve'] is False and pit_settings(p) is None
    f = timed(40, 60, 100.0, phase=.2)             # timed: 60 s left, the next crossing may already be the flag
    assert f['finish_lap_min'] == 41
    p = plan_resources(res(.5), 40, f, phase=.2)
    assert p['status'] == 'finish_shortfall' and pit_settings(p) is None


def test_stop_before_the_earliest_finish_is_still_given():
    f = timed(38, 250, 100.0, phase=0.0)           # earliest lap 41, conservative 42
    p = plan_resources(res(1.5), 38, f, phase=0.0)
    assert p['status'] in ('stop_required', 'box_this_lap') and p['planned_stop_lap'] < 41


def test_nothing_is_planned_after_the_race_end():
    assert plan_resources(res(.5), 41, exact(41), active=False)['status'] == 'inactive'
    expired = timed(41, 0, phase=.4)
    p = plan_resources(res(.2), 41, expired, phase=.4)
    assert p['status'] != 'stop_required' and pit_settings(p) is None and p['planned_stop_lap'] is None


def test_manual_plans_and_invalid_plans_keep_their_contract():
    assert plan_resources(res(30.5), 10, exact(40), manual_stop=20)['plan_source'] == 'manual'
    assert plan_resources(res(30.5), 10, exact(40), manual_stop=40)['status'] == 'invalid_plan'
    assert plan_resources(res(30.5), 10, exact(40), manual_stop=20)['status'] == 'stop_required'


# ---------------------------------------------------------------- pre-race planning stays conservative

def test_prerace_keeps_its_extra_lap_and_reserve_for_the_start_load():
    plan = plan_prerace(dict(duration_minutes=80.0, lap_time_s=117.5, fuel_per_lap_l=2.6, tank_capacity_l=200.0,
                             ve_capable=False))
    assert plan['distance']['laps_min'] == 41 and plan['distance']['laps_planning'] == 43   # +1 flag lap, 2 % margin
    assert plan['fuel']['required_l'] == pytest.approx((43 + 1.0) * 2.6)                      # and the reserve lap


def test_lap_phase_applies_to_the_stop_calculation_too():
    # Review finding: 10 laps done, 80 % of lap 11 driven, 1.3 laps of range. A stop at the end of lap 11 is only
    # 0.2 laps away and keeps the 1-lap reserve: it is a normal stop, not an unsafe "box this lap".
    f = exact(40)
    p = plan_resources(res(1.3), 10, f, phase=.8)
    assert p['status'] == 'stop_required' and p['planned_stop_lap'] == 11 and p['planned_stop_safe'] is True
    assert p['latest_safe_stop_lap'] == 11
    arrival = {r['resource_kind']: r['amount'] for r in p['at_pit']}
    assert arrival['fuel'] == pytest.approx((1.3 - .2) * CONSUMPTION)
    # Without the phase the same numbers stay conservative: the whole running lap counts.
    q = plan_resources(res(1.3), 10, f)
    assert q['status'] == 'box_this_lap' and q['planned_stop_safe'] is False
    # A genuinely short range is still refused with the phase known.
    assert plan_resources(res(.9), 10, f, phase=.8)['status'] in ('stop_required', 'box_this_lap')
