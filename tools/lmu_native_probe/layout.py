"""Explicit x64 (LLP64) layout of LMU's built-in ``LMU_Data`` shared memory.

Independent definitions written for Stintara from the published field semantics; no vendor header is copied or
redistributed (see docs/LMU_NATIVE_PROBE.md, licence notes). Windows x64 uses LLP64: ``long`` and ``unsigned long``
are 4 bytes, pointers, ``HWND`` and ``size_t`` 8 bytes. The record structures use 4-byte packing; the four container
sections that hold them use natural alignment, which places ``scoringStreamSize`` at offset 552 (4 padding bytes
after the 548-byte scoring info) and the vehicle array at 560.

Total size: the data ends at byte 324 820 (``DATA_END``). Natural alignment of the outermost object rounds its size up
to a multiple of 8, i.e. 324 824 (``OBJECT_SIZE``); the last 4 bytes are tail padding that is never read. Libraries that
declare the outermost object with 4-byte packing report 324 820. The reader therefore requires a mapping of at least
``DATA_END`` bytes and never touches anything beyond it.

Pointers stored inside the mapping (results stream, vehicle array) are addresses in the game process. They are
declared as opaque 8-byte integers here and are never dereferenced.
"""
import ctypes as C

PACK = 4
MAX_VEHICLES = 104
SCORING_STREAM_CAPACITY = 65536
MAPPING_NAME = "LMU_Data"


class Vec3(C.Structure):
    _pack_ = PACK
    _fields_ = [("x", C.c_double), ("y", C.c_double), ("z", C.c_double)]


class Wheel(C.Structure):
    _pack_ = PACK
    _fields_ = [
        ("mSuspensionDeflection", C.c_double), ("mRideHeight", C.c_double), ("mSuspForce", C.c_double),
        ("mBrakeTemp", C.c_double), ("mBrakePressure", C.c_double), ("mRotation", C.c_double),
        ("mLateralPatchVel", C.c_double), ("mLongitudinalPatchVel", C.c_double), ("mLateralGroundVel", C.c_double),
        ("mLongitudinalGroundVel", C.c_double), ("mCamber", C.c_double), ("mLateralForce", C.c_double),
        ("mLongitudinalForce", C.c_double), ("mTireLoad", C.c_double), ("mGripFract", C.c_double),
        ("mPressure", C.c_double), ("mTemperature", C.c_double * 3), ("mWear", C.c_double),
        ("mTerrainName", C.c_char * 16), ("mSurfaceType", C.c_ubyte), ("mFlat", C.c_ubyte), ("mDetached", C.c_ubyte),
        ("mStaticUndeflectedRadius", C.c_ubyte), ("mVerticalTireDeflection", C.c_double),
        ("mWheelYLocation", C.c_double), ("mToe", C.c_double), ("mTireCarcassTemperature", C.c_double),
        ("mTireInnerLayerTemperature", C.c_double * 3), ("mOptimalTemp", C.c_float), ("mCompoundIndex", C.c_ubyte),
        ("mCompoundType", C.c_ubyte), ("mExpansion", C.c_ubyte * 18),
    ]


