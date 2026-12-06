"""Read-only access to an *existing* named file mapping, plus the best-effort witness read.

Only ``OpenFileMappingW(FILE_MAP_READ)`` and ``MapViewOfFile(FILE_MAP_READ)`` are used. This module never creates a
mapping, never requests write access, never opens the vendor lock or gate events and never opens a process handle.
(Python's ``mmap.mmap(-1, size, tagname)`` would *create* a missing mapping and is therefore deliberately not used.)

The game writes the mapping without any lock we take part in, so a copy can be torn. ``read_snapshot`` brackets the
copy with two witness reads (scoring clock and vehicle count; telemetry player index/flags and the player's physics
clock) and retries a bounded number of times. This is best effort, not an atomic snapshot: fields that change without
touching a witness (for example another car's telemetry in the same physics step) can still be torn. Every snapshot
carries per-source consistency flags; inconsistent sources are never reported as valid.
"""
import ctypes as C
import sys
from dataclasses import dataclass

from .layout import (
    DATA_END,
    MAPPING_NAME,
    MAX_VEHICLES,
    OFF_ACTIVE_VEHICLES,
    OFF_NUM_VEHICLES,
    OFF_SCORING_ET,
    OFF_TELEM,
    OFF_TELEM_ELAPSED,
    SIZE_TELEM,
)

FILE_MAP_READ = 0x0004
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
MEM_COMMIT = 0x1000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
READABLE = 0x02 | 0x04 | 0x08 | 0x20 | 0x40 | 0x80  # readonly, readwrite, writecopy and their execute variants


class MappingUnavailable(Exception):
    """The mapping cannot be used right now; ``reason`` is a stable machine-readable status."""

    def __init__(self, reason, code=0):
        super().__init__(reason)
        self.reason = reason
        self.code = code


class _MemoryBasicInformation(C.Structure):
    _fields_ = [("BaseAddress", C.c_void_p), ("AllocationBase", C.c_void_p), ("AllocationProtect", C.c_uint32),
                ("PartitionId", C.c_uint16), ("RegionSize", C.c_size_t), ("State", C.c_uint32),
                ("Protect", C.c_uint32), ("Type", C.c_uint32)]


def _kernel32():
    if sys.platform != "win32":
        raise MappingUnavailable("unsupported_platform")
    k = C.WinDLL("kernel32", use_last_error=True)
    k.OpenFileMappingW.argtypes = [C.c_uint32, C.c_int, C.c_wchar_p]
    k.OpenFileMappingW.restype = C.c_void_p
    k.MapViewOfFile.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32, C.c_size_t]
    k.MapViewOfFile.restype = C.c_void_p
    k.UnmapViewOfFile.argtypes = [C.c_void_p]
    k.UnmapViewOfFile.restype = C.c_int
    k.CloseHandle.argtypes = [C.c_void_p]
    k.CloseHandle.restype = C.c_int
    k.VirtualQuery.argtypes = [C.c_void_p, C.POINTER(_MemoryBasicInformation), C.c_size_t]
    k.VirtualQuery.restype = C.c_size_t
    return k


