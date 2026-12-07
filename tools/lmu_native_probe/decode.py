"""Bounded decoding and plausibility checks of one snapshot.

All reads go through ``from_buffer_copy`` at offsets that are bounded by ``layout`` constants and the 0..103 vehicle
index range, so a corrupted count can never cause an out-of-range read. Floats that are NaN/Inf become ``None`` and
are listed in ``issues``; unknown enum values are kept raw and flagged, never mapped to a guessed meaning. Foreign
pointers, file paths, window handles and the scoring stream content are never decoded.
"""
import math
import struct

from .layout import (
    DATA_END,
    EVENT_COUNT,
    MAX_VEHICLES,
    OFF_ACTIVE_VEHICLES,
    OFF_EVENTS,
    OFF_GAME_VERSION,
    OFF_SCORING,
    OFF_SCORING_INFO,
    OFF_STREAM_SIZE,
    OFF_TELEM,
    OFF_VEH_SCORING,
    SCORING_STREAM_CAPACITY,
    SIZE_TELEM,
    SIZE_VEH_SCORING,
    ScoringData,
    ScoringInfo,
    Telemetry,
    VehicleScoring,
)
from .privacy import looks_private

ET_LIMIT = 1e7  # seconds; anything beyond is not a session clock
SESSIONS = {0: "test_day", **{i: f"practice{i}" for i in range(1, 5)}, **{i: f"qualify{i - 4}" for i in range(5, 9)},
            9: "warmup", **{i: f"race{i - 9}" for i in range(10, 14)}}
GAME_PHASES = {0: "before_session", 1: "reconnaissance", 2: "grid_walk", 3: "formation", 4: "countdown",
               5: "green", 6: "full_course_yellow", 7: "stopped", 8: "session_over", 9: "paused"}
COUNT_LAP = {0: "do_not_count", 1: "count_lap_no_time", 2: "count_lap_and_time"}
FINISH_STATUS = {0: "none", 1: "finished", 2: "dnf", 3: "dq"}
CONTROL = {-1: "nobody", 0: "local_player", 1: "local_ai", 2: "remote", 3: "replay"}
SECTOR = {1: 1, 2: 2, 0: 3}  # vendor convention: 0 is sector 3


def num(value, issues=None, name=""):
    if isinstance(value, float) and not math.isfinite(value):
        if issues is not None:
            issues.append(f"non_finite:{name}")
        return None
    return value


def text(raw, limit=64, redact=True):
    """NUL-terminated, length-bounded, control characters removed; never raises."""
    raw = bytes(raw[:limit]).split(b"\0", 1)[0]
    decoded = raw.decode("utf-8", "replace")
    cleaned = "".join(ch for ch in decoded if ch.isprintable())
    spaced = "".join(ch if ch.isprintable() else " " for ch in decoded)  # discarded characters may have been separators
    # Free-form vendor text can be set by other players or mods: never persist a path or address-shaped string.
    private = redact and (looks_private(cleaned) or looks_private(spaced) or looks_private(decoded))
    return "[redacted]" if private else cleaned


def raw_key(pseudo, kind, raw, limit=64):
    """Keyed fingerprint of the bounded, NUL-terminated *raw* bytes: distinct byte strings never collide."""
    return pseudo(kind, bytes(raw[:limit]).split(b"\0", 1)[0].hex())


def enum(value, table, issues, name):
    if value not in table:
        issues.append(f"unknown_enum:{name}={value}")
        return None
    return table[value]


def game_version(data):
    return struct.unpack_from("<i", data, OFF_GAME_VERSION)[0]


def generic_events(data):
    return list(struct.unpack_from(f"<{EVENT_COUNT}I", data, OFF_EVENTS))


def telemetry_header(data):
    active, idx, has = data[OFF_ACTIVE_VEHICLES:OFF_ACTIVE_VEHICLES + 3]
    return {"active_vehicles": active, "player_idx": idx, "player_has_vehicle": has}


def _check_buffer(data):
    if len(data) < DATA_END:
        raise ValueError("snapshot shorter than the validated layout")


