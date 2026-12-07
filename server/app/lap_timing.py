"""Timing group of a lap checkpoint: validity, provenance and upgrade rules of the writer (#101, PR B).

Every completed lap gets a row, with or without a valid time. The timing group of a row
(`lap_time`, `lap_time_status`, `sector1..3`, `lap_completed_et`) always comes from exactly one snapshot.

`lap_completed_et` is the provider's `lap_start_et` of the snapshot with `total_laps = N`, i.e. the session clock at
which lap N was completed. It is only used as consistency evidence: if the agent saw lap N-1 and lap N of one car on
one provider connection, the clock difference must match the reported time (`proven`). It is never turned into,
stored as or shown as a lap time. `proven` is consistency evidence with a small false-accept window (a repeated
previous time that happens to match the real duration within the tolerance), not proof.

Without such evidence a new row keeps the reported time, except when it equals the stored valid time of the previous
lap (stale suspicion: stored as `unknown`). An existing row is only ever upgraded to `valid`, and only by a proven
snapshot with the same stop counter. The state `invalid` needs an adapter field that does not exist yet.
"""
from .lap_sensors import CROSSING_MAX_GAP_S, TIME_TOLERANCE_S, checkpoint_compatible, completion_updates
from .lap_times import UNKNOWN, VALID, effective_status, scoring_time
from .timing import finite_number

ET_TOLERANCE_S = 0.025          # observed |time - clock difference| in captures: at most 0.019 s
ET_REPEAT_TOLERANCE_S = 0.010   # stricter when the time repeats the previous lap's (possible stale repeat)
SECTORS = ("sector1", "sector2", "sector3")


def completed_et(snapshot):
    return scoring_time(snapshot.get("lap_start_et"))


def observe_lap(memory, local_id, snapshot, stored_previous=None):
    """Remember this snapshot of one car and return whether its lap time is consistent with the completion clocks.

    `memory` maps local vehicle id -> {lap number: (completion clock, reported time)} of the last two laps of one
    agent runtime. A lap number that does not continue the known ones, or a changed clock under the same number,
    forgets the car. `stored_previous` is the stored row of lap N-1: its time (possibly another agent's) can only
    tighten the tolerance, the clocks stay this agent's own.
    """
    lap_no = int(snapshot.get("total_laps") or 0)
    if lap_no <= 0:
        memory.pop(local_id, None)
        return False
    et, time_value = completed_et(snapshot), scoring_time(snapshot.get("last_lap_time"))
    laps = memory.get(local_id, {})
    if lap_no in laps and laps[lap_no][0] != et:
        laps = {}
    laps = {n: v for n, v in laps.items() if n == lap_no - 1}
    laps[lap_no] = (et, time_value)
    memory[local_id] = laps
    previous = laps.get(lap_no - 1)
    if previous is None or et is None or previous[0] is None or time_value is None:
        return False
    duration = et - previous[0]
    earlier = [previous[1]]
    if stored_previous is not None and effective_status(stored_previous) == VALID:
        earlier.append(stored_previous["lap_time"])
    repeated = any(t is not None and abs(time_value - t) <= TIME_TOLERANCE_S for t in earlier)
    return duration > 0 and abs(time_value - duration) <= (ET_REPEAT_TOLERANCE_S if repeated else ET_TOLERANCE_S)


def forget_discontinuities(memory, previous, previous_at, scoring, now):
    """Drop completion clocks that a new scoring frame no longer continues (same breaks as lap crossings, #59)."""
    if (previous_at is None or now - previous_at > CROSSING_MAX_GAP_S or not previous
            or previous.get("session_type") != scoring.get("session_type")
            or (finite_number(previous.get("session_time")) and finite_number(scoring.get("session_time"))
                and scoring["session_time"] < previous["session_time"])):
        memory.clear()
        return

    def counts(frame):
        return {v.get("id"): v.get("total_laps") for v in frame.get("vehicles", [])}
    before, after = counts(previous), counts(scoring)
    for local_id in list(memory):
        a, b = before.get(local_id), after.get(local_id)
        if type(a) is not int or type(b) is not int or b not in (a, a + 1):
            del memory[local_id]


def timing_group(snapshot, status):
    """The timing columns of one snapshot. A time is only part of a `valid` group."""
    group = {"lap_time": scoring_time(snapshot.get("last_lap_time")) if status == VALID else None,
             "lap_time_status": status, "lap_completed_et": completed_et(snapshot)}
    for key in SECTORS:
        group[key] = scoring_time(snapshot.get("last_" + key))
    return group


def initial_group(snapshot, proven, previous_row):
    """Timing group of a new row. `previous_row` is the stored row of lap N-1 of this participant, or None."""
    time_value = scoring_time(snapshot.get("last_lap_time"))
    if time_value is None:
        return timing_group(snapshot, UNKNOWN)
    stale = (not proven and previous_row is not None and effective_status(previous_row) == VALID
             and abs(time_value - previous_row["lap_time"]) <= TIME_TOLERANCE_S)
    return timing_group(snapshot, UNKNOWN if stale else VALID)


def plan_amendment(row, snapshot, proven, accepted):
    """What a further snapshot may change on a stored row: (column updates, sensors compatible, conflict or None).

    Timing: only `unknown`/`invalid` -> `valid`, only proven, same stop counter; a row that already holds sensor
    values additionally needs agreeing sectors (they identify the lap the sensors belong to). Sensors: unchanged #59
    rules, against the timing group the row ends up with, and only for a row with a valid time.
    """
    updates, conflict = {}, None
    time_value = scoring_time(snapshot.get("last_lap_time"))
    if row["lap_time_status"] != VALID and proven and time_value is not None:
        group = timing_group(snapshot, VALID)
        sectors_agree = all(row[k] is None or group[k] is None or abs(row[k] - group[k]) <= TIME_TOLERANCE_S
                            for k in SECTORS)
        if row["pitstops"] != snapshot.get("num_pitstops", 0) or (row["has_telemetry"] and not sectors_agree):
            conflict = "upgrade_blocked"
        else:
            updates = group
            if not sectors_agree:
                conflict = "different_sectors"      # the proven group replaces them (no sensors depend on them)
    elif (effective_status(row) == VALID and time_value is not None
          and abs(row["lap_time"] - time_value) > TIME_TOLERANCE_S):
        conflict = "different_valid_time"
    result = {**row, **updates}
    compatible = False
    # checkpoint_compatible needs a finite positive stored time that the snapshot repeats: only a valid row.
    if (accepted["wheels"] is not None or accepted["fuel"] is not None) and checkpoint_compatible(result, snapshot):
        compatible = True
        updates = {**updates, **completion_updates(result, accepted)}
    return updates, compatible, conflict
