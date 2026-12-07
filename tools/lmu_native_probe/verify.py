"""Offline integrity and privacy verification of a capture directory (no network, read-only)."""
import gzip
import json
import re
import zlib
from pathlib import Path

from .capture import FORMAT, FORMAT_VERSION, sha256_file
from .privacy import scan_record

MAX_FINDINGS = 50
_TRUNCATED = object()  # unique marker: no decoded JSON value can ever equal it
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_UNSEQUENCED = ("header", "footer")
_STATUSES = ("running", "complete", "aborted", "failed")


def _strict_object(pairs):
    """Reject duplicate members: json.loads would silently keep only the last value and hide the earlier one."""
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate_member")
        seen[key] = value
    return seen


def _read_lines(path, tolerant=False):
    """Yield ``(record, byte_count)``; ``(_TRUNCATED, 0)`` marks a truncated tail.

    With ``tolerant`` a truncated gzip tail (crash) ends iteration instead of raising.
    """
    with gzip.open(path, "rb") as handle:
        while True:
            try:
                line = handle.readline()
            except (EOFError, zlib.error, OSError):
                if tolerant:
                    yield _TRUNCATED, 0
                    return
                raise
            if not line:
                return
            if tolerant and not line.endswith(b"\n"):
                yield _TRUNCATED, 0
                return
            yield json.loads(line, object_pairs_hook=_strict_object), len(line)


def verify_file(path, expected=None, tolerant=False, prev_seq=0):
    """Decode one capture file and cross-check it against its sidecar/manifest entry and its own footer."""
    result = {"name": path.name, "ok": True, "problems": [], "records": 0, "privacy_findings": [],
              "first_seq": None, "last_seq": prev_seq, "seq_records": 0}

    def problem(text):
        result["ok"] = False
        if text not in result["problems"]:
            result["problems"].append(text)

    if expected is not None and not isinstance(expected, dict):
        problem("expected_metadata_invalid")
        expected = None
    if expected is not None and not tolerant:
        digest = expected.get("sha256")
        if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
            problem("missing_or_invalid_sha256")  # a closed capture always carries its checksum
        else:
            try:
                if sha256_file(path) != digest:
                    problem("sha256_mismatch")
            except OSError:
                problem("unreadable:OSError")
    counts = {}
    measured_bytes = 0
    last_seq = prev_seq
    header = footer = None
    truncated = False
    try:
        for record, size in _read_lines(path, tolerant):
            if record is _TRUNCATED:
                truncated = True
                break
            result["records"] += 1
            measured_bytes += size
            if not isinstance(record, dict):
                problem("record_not_an_object")
                continue
            kind = record.get("type")
            if not isinstance(kind, str):
                problem("record_type_invalid")
                continue
            counts[kind] = counts.get(kind, 0) + 1
            if result["records"] == 1:
                header = record
            footer = record if kind == "footer" else footer
            seq = record.get("seq")
            if seq is None and kind not in _UNSEQUENCED and result["records"] > 1:
                problem("missing_sequence")  # every producer record carries a sequence number
            elif seq is not None and (not isinstance(seq, int) or isinstance(seq, bool) or seq < 1):
                problem("sequence_invalid")
            elif seq is not None:
                result["seq_records"] += 1
                if seq <= last_seq:
                    problem("seq_not_increasing")  # also catches a restart of the numbering in a later file
                last_seq = seq
                if result["first_seq"] is None:
                    result["first_seq"] = seq
            findings = scan_record(record)
            if findings and len(result["privacy_findings"]) < MAX_FINDINGS:
                result["privacy_findings"].extend(f"{where}:{what}" for where, what in findings)
    except Exception as exc:  # a verifier reports malformed input, it never raises on it
        problem(f"unreadable:{type(exc).__name__}")
    result["last_seq"] = last_seq
    if result["privacy_findings"]:
        problem("privacy_findings")
    if header is None or header.get("type") != "header" or header.get("format") != FORMAT \
            or header.get("format_version") != FORMAT_VERSION:
        problem("missing_or_unknown_header")
    result["truncated"] = truncated
    body = {k: v for k, v in counts.items() if k != "footer"}
    if footer is None:
        if not tolerant:
            problem("missing_footer")
    else:
        if footer.get("records") != body:
            problem("footer_counts_mismatch")
        measured = (result["first_seq"], result["last_seq"] if result["first_seq"] is not None else None)
        if (footer.get("first_seq"), footer.get("last_seq")) != measured:
            problem("footer_sequence_mismatch")
    if expected and footer is not None:
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        measured_last = result["last_seq"] if result["first_seq"] is not None else None
        checks = {"records": counts, "first_seq": result["first_seq"], "last_seq": measured_last,
                  "bytes_compressed": size,
                  "bytes_uncompressed": measured_bytes}
        for key, measured in checks.items():
            if key in expected and expected[key] != measured:
                problem(f"metadata_mismatch:{key}")
    result["counts"] = counts
    return result