def scoring_info(data, pseudo, issues):
    _check_buffer(data)
    s = ScoringInfo.from_buffer_copy(data, OFF_SCORING_INFO)
    stream_size = struct.unpack_from("<Q", data, OFF_STREAM_SIZE)[0]
    info = {
        "track": text(s.mTrackName), "track_key": raw_key(pseudo, "track", s.mTrackName),
        "session": s.mSession, "session_name": enum(s.mSession, SESSIONS, issues,
                                                                                "session"),
        "current_et": num(s.mCurrentET, issues, "current_et"), "end_et": num(s.mEndET, issues, "end_et"),
        "max_laps": s.mMaxLaps, "lap_dist": num(s.mLapDist, issues, "lap_dist"), "num_vehicles": s.mNumVehicles,
        "game_phase": s.mGamePhase, "game_phase_name": enum(s.mGamePhase, GAME_PHASES, issues, "game_phase"),
        "yellow_flag_state": s.mYellowFlagState, "sector_flags": list(s.mSectorFlag), "start_light": s.mStartLight,
        "num_red_lights": s.mNumRedLights, "in_realtime": s.mInRealtime, "game_mode": s.mGameMode,
        "player_name": pseudo("player", text(s.mPlayerName, 32)),
        "server_name": pseudo("server_name", text(s.mServerName, 32)),
        "server_ip_pseudonym": pseudo("server_ip", s.mServerPublicIP), "server_port": pseudo("server_port", s.mServerPort),
        "is_password_protected": s.mIsPasswordProtected, "max_players": s.mMaxPlayers,
        "start_et": num(s.mStartET, issues, "start_et"),
        "session_time_remaining": num(s.mSessionTimeRemaining, issues, "session_time_remaining"),
        "raining": num(s.mRaining, issues, "raining"), "ambient_temp_c": num(s.mAmbientTemp, issues, "ambient"),
        "track_temp_c": num(s.mTrackTemp, issues, "track_temp"),
        "avg_path_wetness": num(s.mAvgPathWetness, issues, "wetness"),
        "scoring_stream_size": stream_size,
    }
    # Fail closed on structural implausibility; these decide whether the scoring source is usable at all.
    structural = []
    if not 0 <= s.mNumVehicles <= MAX_VEHICLES:
        structural.append("num_vehicles_out_of_range")
    if info["current_et"] is None or not -1.0 <= info["current_et"] <= ET_LIMIT:
        structural.append("current_et_implausible")
    if stream_size > SCORING_STREAM_CAPACITY:
        structural.append("scoring_stream_size_out_of_range")
    else:
        start = OFF_SCORING + ScoringData.scoringStream.offset
        info["scoring_stream_lines"] = data[start:start + stream_size].count(b"\n")
    return info, structural


def scoring_vehicle(data, slot, pseudo, issues):
    v = VehicleScoring.from_buffer_copy(data, OFF_VEH_SCORING + slot * SIZE_VEH_SCORING)
    p = f"veh[{slot}]."
    return {
        "slot": slot, "id": v.mID, "driver": pseudo("driver", text(v.mDriverName, 32)),
        "steam": pseudo("steam", v.mSteamID), "vehicle_name": text(v.mVehicleName),
        "identity": raw_key(pseudo, "vehicle", v.mVehicleName), "vehicle_class": text(v.mVehicleClass, 32),
        "total_laps": v.mTotalLaps, "sector_raw": v.mSector, "finish_status": v.mFinishStatus,
        "lap_dist": num(v.mLapDist, issues, p + "lap_dist"), "best_lap_time": num(v.mBestLapTime, issues, p + "best"),
        "last_sector1": num(v.mLastSector1, issues, p + "ls1"), "last_sector2": num(v.mLastSector2, issues, p + "ls2"),
        "last_lap_time": num(v.mLastLapTime, issues, p + "last_lap_time"),
        "cur_sector1": num(v.mCurSector1, issues, p + "cs1"), "cur_sector2": num(v.mCurSector2, issues, p + "cs2"),
        "lap_start_et": num(v.mLapStartET, issues, p + "lap_start_et"), "num_pitstops": v.mNumPitstops,
        "num_penalties": v.mNumPenalties, "is_player": v.mIsPlayer, "control": v.mControl, "in_pits": v.mInPits,
        "place": v.mPlace, "pit_state": v.mPitState, "server_scored": v.mServerScored, "flag": v.mFlag,
        "under_yellow": v.mUnderYellow, "count_lap_flag": v.mCountLapFlag, "in_garage_stall": v.mInGarageStall,
        "time_into_lap": num(v.mTimeIntoLap, issues, p + "time_into_lap"),
        "estimated_lap_time": num(v.mEstimatedLapTime, issues, p + "est"),
        "time_behind_leader": num(v.mTimeBehindLeader, issues, p + "behind_leader"),
        "laps_behind_leader": v.mLapsBehindLeader, "fuel_fraction": v.mFuelFraction,
    }


