"""Session/generation monitor, player resolution and lap-transition detection on raw signals.

Rules (NAR-002):
* Lap completion and lap-time validity are independent; a completed lap with an invalid or unknown time is kept.
* No lap is ever synthesised: counter jumps (> 1), decreases and changes across sample gaps are reported as events
  without lap records.
* Vehicles are tracked by ``mID`` plus vehicle name, never by array slot; slot reuse cannot leak lap state.
* The player is never guessed: anything other than exactly one consistent scoring/telemetry association fails closed.
* Session transitions (new generation) and continuity breaks (new segment) are separate events.
"""
import math

from .decode import COUNT_LAP, FINISH_STATUS, GAME_PHASES
from .layout import MAX_VEHICLES


def _valid_time(value):
    return value is not None and math.isfinite(value) and value > 0


def _finite_diff(a, b):
    if a is None or b is None:
        return None
    value = a - b
    return value if math.isfinite(value) else None


class SessionMonitor:
    """Assigns ``gen`` (session generation) and ``seg`` (continuity segment) to valid scoring frames."""

    def __init__(self, gap_s=2.0, restart_tolerance_s=1.0):
        self.gap_s = gap_s
        self.restart_tolerance_s = restart_tolerance_s
        self.gen = 0
        self.seg = 0
        self._last = None  # (session, track, et, phase)

    def update(self, info):
        """Return a list of event dicts; ``gen``/``seg`` are updated in place."""
        events = []
        key = (info["session"], info.get("track_key") or info["track"])
        et, phase = info["current_et"], info["game_phase"]
        if self._last is None:
            self.gen, self.seg = self.gen + 1, self.seg + 1
            events.append({"kind": "session_started", "session": info["session"], "track": info["track"],
                           "scoring_et": et})
        else:
            last_session, last_track, last_et, last_phase = self._last
            if key != (last_session, last_track):
                self.gen, self.seg = self.gen + 1, self.seg + 1
                events.append({"kind": "session_changed", "from_session": last_session, "to_session": info["session"],
                               "track_changed": key[1] != last_track, "from_et": last_et, "to_et": et})
            elif et < last_et - self.restart_tolerance_s:
                self.gen, self.seg = self.gen + 1, self.seg + 1
                events.append({"kind": "session_restarted", "session": info["session"], "from_et": last_et,
                               "to_et": et})
            elif et - last_et > self.gap_s:
                self.seg += 1
                events.append({"kind": "continuity_break", "reason": "scoring_sample_gap", "from_et": last_et,
                               "to_et": et, "gap_s": et - last_et})
            if phase != last_phase:
                events.append({"kind": "game_phase_changed", "from": last_phase, "to": phase,
                               "to_name": GAME_PHASES.get(phase), "scoring_et": et})
        self._last = (info["session"], key[1], et, phase)
        return events

    def break_continuity(self, reason):
        """External break (mapping reopened, rejected snapshots): next frame starts a new segment."""
        if self._last is not None:
            self.seg += 1
        return {"kind": "continuity_break", "reason": reason}


PLAYER_STATES = ("driving", "not_in_control", "no_vehicle", "no_player", "ambiguous", "telemetry_unavailable")


def resolve_player(header, telemetry_ids, vehicles):
    """Associate the local player's telemetry slot with exactly one scoring vehicle by ``mID``.

    Returns ``{"state", "vehicle_id", "slot", "telemetry_slot", "control", "reason"}``. Only ``driving`` means the
    local player actively controls an unambiguously identified car; every other state carries no player car.
    """
    result = {"state": "ambiguous", "vehicle_id": None, "slot": None, "telemetry_slot": None, "control": None,
              "reason": None}
    players = [v for v in vehicles if v["is_player"] == 1]
    if not header["player_has_vehicle"]:
        result.update(state="no_vehicle", reason="player_has_vehicle=0")
        return result
    if not players:
        result.update(state="no_player", reason="no_scoring_player")
        return result
    if len(players) > 1:
        result["reason"] = "multiple_scoring_players"
        return result
    idx = header["player_idx"]
    if idx >= MAX_VEHICLES or idx >= len(telemetry_ids):
        result["reason"] = "player_idx_out_of_range"
        return result
    if len(set(telemetry_ids)) != len(telemetry_ids):
        result["reason"] = "duplicate_telemetry_id"
        return result
    player = players[0]
    if telemetry_ids[idx] != player["id"]:
        result["reason"] = "telemetry_scoring_id_mismatch"
        return result
    state = "driving" if player["control"] == 0 else "not_in_control"
    result.update(state=state, vehicle_id=player["id"], slot=player["slot"], telemetry_slot=idx,
                  control=player["control"])
    return result