class Telemetry(C.Structure):
    _pack_ = PACK
    _fields_ = [
        ("mID", C.c_int32), ("mDeltaTime", C.c_double), ("mElapsedTime", C.c_double), ("mLapNumber", C.c_int32),
        ("mLapStartET", C.c_double), ("mVehicleName", C.c_char * 64), ("mTrackName", C.c_char * 64),
        ("mPos", Vec3), ("mLocalVel", Vec3), ("mLocalAccel", Vec3), ("mOri", Vec3 * 3), ("mLocalRot", Vec3),
        ("mLocalRotAccel", Vec3), ("mGear", C.c_int32), ("mEngineRPM", C.c_double), ("mEngineWaterTemp", C.c_double),
        ("mEngineOilTemp", C.c_double), ("mClutchRPM", C.c_double),
        ("mUnfilteredThrottle", C.c_double), ("mUnfilteredBrake", C.c_double), ("mUnfilteredSteering", C.c_double),
        ("mUnfilteredClutch", C.c_double), ("mFilteredThrottle", C.c_double), ("mFilteredBrake", C.c_double),
        ("mFilteredSteering", C.c_double), ("mFilteredClutch", C.c_double), ("mSteeringShaftTorque", C.c_double),
        ("mFront3rdDeflection", C.c_double), ("mRear3rdDeflection", C.c_double), ("mFrontWingHeight", C.c_double),
        ("mFrontRideHeight", C.c_double), ("mRearRideHeight", C.c_double), ("mDrag", C.c_double),
        ("mFrontDownforce", C.c_double), ("mRearDownforce", C.c_double), ("mFuel", C.c_double),
        ("mEngineMaxRPM", C.c_double), ("mScheduledStops", C.c_ubyte), ("mOverheating", C.c_ubyte),
        ("mDetached", C.c_ubyte), ("mHeadlights", C.c_ubyte), ("mDentSeverity", C.c_ubyte * 8),
        ("mLastImpactET", C.c_double), ("mLastImpactMagnitude", C.c_double), ("mLastImpactPos", Vec3),
        ("mEngineTorque", C.c_double), ("mCurrentSector", C.c_int32), ("mSpeedLimiter", C.c_ubyte),
        ("mMaxGears", C.c_ubyte), ("mFrontTireCompoundIndex", C.c_ubyte), ("mRearTireCompoundIndex", C.c_ubyte),
        ("mFuelCapacity", C.c_double), ("mFrontFlapActivated", C.c_ubyte), ("mRearFlapActivated", C.c_ubyte),
        ("mRearFlapLegalStatus", C.c_ubyte), ("mIgnitionStarter", C.c_ubyte),
        ("mFrontTireCompoundName", C.c_char * 18), ("mRearTireCompoundName", C.c_char * 18),
        ("mSpeedLimiterAvailable", C.c_ubyte), ("mAntiStallActivated", C.c_ubyte), ("mUnused", C.c_ubyte * 2),
        ("mVisualSteeringWheelRange", C.c_float), ("mRearBrakeBias", C.c_double), ("mTurboBoostPressure", C.c_double),
        ("mPhysicsToGraphicsOffset", C.c_float * 3), ("mPhysicalSteeringWheelRange", C.c_float),
        ("mDeltaBest", C.c_double), ("mBatteryChargeFraction", C.c_double),
        ("mElectricBoostMotorTorque", C.c_double), ("mElectricBoostMotorRPM", C.c_double),
        ("mElectricBoostMotorTemperature", C.c_double), ("mElectricBoostWaterTemperature", C.c_double),
        ("mElectricBoostMotorState", C.c_ubyte), ("mLapInvalidated", C.c_ubyte), ("mABSActive", C.c_ubyte),
        ("mTCActive", C.c_ubyte), ("mSpeedLimiterActive", C.c_ubyte), ("mWiperState", C.c_ubyte),
        ("mTC", C.c_ubyte), ("mTCMax", C.c_ubyte), ("mTCSlip", C.c_ubyte), ("mTCSlipMax", C.c_ubyte),
        ("mTCCut", C.c_ubyte), ("mTCCutMax", C.c_ubyte), ("mABS", C.c_ubyte), ("mABSMax", C.c_ubyte),
        ("mMotorMap", C.c_ubyte), ("mMotorMapMax", C.c_ubyte), ("mMigration", C.c_ubyte), ("mMigrationMax", C.c_ubyte),
        ("mFrontAntiSway", C.c_ubyte), ("mFrontAntiSwayMax", C.c_ubyte), ("mRearAntiSway", C.c_ubyte),
        ("mRearAntiSwayMax", C.c_ubyte), ("mLiftAndCoastProgress", C.c_ubyte), ("mTrackLimitsSteps", C.c_ubyte),
        ("mRegen", C.c_float), ("mSoC", C.c_float), ("mVirtualEnergy", C.c_float), ("mTimeGapCarAhead", C.c_float),
        ("mTimeGapCarBehind", C.c_float), ("mTimeGapPlaceAhead", C.c_float), ("mTimeGapPlaceBehind", C.c_float),
        ("mVehicleModel", C.c_char * 30), ("mVehicleClass", C.c_ubyte), ("mVehicleChampionship", C.c_ubyte),
        ("mExpansion", C.c_ubyte * 20), ("mWheel", Wheel * 4),
    ]