class MappingReader:
    """Read-only view of a named mapping. ``close()`` releases view and handle so the game can drop the mapping."""

    def __init__(self, name=MAPPING_NAME, min_size=DATA_END, kernel32=None):
        if not name or len(name) > 255:
            raise ValueError("invalid mapping name")
        self.name = name
        self.min_size = min_size
        self._k = kernel32
        self._handle = None
        self._view = None
        self.region_size = 0

    @property
    def is_open(self):
        return self._view is not None

    def open(self):
        if self.is_open:
            return
        k = self._k or _kernel32()
        self._k = k
        handle = k.OpenFileMappingW(FILE_MAP_READ, 0, self.name)
        if not handle:
            code = C.get_last_error()
            reason = {ERROR_FILE_NOT_FOUND: "not_found", ERROR_ACCESS_DENIED: "access_denied"}.get(code, "open_failed")
            raise MappingUnavailable(reason, code)
        view = k.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
        if not view:
            code = C.get_last_error()
            k.CloseHandle(handle)
            raise MappingUnavailable("map_failed", code)
        info = _MemoryBasicInformation()
        if not k.VirtualQuery(view, C.byref(info), C.sizeof(info)):
            code = C.get_last_error()
            k.UnmapViewOfFile(view)
            k.CloseHandle(handle)
            raise MappingUnavailable("query_failed", code)
        if not (info.State == MEM_COMMIT and info.Protect & READABLE and not info.Protect & (PAGE_GUARD | PAGE_NOACCESS)):
            k.UnmapViewOfFile(view)  # reserved/uncommitted or guarded pages: reading them would fault
            k.CloseHandle(handle)
            raise MappingUnavailable("not_readable", int(info.Protect))
        if info.RegionSize < self.min_size:  # truncated or foreign mapping: never read past its end
            k.UnmapViewOfFile(view)
            k.CloseHandle(handle)
            raise MappingUnavailable("too_small", int(info.RegionSize))
        self._handle, self._view, self.region_size = handle, view, int(info.RegionSize)

    def close(self):
        """Release view and handle. Idempotent; returns True when both calls succeeded."""
        ok = True
        view, handle = self._view, self._handle
        self._view = self._handle = None
        self.region_size = 0
        if view:
            ok = bool(self._k.UnmapViewOfFile(view)) and ok
        if handle:
            ok = bool(self._k.CloseHandle(handle)) and ok
        return ok

    def read(self, offset, size):
        if not self.is_open:
            raise MappingUnavailable("closed")
        if offset < 0 or size < 0 or offset + size > self.min_size:
            raise ValueError("read outside the validated data range")
        return C.string_at(self._view + offset, size)

    def copy(self):
        return self.read(0, self.min_size)

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()


class BufferSource:
    """In-memory stand-in with the reader interface; ``provider()`` is called on every access (tests, replays)."""

    def __init__(self, provider, size=DATA_END):
        self._provider = provider
        self.min_size = size
        self.region_size = size
        self.is_open = True

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False
        return True

    def read(self, offset, size):
        if not self.is_open:
            raise MappingUnavailable("closed")
        if offset < 0 or size < 0 or offset + size > self.min_size:
            raise ValueError("read outside the validated data range")
        data = self._provider()
        if len(data) < offset + size:
            raise MappingUnavailable("too_small", len(data))
        return bytes(data[offset:offset + size])

    def copy(self):
        return self.read(0, self.min_size)


@dataclass(frozen=True, slots=True)
class Snapshot:
    data: bytes
    scoring_consistent: bool
    telemetry_consistent: bool
    attempts: int


def _witness(source):
    scoring = source.read(OFF_SCORING_ET, 8) + source.read(OFF_NUM_VEHICLES, 4)
    flags = source.read(OFF_ACTIVE_VEHICLES, 3)  # activeVehicles, playerVehicleIdx, playerHasVehicle
    idx = flags[1]
    elapsed = source.read(OFF_TELEM + idx * SIZE_TELEM + OFF_TELEM_ELAPSED, 8) if idx < MAX_VEHICLES else b""
    return scoring, flags + elapsed


def _embedded(data):
    scoring = data[OFF_SCORING_ET:OFF_SCORING_ET + 8] + data[OFF_NUM_VEHICLES:OFF_NUM_VEHICLES + 4]
    flags = data[OFF_ACTIVE_VEHICLES:OFF_ACTIVE_VEHICLES + 3]
    idx = flags[1]
    start = OFF_TELEM + idx * SIZE_TELEM + OFF_TELEM_ELAPSED
    elapsed = data[start:start + 8] if idx < MAX_VEHICLES else b""
    return scoring, flags + elapsed


def read_snapshot(source, retries=5):
    """Witness-bracketed copy, at most ``retries`` attempts. Consistency is reported per source, never assumed."""
    attempts = 0
    data, scoring_ok, telemetry_ok = b"", False, False
    while attempts < max(1, retries):
        attempts += 1
        before = _witness(source)
        data = source.copy()
        after = _witness(source)
        inside = _embedded(data)
        scoring_ok = before[0] == after[0] == inside[0]
        telemetry_ok = before[1] == after[1] == inside[1]
        if scoring_ok and telemetry_ok:
            break
    return Snapshot(data, scoring_ok, telemetry_ok, attempts)
