"""Pure simulator-neutral next-stop resource math. Quantities retain resource units."""
import math
from enum import StrEnum
from statistics import median

from .fuel import finite_number, nonnegative


class PitServiceMode(StrEnum):
    TARGET_LEVEL = "TARGET_LEVEL"
    ADD_AMOUNT = "ADD_AMOUNT"
    FIXED = "FIXED"
    UNSUPPORTED = "UNSUPPORTED"


class EnergyKind(StrEnum):
    NONE = "NONE"
    VIRTUAL_ENERGY = "VIRTUAL_ENERGY"
    HYBRID = "HYBRID"
    ERS = "ERS"


def fraction(value):
    return value if finite_number(value) and 0 <= value <= 1 else None


def energy_estimate(history):
    # Provider-normalized completed checkpoint levels, oldest first. Do not
    # bridge malformed checkpoints or treat refills as negative consumption.
    samples = []
    for before, after in zip(history, history[1:]):
        a, b = fraction(before), fraction(after)
        if a is not None and b is not None and a > b:
            samples.append(a - b)
    window = samples[-5:]
    return dict(consumption_per_lap=median(window) if len(window) >= 3 else None,
                sample_count=len(window), minimum_samples=3, window_size=5)


def energy_checkpoint_estimate(checkpoints):
    """Consumption from persisted lap-checkpoint levels, using the same exclusions as fuel:
    consecutive laps, unchanged pit-stop count, no pit context, not after the finish and a strictly positive
    decrease."""
    ordered = sorted(checkpoints, key=lambda row: row["lap_number"])
    samples = []
    for before, after in zip(ordered, ordered[1:]):
        a, b = fraction(before.get("energy_remaining_fraction")), fraction(after.get("energy_remaining_fraction"))
        if (after["lap_number"] == before["lap_number"] + 1 and a is not None and b is not None and a > b
                and before.get("pitstops") == after.get("pitstops")
                and not before.get("in_pits") and not after.get("in_pits")
                and before.get("finish_status") in (None, 0)):
            samples.append(a - b)
    window = samples[-5:]
    return dict(consumption_per_lap=median(window) if len(window) >= 3 else None,
                sample_count=len(window), minimum_samples=3, window_size=5)


def resource_state(current, fresh, consumption):
    """Explicit data state so unknown, stale and still-collecting values are never conflated."""
    if current is None:
        return "no_current_value"
    if not fresh:
        return "stale"
    return "collecting" if not consumption else "ready"


def resource(kind, current, capacity, consumption, fresh, samples, units, **capabilities):
    current, capacity, consumption = map(nonnegative, (current, capacity, consumption))
    distance = current / consumption if fresh and current is not None and consumption else None
    distance = nonnegative(distance)
    return dict(resource_kind=kind, current=current, capacity=capacity, consumption_per_lap=consumption,
                range_laps=distance, fresh=fresh, sample_count=samples, units=units,
                available=distance is not None, state=resource_state(current, fresh, consumption), **capabilities)


def lap_fraction(lap_dist, track_length):
    """Share of the current lap already driven, or None when it cannot be trusted (unknown/odd track data)."""
    if not (finite_number(lap_dist) and finite_number(track_length) and track_length > 0):
        return None
    share = lap_dist / track_length
    return share if 0 <= share < 1 else None