class VehicleScoring(C.Structure):
    _pack_ = PACK
    _fields_ = [
        ("mID", C.c_int32), ("mDriverName", C.c_char * 32), ("mVehicleName", C.c_char * 64),
        ("mTotalLaps", C.c_int16), ("mSector", C.c_int8), ("mFinishStatus", C.c_int8), ("mLapDist", C.c_double),
        ("mPathLateral", C.c_double), ("mTrackEdge", C.c_double), ("mBestSector1", C.c_double),
        ("mBestSector2", C.c_double), ("mBestLapTime", C.c_double), ("mLastSector1", C.c_double),
        ("mLastSector2", C.c_double), ("mLastLapTime", C.c_double), ("mCurSector1", C.c_double),
        ("mCurSector2", C.c_double), ("mNumPitstops", C.c_int16), ("mNumPenalties", C.c_int16),
        ("mIsPlayer", C.c_ubyte), ("mControl", C.c_int8), ("mInPits", C.c_ubyte), ("mPlace", C.c_ubyte),
        ("mVehicleClass", C.c_char * 32), ("mTimeBehindNext", C.c_double), ("mLapsBehindNext", C.c_int32),
        ("mTimeBehindLeader", C.c_double), ("mLapsBehindLeader", C.c_int32), ("mLapStartET", C.c_double),
        ("mPos", Vec3), ("mLocalVel", Vec3), ("mLocalAccel", Vec3), ("mOri", Vec3 * 3), ("mLocalRot", Vec3),
        ("mLocalRotAccel", Vec3), ("mHeadlights", C.c_ubyte), ("mPitState", C.c_ubyte), ("mServerScored", C.c_ubyte),
        ("mIndividualPhase", C.c_ubyte), ("mQualification", C.c_int32), ("mTimeIntoLap", C.c_double),
        ("mEstimatedLapTime", C.c_double), ("mPitGroup", C.c_char * 24), ("mFlag", C.c_ubyte),
        ("mUnderYellow", C.c_ubyte), ("mCountLapFlag", C.c_ubyte), ("mInGarageStall", C.c_ubyte),
        ("mUpgradePack", C.c_ubyte * 16), ("mPitLapDist", C.c_float), ("mBestLapSector1", C.c_float),
        ("mBestLapSector2", C.c_float), ("mSteamID", C.c_uint64), ("mVehFilename", C.c_char * 32),
        ("mAttackMode", C.c_int16), ("mFuelFraction", C.c_ubyte), ("mDRSState", C.c_ubyte),
        ("mExpansion", C.c_ubyte * 4),
    ]


class ScoringInfo(C.Structure):
    _pack_ = PACK
    _fields_ = [
        ("mTrackName", C.c_char * 64), ("mSession", C.c_int32), ("mCurrentET", C.c_double), ("mEndET", C.c_double),
        ("mMaxLaps", C.c_int32), ("mLapDist", C.c_double), ("mResultsStreamPointer", C.c_uint64),
        ("mNumVehicles", C.c_int32), ("mGamePhase", C.c_ubyte), ("mYellowFlagState", C.c_int8),
        ("mSectorFlag", C.c_int8 * 3), ("mStartLight", C.c_ubyte), ("mNumRedLights", C.c_ubyte),
        ("mInRealtime", C.c_ubyte), ("mPlayerName", C.c_char * 32), ("mPlrFileName", C.c_char * 64),
        ("mDarkCloud", C.c_double), ("mRaining", C.c_double), ("mAmbientTemp", C.c_double), ("mTrackTemp", C.c_double),
        ("mWind", Vec3), ("mMinPathWetness", C.c_double), ("mMaxPathWetness", C.c_double),
        ("mGameMode", C.c_ubyte), ("mIsPasswordProtected", C.c_ubyte), ("mServerPort", C.c_uint16),
        ("mServerPublicIP", C.c_uint32), ("mMaxPlayers", C.c_int32), ("mServerName", C.c_char * 32),
        ("mStartET", C.c_float), ("mAvgPathWetness", C.c_double), ("mSessionTimeRemaining", C.c_float),
        ("mTimeOfDay", C.c_float), ("mIsFixedSetup", C.c_ubyte), ("mTrackGripLevel", C.c_ubyte),
        ("mCloudCoverage", C.c_ubyte), ("mTrackLimitsStepsPerPenalty", C.c_ubyte),
        ("mTrackLimitsStepsPerPoint", C.c_ubyte), ("mExpansion", C.c_ubyte * 187),
        ("mVehiclePointer", C.c_uint64),
    ]