class LapTracker:
    """Detects lap-counter transitions per vehicle on consecutive valid scoring frames of one segment."""

    def __init__(self, settle_s=1.0, absence_s=2.0):
        self.settle_s = settle_s
        self.absence_s = absence_s
        self._state = {}
        self._pending = []
        self._finished = {}  # identity -> latched individual finish status; cleared only with a new generation

    def reset(self, reason):
        """Flush pending laps (marked unsettled) and drop all baselines, e.g. on a new segment or generation."""
        events = [self._finish(p, settled=False, flush_reason=reason) for p in self._pending]
        self._pending = []
        self._state = {}
        if reason == "generation":
            self._finished = {}
        return events

    @staticmethod
    def _identity(v):
        return v["id"], v.get("identity") or v["vehicle_name"]

    def _finish(self, pending, settled, flush_reason=None):
        event = pending["event"]
        latest = pending["latest"]
        event.update({
            "last_lap_time": latest["last_lap_time"], "last_sector1": latest["last_sector1"],
            "last_sector2": latest["last_sector2"], "count_lap_flag": latest["count_lap_flag"],
            "count_lap_meaning": COUNT_LAP.get(latest["count_lap_flag"]), "finish_status": latest["finish_status"],
            "finish_status_name": FINISH_STATUS.get(latest["finish_status"]),
            "time_valid": _valid_time(latest["last_lap_time"]), "settled": settled,
            "time_changed_after_transition": latest["last_lap_time"] != event["last_lap_time_at_transition"],
            "settle_end_et": pending["latest_et"],
        })
        previous = pending["previous_last_lap_time"]
        event["possibly_stale_time"] = (previous is not None and latest["last_lap_time"] == previous
                                        and _valid_time(previous))
        start_from, start_to = event["lap_start_et_from"], event["lap_start_et_to"]
        derived = {}
        if start_from is not None and start_to is not None and start_to > start_from >= 0:
            derived["lap_start_delta_s"] = start_to - start_from
            if event["time_valid"]:
                derived["lap_time_minus_start_delta_s"] = latest["last_lap_time"] - derived["lap_start_delta_s"]
        event["derived"] = derived
        if flush_reason:
            event["flush_reason"] = flush_reason
        return event

    def update(self, vehicles, et):
        events = []
        for v in vehicles:  # finish evidence counts even from a row whose lap counter is unusable
            if v["total_laps"] < 0 and v["finish_status"] != 0:
                self._finished[self._identity(v)] = v["finish_status"]
        vehicles = [v for v in vehicles if v["total_laps"] >= 0]  # a negative counter is not a lap state: no baseline
        current = {v["id"]: v for v in vehicles}
        still = []
        for pending in self._pending:
            v = current.get(pending["vehicle_id"])
            if v is not None and self._identity(v) == pending["identity"]                     and v["total_laps"] != pending["event"]["lap_to"]:
                events.append(self._finish(pending, settled=False, flush_reason="counter_changed"))
            elif v is not None and self._identity(v) == pending["identity"]:
                pending["latest"], pending["latest_et"] = v, et
                if et - pending["event"]["obs_scoring_et"] >= self.settle_s:
                    events.append(self._finish(pending, settled=True))
                    continue
                still.append(pending)
            else:
                events.append(self._finish(pending, settled=False, flush_reason="vehicle_left"))
        self._pending = still

        present = set(current)
        for key in [k for k in self._state if k not in present]:
            del self._state[key]  # absent now: a reappearing ID (possibly reused) starts from a fresh baseline
        for v in vehicles:
            key = v["id"]
            state = self._state.get(key)
            if state is not None and state["identity"] != self._identity(v):
                events.append({"kind": "vehicle_identity_changed", "vehicle_id": key, "slot": v["slot"],
                               "from_identity": state["identity"][1], "to_identity": v.get("identity") or v["vehicle_name"], "obs_scoring_et": et})
                state = None
            if state is not None and et - state["seen_et"] > self.absence_s:
                events.append({"kind": "lap_counter_gap", "vehicle_id": key, "slot": v["slot"],
                               "from": state["laps"], "to": v["total_laps"], "gap_s": et - state["seen_et"],
                               "obs_scoring_et": et})
                state = None  # sample gap inside one segment: no lap is inferred across it
            if state is not None:
                delta = v["total_laps"] - state["laps"]
                base = {"vehicle_id": key, "slot": v["slot"], "is_player": v["is_player"], "obs_scoring_et": et,
                        "lap_from": state["laps"], "lap_to": v["total_laps"]}
                latched = self._finished.get(self._identity(v), 0)
                if delta == 1 and latched != 0:
                    events.append({"kind": "post_finish_lap_counter", **base, "finish_status": latched})
                elif delta == 1:
                    event = {"kind": "lap_completed", **base, "vehicle_name": v["vehicle_name"],
                             "driver": v["driver"], "lap_start_et_from": state["lap_start_et"],
                             "lap_start_et_to": v["lap_start_et"], "previous_scoring_et": state["seen_et"],
                             "last_lap_time_at_transition": v["last_lap_time"],
                             "finishing_lap": v["finish_status"] != 0, "in_pits": v["in_pits"],
                             "place": v["place"]}
                    self._pending.append({"vehicle_id": key, "identity": self._identity(v), "event": event,
                                          "latest": v, "latest_et": et,
                                          "previous_last_lap_time": state["last_lap_time"]})
                elif delta > 1:
                    events.append({"kind": "lap_counter_jump", **base, "missing_laps": delta - 1})
                elif delta < 0:
                    events.append({"kind": "lap_counter_decrease", **base})
            if v["finish_status"] != 0:  # latched only after this frame was judged: the finishing lap still counts
                self._finished[self._identity(v)] = v["finish_status"]
            self._state[key] = {"identity": self._identity(v), "laps": v["total_laps"],
                                "lap_start_et": v["lap_start_et"],
                                # latched: a finish status that flickers back to 0 must not re-enable lap counting
                                "finish_status": v["finish_status"],
                                "last_lap_time": v["last_lap_time"], "seen_et": et}
        if self.settle_s <= 0:
            events.extend(self._finish(p, settled=True) for p in self._pending)
            self._pending = []
        return events


