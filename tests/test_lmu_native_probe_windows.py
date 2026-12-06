"""Windows handle lifecycle of the read-only mapping reader, against an isolated synthetic test mapping.

The *test* creates a uniquely named mapping (never ``LMU_Data``); the probe code only ever opens existing mappings.
"""
import ctypes as C
import sys
import uuid

import pytest

from tests.native_probe_synthetic import World
from tools.lmu_native_probe.layout import DATA_END, MAPPING_NAME
from tools.lmu_native_probe.shm import MappingReader, MappingUnavailable, _MemoryBasicInformation, read_snapshot

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows file-mapping API")

PAGE_READWRITE = 0x04
PAGE_READONLY = 0x02
FILE_MAP_WRITE = 0x0002
INVALID_HANDLE_VALUE = C.c_void_p(-1)


def _k32():
    k = C.WinDLL("kernel32", use_last_error=True)
    k.CreateFileMappingW.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32, C.c_wchar_p]
    k.CreateFileMappingW.restype = C.c_void_p
    k.MapViewOfFile.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32, C.c_size_t]
    k.MapViewOfFile.restype = C.c_void_p
    k.UnmapViewOfFile.argtypes = [C.c_void_p]
    k.CloseHandle.argtypes = [C.c_void_p]
    k.GetCurrentProcess.restype = C.c_void_p
    k.GetProcessHandleCount.argtypes = [C.c_void_p, C.POINTER(C.c_uint32)]
    k.VirtualQuery.argtypes = [C.c_void_p, C.POINTER(_MemoryBasicInformation), C.c_size_t]
    k.VirtualQuery.restype = C.c_size_t
    return k


class SyntheticMapping:
    """Owner side of a synthetic mapping (what the game would do); used only by tests."""

    def __init__(self, size=DATA_END, payload=b"", flags=0):
        self.name = f"Local\\StintaraProbeTest-{uuid.uuid4().hex}"
        assert MAPPING_NAME not in self.name
        self.k = _k32()
        self.handle = self.k.CreateFileMappingW(INVALID_HANDLE_VALUE, None, PAGE_READWRITE | flags, 0, size, self.name)
        assert self.handle, C.get_last_error()
        self.view = self.k.MapViewOfFile(self.handle, FILE_MAP_WRITE, 0, 0, 0)
        assert self.view
        if payload and not flags:
            C.memmove(self.view, payload, min(len(payload), size))

    def write(self, payload):
        C.memmove(self.view, payload, len(payload))

    def close(self):
        self.k.UnmapViewOfFile(self.view)
        self.k.CloseHandle(self.handle)


def handle_count():
    k = _k32()
    count = C.c_uint32()
    assert k.GetProcessHandleCount(k.GetCurrentProcess(), C.byref(count))
    return count.value


def exists(name):
    probe = MappingReader(name)
    try:
        probe.open()
    except MappingUnavailable as exc:
        assert exc.reason == "not_found"
        return False
    probe.close()
    return True


def test_missing_mapping_is_reported_not_created():
    name = f"Local\\StintaraProbeTest-{uuid.uuid4().hex}"
    reader = MappingReader(name)
    with pytest.raises(MappingUnavailable) as exc:
        reader.open()
    assert exc.value.reason == "not_found" and not reader.is_open
    assert not exists(name)  # opening attempts did not create it


def test_reads_existing_mapping_read_only():
    world = World()
    owner = SyntheticMapping(payload=world.image())
    try:
        with MappingReader(owner.name) as reader:
            assert reader.region_size >= DATA_END
            assert reader.copy() == world.image()
            snap = read_snapshot(reader)
            assert snap.scoring_consistent and snap.telemetry_consistent
            with pytest.raises(ValueError):
                reader.read(DATA_END - 4, 8)  # never beyond the validated range
            # Page protection instead of a deliberate write: an access violation would be reported by pytest's
            # faulthandler and break runner exit codes even though ctypes catches it.
            info = _MemoryBasicInformation()
            assert _k32().VirtualQuery(reader._view, C.byref(info), C.sizeof(info))
            assert info.Protect == PAGE_READONLY
    finally:
        owner.close()


def test_release_lets_the_mapping_disappear_and_reopen_works():
    owner = SyntheticMapping(payload=World().image())
    reader = MappingReader(owner.name)
    reader.open()
    owner.close()  # game exits; our handle still keeps the mapping alive
    assert exists(owner.name)
    assert reader.close() is True
    assert reader.close() is True  # idempotent
    assert not exists(owner.name)  # released: the mapping is gone

    owner2 = SyntheticMapping(payload=World().image())  # game restarts under the same name pattern
    try:
        reader2 = MappingReader(owner2.name)
        for _ in range(3):  # controlled reconnect cycles
            reader2.open()
            assert reader2.is_open
            reader2.close()
    finally:
        owner2.close()


def test_too_small_mapping_is_refused_and_released():
    owner = SyntheticMapping(size=200_000)
    reader = MappingReader(owner.name)
    with pytest.raises(MappingUnavailable) as exc:
        reader.open()
    assert exc.value.reason == "too_small" and not reader.is_open
    owner.close()
    assert not exists(owner.name)  # the failed open did not leak a handle that keeps it alive


def test_open_close_cycles_do_not_leak_handles():
    owner = SyntheticMapping(payload=World().image())
    try:
        reader = MappingReader(owner.name)
        reader.open()
        reader.close()
        before = handle_count()
        for _ in range(200):
            reader.open()
            reader.copy()
            reader.close()
        assert handle_count() <= before
    finally:
        owner.close()


def test_closed_reader_refuses_reads():
    owner = SyntheticMapping(payload=World().image())
    try:
        reader = MappingReader(owner.name)
        reader.open()
        reader.close()
        with pytest.raises(MappingUnavailable):
            reader.copy()
    finally:
        owner.close()


def test_cli_run_end_to_end_against_synthetic_mapping(tmp_path, monkeypatch):
    import threading
    import time

    from tools.lmu_native_probe import cli
    from tools.lmu_native_probe.verify import verify_directory

    monkeypatch.setattr(cli, "private_root", lambda: tmp_path)
    world = World()
    owner = SyntheticMapping(payload=world.image())
    stop = threading.Event()

    def game():
        while not stop.is_set():
            world.advance(dt_scoring=0.02, dt_telemetry=0.01)
            owner.write(world.image())
            time.sleep(0.01)

    thread = threading.Thread(target=game, daemon=True)
    thread.start()
    lines = []
    try:
        code = cli.main(["run", "--mapping-name", owner.name, "--max-minutes", "0.04", "--status-seconds", "0.5",
                         "--min-free-mb", "0"], out=lines.append)
    finally:
        stop.set()
        thread.join()
        owner.close()
    assert code == 0, lines
    directory = tmp_path / "native-probe" / "captures"
    report = verify_directory(directory)
    assert report["directory_ok"], report
    (run,) = report["runs"]
    counts = run["files"][0]["counts"]
    assert run["status"] == "complete" and counts.get("frame_scoring", 0) > 10
    assert counts.get("frame_telemetry_player", 0) > 10 and counts.get("abi_check") == 1
    assert any("mapping opened" in line for line in lines)
    assert not exists(owner.name)  # the probe released its handle on exit


def test_reserved_uncommitted_mapping_is_refused():
    owner = SyntheticMapping(flags=0x04000000)  # SEC_RESERVE: address space reserved but not committed
    try:
        reader = MappingReader(owner.name)
        with pytest.raises(MappingUnavailable) as exc:
            reader.open()
        assert exc.value.reason == "not_readable" and not reader.is_open
    finally:
        owner.close()
    assert not exists(owner.name)