class ApplicationState(C.Structure):
    _pack_ = PACK
    _fields_ = [("mAppWindow", C.c_uint64), ("mWidth", C.c_uint32), ("mHeight", C.c_uint32),
                ("mRefreshRate", C.c_uint32), ("mWindowed", C.c_uint32), ("mOptionsLocation", C.c_ubyte),
                ("mOptionsPage", C.c_char * 31), ("mExpansion", C.c_ubyte * 204)]


# Container sections: natural alignment (no _pack_).
EVENT_COUNT = 16


class Generic(C.Structure):
    _fields_ = [("events", C.c_uint32 * EVENT_COUNT), ("gameVersion", C.c_int32), ("FFBTorque", C.c_float),
                ("appInfo", ApplicationState)]


class Paths(C.Structure):
    _fields_ = [(name, C.c_char * 260) for name in
                ("userData", "customVariables", "stewardResults", "playerProfile", "pluginsFolder")]


class ScoringData(C.Structure):
    _fields_ = [("scoringInfo", ScoringInfo), ("scoringStreamSize", C.c_uint64),
                ("vehScoringInfo", VehicleScoring * MAX_VEHICLES), ("scoringStream", C.c_char * SCORING_STREAM_CAPACITY)]


class TelemetryData(C.Structure):
    _fields_ = [("activeVehicles", C.c_uint8), ("playerVehicleIdx", C.c_uint8), ("playerHasVehicle", C.c_uint8),
                ("telemInfo", Telemetry * MAX_VEHICLES)]


class ObjectOut(C.Structure):
    _fields_ = [("generic", Generic), ("paths", Paths), ("scoring", ScoringData), ("telemetry", TelemetryData)]


# Absolute offsets inside the mapping (derived, then pinned by verify_layout()).
OFF_GENERIC = ObjectOut.generic.offset
OFF_EVENTS = OFF_GENERIC + Generic.events.offset
OFF_GAME_VERSION = OFF_GENERIC + Generic.gameVersion.offset
OFF_SCORING = ObjectOut.scoring.offset
OFF_SCORING_INFO = OFF_SCORING + ScoringData.scoringInfo.offset
OFF_SCORING_ET = OFF_SCORING_INFO + ScoringInfo.mCurrentET.offset
OFF_NUM_VEHICLES = OFF_SCORING_INFO + ScoringInfo.mNumVehicles.offset
OFF_STREAM_SIZE = OFF_SCORING + ScoringData.scoringStreamSize.offset
OFF_VEH_SCORING = OFF_SCORING + ScoringData.vehScoringInfo.offset
OFF_TELEMETRY = ObjectOut.telemetry.offset
OFF_ACTIVE_VEHICLES = OFF_TELEMETRY + TelemetryData.activeVehicles.offset
OFF_PLAYER_IDX = OFF_TELEMETRY + TelemetryData.playerVehicleIdx.offset
OFF_PLAYER_HAS = OFF_TELEMETRY + TelemetryData.playerHasVehicle.offset
OFF_TELEM = OFF_TELEMETRY + TelemetryData.telemInfo.offset
OFF_TELEM_ELAPSED = Telemetry.mElapsedTime.offset
SIZE_SCORING_INFO = C.sizeof(ScoringInfo)
SIZE_VEH_SCORING = C.sizeof(VehicleScoring)
SIZE_TELEM = C.sizeof(Telemetry)
DATA_END = OFF_TELEM + MAX_VEHICLES * SIZE_TELEM
OBJECT_SIZE = C.sizeof(ObjectOut)

