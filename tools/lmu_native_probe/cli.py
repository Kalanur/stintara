"""Command line: ``run`` (capture), ``verify`` (integrity + privacy) and ``selftest`` (static ABI check).

Network-free by construction: no module of this package imports socket, http, urllib, ssl, asyncio or websockets
(enforced by tests). Output is confined to a private directory: ``<repository>/data`` when run from sources (gitignored)
or ``data`` next to the executable for the packaged build.
"""
import argparse
import json
import math
import signal
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .capture import CaptureWriter
from .layout import MAPPING_NAME, layout_fingerprint, verify_layout
from .privacy import Pseudonymizer
from .probe import Engine, capture_header, run
from .shm import MappingReader
from .verify import verify_directory
from .version import PROBE_VERSION


def private_root():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data"
    return Path(__file__).resolve().parents[2] / "data"


def output_directory(value):
    root = private_root().resolve()
    path = Path(value) if value else root / "native-probe" / "captures"
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_relative_to(root):
        raise ValueError("capture output must stay inside the private data directory")
    return path


def new_run_id():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"lmu-native-{stamp}-{uuid.uuid4().hex[:6]}"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, f"Invalid arguments: {message}. Use --help.\n")


def build_parser():
    parser = _Parser(prog="lmu-native-probe", description="Read-only LMU shared-memory shadow capture (NAR-002).")
    sub = parser.add_subparsers(dest="command")
    r = sub.add_parser("run", help="capture until Ctrl+C")
    r.add_argument("--out", help="capture directory, relative to the private data directory")
    r.add_argument("--rate-hz", type=float, default=50.0)
    r.add_argument("--field-hz", type=float, default=1.0)
    r.add_argument("--rotate-minutes", type=float, default=30.0)
    r.add_argument("--rotate-mb", type=float, default=500.0)
    r.add_argument("--min-free-mb", type=float, default=1024.0)
    r.add_argument("--max-minutes", type=float, default=None)
    r.add_argument("--status-seconds", type=float, default=5.0)
    r.add_argument("--stale-seconds", type=float, default=10.0)
    r.add_argument("--mapping-name", default=MAPPING_NAME, help=argparse.SUPPRESS)  # isolated test mappings only
    v = sub.add_parser("verify", help="check capture integrity, checksums and privacy")
    v.add_argument("directory", nargs="?")
    sub.add_parser("selftest", help="static ABI/layout check of this build")
    sub.add_parser("version")
    return parser


def _validate(args):
    numbers = [args.rate_hz, args.field_hz, args.rotate_minutes, args.rotate_mb, args.min_free_mb,
               args.status_seconds, args.stale_seconds] + ([args.max_minutes] if args.max_minutes is not None else [])
    if not all(math.isfinite(x) for x in numbers):
        raise ValueError("numeric options must be finite")
    checks = [(0 < args.rate_hz <= 200, "--rate-hz must be in (0, 200]"),
              (0 < args.field_hz <= args.rate_hz, "--field-hz must be in (0, rate]"),
              (args.rotate_minutes > 0 and args.rotate_mb > 0, "rotation limits must be positive"),
              (args.min_free_mb >= 0, "--min-free-mb must be >= 0"),
              (args.max_minutes is None or args.max_minutes > 0, "--max-minutes must be positive"),
              (args.status_seconds > 0 and args.stale_seconds > 0, "intervals must be positive")]
    for ok, message in checks:
        if not ok:
            raise ValueError(message)


def cmd_run(args, out=print):
    errors = verify_layout()
    if errors:
        out("[probe] layout self-check FAILED; refusing to read shared memory:")
        for error in errors:
            out(f"  {error}")
        return 3
    _validate(args)
    directory = output_directory(args.out)
    run_id = new_run_id()
    config = {"rate_hz": args.rate_hz, "field_hz": args.field_hz, "rotate_minutes": args.rotate_minutes,
              "rotate_mb": args.rotate_mb, "min_free_mb": args.min_free_mb, "max_minutes": args.max_minutes,
              "custom_mapping": args.mapping_name != MAPPING_NAME}
    writer = CaptureWriter(directory, run_id, capture_header(run_id, config), rotate_s=args.rotate_minutes * 60,
                           rotate_bytes=int(args.rotate_mb * 1024 * 1024),
                           min_free_bytes=int(args.min_free_mb * 1024 * 1024))
    engine = Engine(Pseudonymizer(), field_interval_s=1.0 / args.field_hz)
    stop = threading.Event()

    def request_stop(*_):
        stop.set()

    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                previous[name] = signal.signal(getattr(signal, name), request_stop)
            except (ValueError, OSError):
                pass
    out(f"[probe] Stintara LMU native probe {PROBE_VERSION} (read-only, offline). Run {run_id}")
    out(f"[probe] captures: {directory.name}/ under the private data directory; stop with Ctrl+C")
    writer.start()
    status, reason = "complete", "operator_stop"
    try:
        reason = run(lambda: _open(args.mapping_name), writer, engine, stop, rate_hz=args.rate_hz,
                     stale_s=args.stale_seconds, status_s=args.status_seconds,
                     max_duration_s=args.max_minutes * 60 if args.max_minutes else None, out=out)
    except Exception as exc:  # unexpected: keep the capture consistent and report the class only
        status, reason = "aborted", f"exception:{type(exc).__name__}"
    finally:
        for name, handler in previous.items():
            signal.signal(getattr(signal, name), handler)
        final = writer.close(status, reason)
    out(f"[probe] stopped: status={final} reason={writer.failure or reason}")
    tool = r".\StintaraLmuNativeProbe.exe" if getattr(sys, "frozen", False) else "python -m tools.lmu_native_probe"
    out(f"[probe] verify with: {tool} verify" + ("" if args.out is None else f' "{args.out}"'))
    return 0 if final == "complete" else 1


def _open(name):
    reader = MappingReader(name)
    reader.open()
    return reader


def cmd_verify(args, out=print):
    directory = output_directory(args.directory)
    report = verify_directory(directory)
    out(json.dumps(report, indent=2))
    return 0 if report["directory_ok"] else 1


def main(argv=None, out=print):
    argv = list(sys.argv[1:] if argv is None else argv) or ["run"]  # double-click on the packaged exe: run
    args = build_parser().parse_args(argv)
    command = args.command or "run"
    if args.command is None:
        out("[probe] choose a command: run, verify, selftest, version")
        return 2
    try:
        if command == "run":
            return cmd_run(args, out)
        if command == "verify":
            return cmd_verify(args, out)
        if command == "selftest":
            errors = verify_layout()
            out(json.dumps({"ok": not errors, "errors": errors, "layout_fingerprint": layout_fingerprint()}))
            return 0 if not errors else 3
        out(PROBE_VERSION)
        return 0
    except ValueError as exc:
        out(f"[probe] {exc}")
        return 2