def finish_projection(completed, timing, lap_times, race=True):
    """Finish lap of one car as a range (STR-001).

    A car finishes at its first line crossing after the *leader* took the flag, and the leader takes it at its first
    crossing after the clock expired. Neither the car's position in time within its lap nor the leader's flag time is
    observed, so for a timed race three laps are reported:

    * ``finish_lap_min``: ``completed + max(1, ceil(remaining / pace))``, the earliest possible finish. It is a true
      lower bound whatever the car's position in the lap, so a resource that cannot reach it is genuinely short.
    * ``finish_lap``: ``finish_lap_min + 1``, the established conservative planning bound (unchanged contract).
    * ``finish_lap_max``: the strict worst case, one more crossing when the car's position in the lap is also
      against it (``finish_lap_min + 2``; after the clock expired ``+ 1``). Only ``finish_certain`` relies on it.

    The share of the lap driven (distance) is deliberately not used here: distance is not elapsed time on a circuit
    with varying speed, and shifting the crossing count with it could move the earliest finish by a whole lap.
    A lap-limited race is exact."""
    result = dict(kind="unavailable", finish_lap=None, finish_lap_min=None, finish_lap_max=None, uncertain=False,
                  pace_seconds=None)
    if not race or type(completed) is not int or completed < 0:
        return result
    remaining_seconds = nonnegative(timing.get("remaining_seconds"))
    if timing.get("end_et_seconds"):
        pace = [v for v in lap_times if finite_number(v) and v > 0][-5:]
        if len(pace) < 3 or remaining_seconds is None or not math.isfinite(remaining_seconds):
            return result
        typical = median(pace)
        if not math.isfinite(typical):
            ordered = sorted(pace)
            low, high = ordered[len(ordered)//2-1:len(ordered)//2+1]
            typical = low + (high - low) / 2
        remaining = remaining_seconds / typical
        if not math.isfinite(remaining):
            return result
        lower = completed + max(1, math.ceil(remaining))
        # The flag may fall after a crossing of this car; clock expiry alone never proves the leader has finished.
        return dict(kind="timed_estimate", finish_lap=lower + 1, finish_lap_min=lower,
                    finish_lap_max=lower + (2 if remaining > 0 else 1), uncertain=True, pace_seconds=typical)
    laps = timing.get("configured_laps")
    if type(laps) is int and laps > 0:
        result.update(kind="exact", finish_lap=laps, finish_lap_min=laps, finish_lap_max=laps)
    return result


def plan_resources(resources, completed, finish, *, manual_stop=None, active=True, capability_known=True,
                   phase=None):
    """No provider names/settings participate in the core formulas."""
    result = dict(status="unavailable", completed_laps=completed, finish_projection=finish,
                  reserve_laps=1.0, resources=resources, limiting_resource=None, effective_range_laps=None,
                  latest_safe_stop_lap=None, planned_stop_lap=None, planned_stop_safe=None,
                  shortfall=[], reserve_shortfall=[], possible_shortfall=[], finish_certain=None, at_pit=[],
                  next_stint_requirements=[], additional_stop_required=False, lap_phase_known=False,
                  plan_source="manual" if manual_stop is not None else "auto")
    if not active:
        result["status"] = "inactive"
        return result
    if not capability_known:
        result["status"] = "capability_unknown"
        return result
    if not resources or any(not r["available"] for r in resources):
        result["status"] = "collecting_or_stale"
        return result
    if type(completed) is not int or completed < 0:
        return result
    ranges = [r["range_laps"] for r in resources]
    distance = min(ranges)
    result.update(effective_range_laps=distance,
                  limiting_resource=resources[ranges.index(distance)]["resource_kind"])
    # Balanced is a presentation hint only; never replaces the true minimum.
    result["balanced"] = len(ranges) > 1 and max(ranges) - min(ranges) <= .1
    end = finish["finish_lap"]
    if end is None:
        result["status"] = "finish_unknown"
        return result
    reserve = result["reserve_laps"]
    known = finite_number(phase) and 0 <= phase < 1
    result["lap_phase_known"] = bool(known)
    driven = phase if known else 0.0     # share of the current lap already behind the car (unknown: none, conservative)
    safe = completed + max(0, math.floor(distance - reserve + driven))
    result["latest_safe_stop_lap"] = min(end, safe)
    if manual_stop is not None and (type(manual_stop) is not int or not completed < manual_stop < end):
        result["status"] = "invalid_plan"
        return result
    # ``end`` is the conservative finish, ``earliest`` the best case (equal for a lap-limited race). Distances are
    # measured from the car's position: the share of the current lap already driven (``phase``) is not left to
    # drive. An unknown phase counts as 0 (the car just crossed the line): conservative, and within one lap of the
    # true distance. A known phase removes that error, so the verdict does not wobble from lap to lap.
    earliest = finish.get("finish_lap_min")
    earliest = end if type(earliest) is not int or earliest > end else earliest
    worst = finish.get("finish_lap_max")
    worst = end if type(worst) is not int or worst < end else worst
    needed = max(0.0, end - completed - driven)
    needed_worst = max(0.0, worst - completed - driven)
    needed_best = max(0.0, earliest - completed - driven)
    if manual_stop is None:
        # Only a resource that cannot reach even the earliest possible finish is a shortage that demands a stop.
        # Missing the safety reserve, or only the conservative finish bound, is reported without an instruction.
        if distance >= needed + reserve:
            result.update(status="no_stop_required", planned_stop_safe=True)
            return result
        if distance >= needed_best:
            result.update(
                status="finish_reachable_low_reserve", finish_certain=distance >= needed_worst,
                reserve_shortfall=[dict(resource_kind=r["resource_kind"], laps=needed + reserve - r["range_laps"])
                                   for r in resources if r["range_laps"] < needed + reserve],
                possible_shortfall=[dict(resource_kind=r["resource_kind"], laps=needed_worst - r["range_laps"])
                                    for r in resources if r["range_laps"] < needed_worst])
            return result
    # An immediate boundary means pit at the end of the current running lap.
    planned = manual_stop if manual_stop is not None else max(completed + 1, min(safe, end))
    if manual_stop is None and planned >= earliest:
        # The stop would fall on or after the last lap that can still be the final one: it cannot help.
        result["status"] = "finish_shortfall"
        result["shortfall"] = [dict(resource_kind=r["resource_kind"], laps=max(0, needed_best - r["range_laps"]),
                                    includes_reserve=False)
                               for r in resources if r["range_laps"] < needed_best]
        return result
    result["planned_stop_lap"] = planned
    for r in resources:
        until = planned - completed - driven     # laps still to drive until the end of the planned stop lap
        at_pit = r["current"] - until * r["consumption_per_lap"]
        required = (end - planned + 1) * r["consumption_per_lap"]
        if not math.isfinite(at_pit) or not math.isfinite(required):
            return {**result, "status": "unavailable", "at_pit": [], "next_stint_requirements": []}
        result["at_pit"].append(dict(resource_kind=r["resource_kind"], amount=at_pit))
        result["next_stint_requirements"].append(dict(resource_kind=r["resource_kind"], amount=required))
        short = until + 1 - r["range_laps"]
        if short > 0:
            result["shortfall"].append(dict(resource_kind=r["resource_kind"], laps=short, includes_reserve=True))
        if r["capacity"] is not None and required > r["capacity"]:
            result["additional_stop_required"] = True
    result["planned_stop_safe"] = not result["shortfall"]
    result["status"] = "unsafe_plan" if result["shortfall"] else "stop_required"
    if manual_stop is None and safe <= completed:
        result["status"] = "box_this_lap"
    return result
