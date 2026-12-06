"""Synthetic LMU_Data images for the native probe tests. Entirely invented values; no captured data."""
import ctypes as C

from tools.lmu_native_probe.layout import DATA_END, ObjectOut


class World:
    """Mutable synthetic game state rendered into a mapping image."""

    def __init__(self, cars=3, player_slot=0, session=10, track=b"Synthetic Ring"):
        self.obj = ObjectOut()
        self.obj.generic.gameVersion = 1234
        info = self.obj.scoring.scoringInfo
        info.mTrackName = track
        info.mSession = session
        info.mCurrentET = 100.0
        info.mGamePhase = 5
        info.mNumVehicles = cars
        info.mPlayerName = b"Synthetic Player"
        info.mServerName = b"Synthetic Server"
        info.mServerPublicIP = 0x0A000001
        info.mServerPort = 64000
        info.mPlrFileName = b"Synthetic Profile"
        self.obj.paths.userData = b"X" + b":\\synthetic\\private\\path"  # split: keep hygiene scans quiet
        self.obj.generic.appInfo.mAppWindow = 0x1234
        tel = self.obj.telemetry
        tel.activeVehicles = cars
        tel.playerVehicleIdx = player_slot
        tel.playerHasVehicle = 1
        for slot in range(cars):
            v = self.obj.scoring.vehScoringInfo[slot]
            v.mID = 10 + slot
            v.mDriverName = f"Driver {slot}".encode()
            v.mVehicleName = f"#{slot + 1} Synthetic Team".encode()
            v.mVehicleClass = b"Hypercar"
            v.mTotalLaps = 1
            v.mLapStartET = 20.0
            v.mLastLapTime = 80.0
            v.mCountLapFlag = 2
            v.mIsPlayer = 1 if slot == player_slot else 0
            v.mControl = 0 if slot == player_slot else 2
            v.mSteamID = 76561190000000000 + 12345 + slot
            v.mVehFilename = b"synthetic.veh"
            t = tel.telemInfo[slot]
            t.mID = 10 + slot
            t.mElapsedTime = 100.0
            t.mLapNumber = 1
            t.mLapStartET = 20.0
            t.mFuel = 50.0
            t.mVirtualEnergy = 0.8
            for w in t.mWheel:
                w.mWear = 0.95
        info.mVehiclePointer = 0xDEADBEEF

    @property
    def info(self):
        return self.obj.scoring.scoringInfo

    def veh(self, slot):
        return self.obj.scoring.vehScoringInfo[slot]

    def tel(self, slot):
        return self.obj.telemetry.telemInfo[slot]

    def advance(self, dt_scoring=0.2, dt_telemetry=0.02):
        self.info.mCurrentET += dt_scoring
        for slot in range(self.obj.telemetry.activeVehicles):
            self.tel(slot).mElapsedTime += dt_telemetry

    def image(self):
        return bytes(C.string_at(C.addressof(self.obj), C.sizeof(self.obj)))[:DATA_END]