# Expected values. A mismatch means this build would misread the mapping: the probe refuses to start.
EXPECTED_SIZES = {
    "Vec3": 24, "Wheel": 260, "Telemetry": 1888, "VehicleScoring": 584, "ScoringInfo": 548,
    "ApplicationState": 260, "Generic": 332, "Paths": 1300, "ScoringData": 126832, "TelemetryData": 196356,
    "ObjectOut": 324824,
}
EXPECTED_OFFSETS = {
    "generic": 0, "paths": 332, "scoring": 1632, "telemetry": 128464, "scoring.scoringStreamSize": 552,
    "scoring.vehScoringInfo": 560, "scoring.scoringStream": 61296, "telemetry.telemInfo": 4, "data_end": 324820,
    "VehicleScoring.mTotalLaps": 100, "VehicleScoring.mLastLapTime": 168, "VehicleScoring.mLapStartET": 256,
    "VehicleScoring.mCountLapFlag": 506, "VehicleScoring.mSteamID": 536, "VehicleScoring.mFuelFraction": 578,
    "ScoringInfo.mCurrentET": 68, "ScoringInfo.mNumVehicles": 104, "ScoringInfo.mVehiclePointer": 540,
    "Telemetry.mElapsedTime": 12, "Telemetry.mLapNumber": 20, "Telemetry.mFuel": 524,
    "Telemetry.mLapInvalidated": 745, "Telemetry.mVirtualEnergy": 776, "Telemetry.mVehicleClass": 826,
    "Telemetry.mWheel": 848, "Wheel.mWear": 152,
}
STRUCTS = {cls.__name__: cls for cls in (Vec3, Wheel, Telemetry, VehicleScoring, ScoringInfo, ApplicationState,
                                         Generic, Paths, ScoringData, TelemetryData, ObjectOut)}


def actual_offsets():
    return {
        "generic": OFF_GENERIC, "paths": ObjectOut.paths.offset, "scoring": OFF_SCORING, "telemetry": OFF_TELEMETRY,
        "scoring.scoringStreamSize": ScoringData.scoringStreamSize.offset,
        "scoring.vehScoringInfo": ScoringData.vehScoringInfo.offset,
        "scoring.scoringStream": ScoringData.scoringStream.offset,
        "telemetry.telemInfo": TelemetryData.telemInfo.offset, "data_end": DATA_END,
        "VehicleScoring.mTotalLaps": VehicleScoring.mTotalLaps.offset,
        "VehicleScoring.mLastLapTime": VehicleScoring.mLastLapTime.offset,
        "VehicleScoring.mLapStartET": VehicleScoring.mLapStartET.offset,
        "VehicleScoring.mCountLapFlag": VehicleScoring.mCountLapFlag.offset,
        "VehicleScoring.mSteamID": VehicleScoring.mSteamID.offset,
        "VehicleScoring.mFuelFraction": VehicleScoring.mFuelFraction.offset,
        "ScoringInfo.mCurrentET": ScoringInfo.mCurrentET.offset,
        "ScoringInfo.mNumVehicles": ScoringInfo.mNumVehicles.offset,
        "ScoringInfo.mVehiclePointer": ScoringInfo.mVehiclePointer.offset,
        "Telemetry.mElapsedTime": Telemetry.mElapsedTime.offset, "Telemetry.mLapNumber": Telemetry.mLapNumber.offset,
        "Telemetry.mFuel": Telemetry.mFuel.offset, "Telemetry.mLapInvalidated": Telemetry.mLapInvalidated.offset,
        "Telemetry.mVirtualEnergy": Telemetry.mVirtualEnergy.offset,
        "Telemetry.mVehicleClass": Telemetry.mVehicleClass.offset, "Telemetry.mWheel": Telemetry.mWheel.offset,
        "Wheel.mWear": Wheel.mWear.offset,
    }


def verify_layout():
    """Static layout check of this build; returns a list of mismatch descriptions (empty = pass)."""
    errors = []
    if C.sizeof(C.c_void_p) != 8:
        errors.append("not a 64-bit interpreter")
    for name, expected in EXPECTED_SIZES.items():
        actual = C.sizeof(STRUCTS[name])
        if actual != expected:
            errors.append(f"sizeof({name}) = {actual}, expected {expected}")
    for name, value in actual_offsets().items():
        if value != EXPECTED_OFFSETS[name]:
            errors.append(f"offset {name} = {value}, expected {EXPECTED_OFFSETS[name]}")
    if OBJECT_SIZE - DATA_END not in (0, 4):
        errors.append("unexpected tail padding")
    return errors


def layout_fingerprint():
    """Stable short id of the compiled layout, stored in every capture header."""
    import hashlib
    import json
    text = json.dumps({"sizes": {k: C.sizeof(v) for k, v in STRUCTS.items()}, "offsets": actual_offsets()},
                      sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]