def _plain_capture_name(name):
    if not isinstance(name, str) or not name or name != Path(name).name or "\\" in name or ":" in name:
        return False
    return name.endswith((".jsonl.gz", ".jsonl.gz.partial"))


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_strict_object)


def _metadata_findings(document):
    return [f"{where}:{what}" for where, what in scan_record(document)][:MAX_FINDINGS]


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _reconcile(manifest, decoded, seq_decoded, max_seq, file_count):
    """Run-level accounting of a completed run against what the capture files really contain."""
    written, submitted = _count(manifest.get("records_written")), _count(manifest.get("records_submitted"))
    drops = manifest.get("drops_total")
    if written is None or submitted is None or _count(drops) is None:
        return ["accounting_fields_invalid"]
    problems = []
    per_type = manifest.get("drops")
    if not isinstance(per_type, dict) or any(_count(v) is None for v in per_type.values()) \
            or sum(per_type.values()) != drops:
        problems.append("drops_inconsistent")
    if written != decoded:
        problems.append("records_written_mismatch")
    if submitted < max(seq_decoded, max_seq) or submitted - seq_decoded > drops:
        problems.append("records_submitted_unreconciled")  # every unwritten sequence number must be a counted drop
    if drops - max(0, submitted - seq_decoded) > 2 * (file_count + 1):
        problems.append("drops_exceed_unwritten_records")  # only headers/footers can be dropped without a sequence
    return problems