def scoring(data, pseudo):
    """Decode scoring info and vehicles. Returns ``(info, vehicles, structural_issues, field_issues)``."""
    issues = []
    info, structural = scoring_info(data, pseudo, issues)
    vehicles = []
    if not structural:
        for slot in range(info["num_vehicles"]):
            vehicles.append(scoring_vehicle(data, slot, pseudo, issues))
        ids = [v["id"] for v in vehicles]
        if any(i < 0 for i in ids):
            structural.append("negative_vehicle_id")
        if len(set(ids)) != len(ids):
            structural.append("duplicate_vehicle_id")  # ambiguous association: fail closed
        for v in vehicles:
            if v["count_lap_flag"] not in COUNT_LAP:
                issues.append(f"unknown_enum:veh[{v['slot']}].count_lap_flag={v['count_lap_flag']}")
            if v["finish_status"] not in FINISH_STATUS:
                issues.append(f"unknown_enum:veh[{v['slot']}].finish_status={v['finish_status']}")
            if v["is_player"] not in (0, 1):
                issues.append(f"unexpected:veh[{v['slot']}].is_player={v['is_player']}")
    return info, vehicles, structural, issues


def _vec_len(v):
    total = v.x * v.x + v.y * v.y + v.z * v.z
    return math.sqrt(total) if math.isfinite(total) else None


def telemetry_vehicle(data, index, issues, full=True):
    """Decode one telemetry slot. ``index`` must be 0..103 (bounded independently of activeVehicles)."""
    if not 0 <= index < MAX_VEHICLES:
        raise ValueError("telemetry index out of range")
    _check_buffer(data)
    t = Telemetry.from_buffer_copy(data, OFF_TELEM + index * SIZE_TELEM)
    p = f"tel[{index}]."
    row = {
        "slot": index, "id": t.mID, "elapsed_time": num(t.mElapsedTime, issues, p + "elapsed"),
        "delta_time": num(t.mDeltaTime, issues, p + "delta"), "lap_number": t.mLapNumber,
        "lap_start_et": num(t.mLapStartET, issues, p + "lap_start_et"),
        "fuel_l": num(t.mFuel, issues, p + "fuel"), "virtual_energy": num(t.mVirtualEnergy, issues, p + "ve"),
        "lap_invalidated": t.mLapInvalidated, "current_sector_raw": t.mCurrentSector,
        "in_pit_lane": bool(t.mCurrentSector & 0x80000000), "pos": [num(t.mPos.x), num(t.mPos.y), num(t.mPos.z)],
        "speed_ms": _vec_len(t.mLocalVel),
    }
    if full:
        wheels = []
        for w in t.mWheel:
            wheels.append({
                "tyre_remaining": num(w.mWear, issues, p + "wear"),  # LMU mWear: 1.0 = new, 0.0 = destroyed
                "pressure_kpa": num(w.mPressure, issues, p + "pressure"),
                "temp_k": [num(x, issues, p + "tyre_temp") for x in w.mTemperature],
                "carcass_temp_k": num(w.mTireCarcassTemperature, issues, p + "carcass"),
                "brake_temp_c": num(w.mBrakeTemp, issues, p + "brake_temp"), "flat": w.mFlat,
                "detached": w.mDetached, "compound_index": w.mCompoundIndex,
            })
        row.update({
            "vehicle_name": text(t.mVehicleName), "track": text(t.mTrackName), "gear": t.mGear,
            "engine_rpm": num(t.mEngineRPM, issues, p + "rpm"), "throttle": num(t.mUnfilteredThrottle),
            "brake": num(t.mUnfilteredBrake), "fuel_capacity_l": num(t.mFuelCapacity, issues, p + "fuel_cap"),
            "battery_charge_fraction": num(t.mBatteryChargeFraction, issues, p + "battery"),
            "soc": num(t.mSoC, issues, p + "soc"), "speed_limiter_active": t.mSpeedLimiterActive,
            "track_limits_steps": t.mTrackLimitsSteps, "vehicle_class_raw": t.mVehicleClass, "wheels": wheels,
        })
    return row


def telemetry_ids(data, active):
    """mIDs of the first ``active`` slots (bounded to 0..104)."""
    count = max(0, min(active, MAX_VEHICLES))
    return [struct.unpack_from("<i", data, OFF_TELEM + i * SIZE_TELEM)[0] for i in range(count)]
