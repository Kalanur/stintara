"""Capture writer for ``stintara-lmu-native-capture`` v1 (see docs/LMU_NATIVE_PROBE.md).

* gzip-compressed JSON Lines, one file per rotation window (time or compressed size, whichever comes first);
* the active file is named ``*.jsonl.gz.partial`` and is renamed only after a clean close, so an unexpected process
  end leaves an identifiable partial file and a manifest still in state ``running``;
* every closed file gets a sidecar ``*.meta.json`` with record counts, sizes and its SHA-256;
* a run manifest lists all files and the final run status (``complete``, ``aborted`` or ``failed``);
* producers never block: a bounded queue drops records when full, and every drop is counted per record type; the
  global ``seq`` assigned at submission makes every drop visible as a gap in the written sequence;
* write errors (for example disk full) stop the writer in a controlled way, the run is marked ``failed`` and the
  probe is told to stop; a free-space floor stops the run before the disk is actually full.
"""
import gzip
import hashlib
import json
import os
import queue
import shutil
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .privacy import scan_record

FORMAT = "stintara-lmu-native-capture"
FORMAT_VERSION = 1
_STOP = object()


def _atomic_json(path, payload):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def encode(record):
    return (json.dumps(record, separators=(",", ":"), allow_nan=False, ensure_ascii=False) + "\n").encode("utf-8")