class PlayerCrossing:
    """Brackets the player's telemetry lap-number change with the last frame before and the first frame after.

    The first frame after a change is a sample taken *some time after* the line; its offset to the new lap start is
    reported as a derived value. Nothing is interpolated and no sample is labelled as measured at the line.
    """

    def __init__(self, max_bracket_s=0.5):
        self.max_bracket_s = max_bracket_s
        self._previous = None  # (vehicle_id, gen, seg, frame)

    def reset(self):
        self._previous = None

    @staticmethod
    def _summary(frame):
        keys = ("elapsed_time", "lap_number", "lap_start_et", "fuel_l", "virtual_energy", "lap_invalidated",
                "in_pit_lane", "speed_ms", "current_sector_raw")
        return {k: frame.get(k) for k in keys}

    def update(self, vehicle_id, gen, seg, frame, identity=None):
        event = None
        previous = self._previous
        key = (vehicle_id, identity)
        if previous is not None and previous[:3] == (key, gen, seg):
            before = previous[3]
            if frame["lap_number"] != before["lap_number"]:
                t0, t1, start = before["elapsed_time"], frame["elapsed_time"], frame["lap_start_et"]
                bracket = _finite_diff(t1, t0)
                event = {
                    "kind": "player_telemetry_lap_change", "vehicle_id": vehicle_id,
                    "lap_number_from": before["lap_number"], "lap_number_to": frame["lap_number"],
                    "before": self._summary(before), "after": self._summary(frame),
                    "bracket_s": bracket, "bracket_ok": bracket is not None and 0 < bracket <= self.max_bracket_s,
                    "lap_invalidated_last_sample": before["lap_invalidated"],
                    "derived": {
                        "after_minus_lap_start_s": _finite_diff(t1, start),
                        "before_minus_lap_start_s": _finite_diff(t0, start),
                    },
                }
        self._previous = (key, gen, seg, frame)
        return event