def verify_directory(directory):
    directory = Path(directory)
    report = {"directory_ok": True, "runs": [], "orphans": []}
    listed = set()
    for manifest_path in sorted(directory.glob("*.manifest.json")):
        try:
            manifest = _load(manifest_path)
        except (OSError, ValueError, RecursionError):
            manifest = None
        if not isinstance(manifest, dict):
            report["runs"].append({"run_id": None, "status": None, "ok": False, "files": [],
                                   "problem": "manifest_unreadable_or_not_an_object"})
            listed.add(manifest_path.name)
            continue
        run = {"run_id": manifest.get("run_id"), "status": manifest.get("status") if isinstance(manifest.get("status"), str) else None, "ok": True, "files": []}
        if manifest.get("format") != FORMAT or manifest.get("format_version") != FORMAT_VERSION:
            run["ok"] = False
            run["problem"] = "unknown_format"
        leaks = _metadata_findings(manifest)
        if leaks:
            run["ok"] = False
            run["problems"] = ["privacy_findings_in_manifest"]
            run["privacy_findings"] = leaks
        if manifest.get("status") == "running":
            run["status"] = "unclean_abort"  # the process ended without finalising the manifest
        prev_seq = 0
        decoded = seq_decoded = max_seq = 0
        entries = manifest.get("files", [])
        if not isinstance(entries, list):
            run["ok"] = False
            run["problems"] = run.get("problems", []) + ["files_invalid"]
            entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                run["ok"] = False
                run["files"].append({"name": "<invalid>", "ok": False, "problems": ["file_entry_invalid"]})
                continue
            name = entry.get("name")
            if not _plain_capture_name(name):  # never follow absolute, UNC, drive-qualified or nested names
                run["ok"] = False
                run["files"].append({"name": "<invalid>", "ok": False, "problems": ["invalid_file_name"]})
                continue
            path = directory / name
            listed.add(path.name)
            if not path.exists():
                result = {"name": path.name, "ok": False, "problems": ["missing"]}
            elif entry.get("status") == "aborted" or path.name.endswith(".partial"):
                result = verify_file(path, None, tolerant=True, prev_seq=prev_seq)
                result["status"] = "aborted"
            else:
                sidecar = path.with_name(path.name + ".meta.json")
                result = verify_file(path, entry, prev_seq=prev_seq)
                result["status"] = entry.get("status")
                if not sidecar.exists():
                    result["ok"] = False
                    result["problems"].append("missing_sidecar")
                else:
                    listed.add(sidecar.name)
                    try:
                        meta = _load(sidecar)
                    except (OSError, ValueError, RecursionError):
                        meta = {"unreadable": True}
                        result["ok"] = False
                        result["problems"].append("sidecar_unreadable")
                    if not isinstance(meta, dict):
                        meta = {}
                        result["ok"] = False
                        result["problems"].append("sidecar_not_an_object")
                    leaks = _metadata_findings(meta)
                    if leaks:
                        result["ok"] = False
                        result["problems"].append("privacy_findings_in_sidecar")
                        result["privacy_findings"] = leaks
                    for key in ("sha256", "bytes_compressed", "bytes_uncompressed", "records", "first_seq",
                                "last_seq"):
                        if meta.get(key) != entry.get(key):
                            result["ok"] = False
                            result["problems"].append(f"sidecar_manifest_mismatch:{key}")
            prev_seq = result.get("last_seq") or prev_seq
            decoded += result.get("records", 0)
            seq_decoded += result.get("seq_records", 0)
            max_seq = max(max_seq, result.get("last_seq") or 0)
            run["ok"] = run["ok"] and result["ok"]
            run["files"].append(result)
        if manifest.get("status") not in _STATUSES:
            run["ok"] = False
            run["problems"] = run.get("problems", []) + ["status_invalid"]
        if manifest.get("status") == "complete":
            problems = _reconcile(manifest, decoded, seq_decoded, max_seq, len(entries))
            if problems:
                run["ok"] = False
                run["problems"] = run.get("problems", []) + problems
        listed.add(manifest_path.name)
        report["runs"].append(run)
    for path in sorted(directory.iterdir()) if directory.exists() else []:
        if not path.is_file() or path.name in listed or path.name.endswith(".tmp"):
            continue
        if path.name.endswith(".meta.json"):  # an unlisted sidecar is still scanned like any other metadata
            try:
                leaks = _metadata_findings(_load(path))
            except (OSError, ValueError, RecursionError):
                leaks = ["unreadable"]
            report["orphans"].append({"name": path.name, "status": "unlisted_sidecar", "ok": not leaks,
                                      "problems": ["privacy_findings_in_sidecar"] if leaks else [],
                                      "privacy_findings": leaks})
            continue
        if path.name.endswith(".jsonl.gz.partial"):
            result = verify_file(path, None, tolerant=True)
            result["status"] = "unclosed_partial"
        elif path.name.endswith(".jsonl.gz"):
            result = verify_file(path, None)  # closed but unlisted: decode and scan it like any other capture
            result["status"] = "unlisted_closed"
            result["ok"] = False
            result["problems"].append("unlisted_closed_capture")
        else:
            result = {"name": path.name, "status": "unlisted", "ok": True, "problems": []}
        report["orphans"].append(result)
    report["directory_ok"] = bool(report["runs"]) and all(r["ok"] for r in report["runs"]) and all(
        o.get("ok", True) and not o.get("privacy_findings") for o in report["orphans"])
    return report