class CaptureWriter:
    def __init__(self, directory, run_id, header, rotate_s=1800.0, rotate_bytes=500 * 1024 * 1024,
                 queue_size=8192, min_free_bytes=256 * 1024 * 1024, flush_s=2.0, clock=time.monotonic,
                 disk_usage=shutil.disk_usage, opener=open, utc_now=None):
        self.directory = Path(directory)
        self.run_id = run_id
        self.header = dict(header)
        self.rotate_s = rotate_s
        self.rotate_bytes = rotate_bytes
        self.min_free_bytes = min_free_bytes
        self.flush_s = flush_s
        self._clock = clock
        self._disk_usage = disk_usage
        self._opener = opener
        self._utc_now = utc_now or (lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
        self._queue = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._seq = 0
        self.drops = Counter()
        self.written = Counter()
        self.privacy_blocked = Counter()
        self.encode_errors = Counter()
        self.bytes_uncompressed = 0
        self.bytes_compressed_closed = 0
        self.files = []
        self.failure = None  # None or machine-readable reason
        self.stop_requested = None
        self._outlived_close = False  # the worker was still running when close() gave up waiting
        self._thread = None
        self._file = None
        self._started_mono = None
        self.manifest_path = self.directory / f"{run_id}.manifest.json"
        self._manifest = None
        self.manifest_lock_timeout_s = 5.0
        self._manifest_lock = threading.RLock()  # assembly and replacement of the manifest are one critical section

    # ---- producer side -------------------------------------------------------------------------------------------
    def start(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self._started_mono = self._clock()
        self._manifest = {"format": FORMAT, "format_version": FORMAT_VERSION, "run_id": self.run_id,
                          "status": "running", "started_utc": self.header.get("started_utc"), "files": []}
        _atomic_json(self.manifest_path, self._manifest)
        self._thread = threading.Thread(target=self._run, name="capture-writer", daemon=True)
        self._thread.start()

    def submit(self, record):
        """Queue a record without blocking. Returns False when it was dropped."""
        with self._lock:
            self._seq += 1
            record["seq"] = self._seq
        if self.failure or self.stop_requested:
            self._bump(self.drops, record.get("type", "?"))
            return False
        try:
            self._queue.put_nowait(record)
            return True
        except queue.Full:
            self._bump(self.drops, record.get("type", "?"))
            return False

    def _bump(self, counter, key):
        with self._lock:
            counter[key] += 1

    @property
    def healthy(self):
        return self.failure is None and self.stop_requested is None

    def queue_depth(self):
        return self._queue.qsize()

    def close(self, status="complete", reason="operator_stop", timeout=30.0):
        """Drain, close the active file and finalise the manifest. Returns the final run status."""
        self._stop_event.set()  # the worker also stops on an empty queue, however full it was before
        if self._thread is not None:
            deadline = time.monotonic() + timeout
            while self._thread.is_alive() and time.monotonic() < deadline:
                try:
                    self._queue.put(_STOP, timeout=0.2)
                    break
                except queue.Full:
                    continue
            self._thread.join(max(0.0, deadline - time.monotonic()))
            if self._thread.is_alive():  # never report a clean end while the writer still owns an open file
                self._outlived_close = True
                self.failure = self.failure or "writer_timeout"
        if self.failure:
            status = "failed"
        elif self.stop_requested and status == "complete":
            status, reason = "aborted", self.stop_requested
        if not self._finish_manifest(status, reason):
            status = "failed"
        return status

    def stats(self):
        elapsed = max(1e-9, self._clock() - (self._started_mono or self._clock()))
        try:
            active = self._file["raw"].tell() if self._file else 0
        except (ValueError, OSError, TypeError):  # file closed concurrently by the writer thread
            active = 0
        compressed = self.bytes_compressed_closed + active
        with self._lock:
            drops, blocked, encode_errors = dict(self.drops), dict(self.privacy_blocked), dict(self.encode_errors)
        return {"records_written": sum(self.written.values()), "drops": drops,
                "drops_total": sum(drops.values()), "queue_depth": self.queue_depth(),
                "privacy_blocked": blocked, "encode_errors": encode_errors,
                "bytes_uncompressed": self.bytes_uncompressed, "bytes_compressed": compressed,
                "write_rate_bytes_per_s": compressed / elapsed, "files_closed": len(self.files),
                "failure": self.failure}

    # ---- writer thread -------------------------------------------------------------------------------------------
    def _run(self):
        last_flush = self._clock()
        last_space = 0.0
        while True:
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                item = None
            if item is _STOP or (item is None and self._stop_event.is_set()):
                break
            if self.failure:
                if item is not None:
                    self._bump(self.drops, item.get("type", "?"))  # discarded after a write failure: still counted
                continue
            recorded = False
            try:
                now = self._clock()
                if item is not None:
                    if self._file is None:
                        self._open_file()
                    recorded = self._write(item) is not False
                    if self._file and (now - self._file["opened"] >= self.rotate_s
                                       or self._file["raw"].tell() >= self.rotate_bytes):
                        self._close_file("complete")
                if self._file and now - last_flush >= self.flush_s:
                    self._file["gz"].flush()  # sync flush: a crash keeps everything up to here decodable
                    self._file["raw"].flush()
                    last_flush = now
                if now - last_space >= 2.0:
                    last_space = now
                    if self._disk_usage(self.directory).free < self.min_free_bytes and not self.stop_requested:
                        self.stop_requested = "low_disk_space"
            except OSError as exc:
                self.failure = "disk_full" if getattr(exc, "winerror", None) in (39, 112) or exc.errno == 28 \
                    else "write_error"
                if item is not None and not recorded:
                    self._bump(self.drops, item.get("type", "?"))  # the record never became part of the file
                self._abandon_file()
            except Exception:  # unexpected defect: fail visibly instead of letting the thread die silently
                self.failure = "internal_error"
                if item is not None:
                    self._bump(self.drops, item.get("type", "?"))
                self._abandon_file()
        try:
            if self._file and not self.failure:
                self._close_file("complete")
        except OSError:
            self.failure = self.failure or "write_error"
        finally:
            if self._file:  # also after a writer_timeout failure: never leave the handle open
                self._abandon_file()
            if self._outlived_close:
                self._finish_manifest("failed", self.failure or "writer_timeout")  # accounting as of the real end of the worker

    def _open_file(self):
        index = len(self.files) + 1
        name = f"{self.run_id}-{index:04d}.jsonl.gz"
        path = self.directory / name
        raw = self._opener(path.with_name(name + ".partial"), "xb")
        self._file = {"name": name, "path": path, "raw": raw, "gz": None, "opened": self._clock(),
                      "counts": Counter(), "first_seq": None, "last_seq": None, "uncompressed": 0}
        # Registered before the gzip header is written, so a failure here still releases the handle.
        self._file["gz"] = gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0)
        header = {"type": "header", "format": FORMAT, "format_version": FORMAT_VERSION, "file_index": index,
                  **self.header}
        if not self._write(header):
            raise ValueError("capture header rejected")  # a file without a valid header is never produced

    def _write(self, record):
        kind = record.get("type", "?")
        if scan_record(record):  # last gate before persistence: never write a private-looking value
            self._bump(self.privacy_blocked, kind)
            self._bump(self.drops, kind)
            return False
        try:
            data = encode(record)
        except (ValueError, TypeError, OverflowError, RecursionError):
            self._bump(self.encode_errors, kind)  # e.g. a non-finite number: this record only, the run continues
            self._bump(self.drops, kind)
            return False
        self._file["gz"].write(data)
        self._file["uncompressed"] += len(data)
        self.bytes_uncompressed += len(data)
        self._file["counts"][kind] += 1
        self.written[kind] += 1
        seq = record.get("seq")
        if seq is not None:
            self._file["first_seq"] = self._file["first_seq"] or seq
            self._file["last_seq"] = seq
        return True

    def _close_file(self, status):
        f = self._file
        footer = {"type": "footer", "records": dict(f["counts"]), "first_seq": f["first_seq"],
                  "last_seq": f["last_seq"], "drops_total": sum(self.drops.values()), "drops": dict(self.drops)}
        if not self._write(footer):  # a file without its footer is never presented as a complete capture
            raise OSError("footer_rejected")
        f["gz"].close()
        f["raw"].flush()
        os.fsync(f["raw"].fileno())
        f["raw"].close()
        partial = f["path"].with_name(f["name"] + ".partial")
        os.replace(partial, f["path"])
        f["renamed"] = True
        size = f["path"].stat().st_size
        entry = {"name": f["name"], "status": status, "sha256": sha256_file(f["path"]), "bytes_compressed": size,
                 "bytes_uncompressed": f["uncompressed"], "records": dict(f["counts"]),
                 "first_seq": f["first_seq"], "last_seq": f["last_seq"],
                 "duration_s": round(self._clock() - f["opened"], 3)}
        _atomic_json(f["path"].with_name(f["name"] + ".meta.json"),
                     {"format": FORMAT, "format_version": FORMAT_VERSION, "run_id": self.run_id, **entry})
        self.bytes_compressed_closed += size
        self.files.append(entry)
        self._file = None
        with self._manifest_lock:
            self._manifest["files"] = list(self.files)
            _atomic_json(self.manifest_path, self._manifest)

    def _abandon_file(self):
        """After a write error: release the handle best-effort; the ``.partial`` file stays for inspection."""
        f, self._file = self._file, None
        if not f:
            return
        for closer in (f["gz"] and f["gz"].close, f["raw"].close):
            try:
                if closer:
                    closer()
            except (OSError, ValueError):
                pass
        name = f["name"] if f.get("renamed") else f["name"] + ".partial"
        self.files.append({"name": name, "status": "aborted", "sha256": None,
                           "records": dict(f["counts"]), "first_seq": f["first_seq"], "last_seq": f["last_seq"]})

    def _finish_manifest(self, status, reason):
        # The worker may finish after close() gave up waiting: never two writers at once, and never wait unbounded.
        if not self._manifest_lock.acquire(timeout=self.manifest_lock_timeout_s):
            self.failure = self.failure or "manifest_write_error"
            return False
        try:
            return self._finish_manifest_locked(status, reason)
        finally:
            self._manifest_lock.release()

    def _finish_manifest_locked(self, status, reason):
        if self._manifest is None:
            return True
        elapsed = max(1e-9, self._clock() - self._started_mono)
        stats = self.stats()
        self._manifest.update({
            "status": status, "stop_reason": self.failure or reason, "ended_utc": self._utc_now(),
            "files": list(self.files), "duration_s": round(elapsed, 3),
            "records_written": stats["records_written"], "records_submitted": self._seq,
            "drops": dict(self.drops), "drops_total": sum(self.drops.values()),
            "privacy_blocked": dict(self.privacy_blocked), "encode_errors": dict(self.encode_errors),
            "bytes_uncompressed": self.bytes_uncompressed, "bytes_compressed": self.bytes_compressed_closed,
            "write_rate_bytes_per_s": round(self.bytes_compressed_closed / elapsed, 1),
        })
        try:
            _atomic_json(self.manifest_path, self._manifest)
        except OSError:
            self.failure = self.failure or "manifest_write_error"
            return False
        return True
