"""Per-run pseudonymisation and the automated privacy scan of capture records.

Pseudonyms are HMAC-SHA256 values under a random key that exists only in process memory for one run and is never
written anywhere. They are stable inside one run (so driver changes stay visible) and cannot be correlated across
runs. They are not suitable for, and must not be used for, cross-session identity matching.
"""
import hashlib
import hmac
import ipaddress
import os
import re

# Raw vendor fields that must never appear in a capture, under any key spelling used by this probe.
FORBIDDEN_KEYS = frozenset({
    "mPlrFileName", "plr_file", "paths", "userData", "customVariables", "stewardResults", "playerProfile",
    "pluginsFolder", "mAppWindow", "app_window", "mResultsStreamPointer", "mVehiclePointer", "mSteamID", "steam_id",
    "mServerPublicIP", "server_ip", "mDriverName", "mPlayerName", "mServerName", "scoringStream", "scoring_stream",
    "mVehFilename",
})
_PATTERNS = (
    ("windows_path", re.compile(r"(?i)\b[a-z]:[\\/]")),
    ("rooted_windows_path", re.compile(r"(?<![\w.\-])\\[^\\\s]+\\")),
    ("unc_path", re.compile(r"\\\\[^\\\s]+\\")),
    ("posix_home", re.compile(r"/(?:Users|home)/[^/\s]+")),
    ("posix_absolute_path", re.compile(r"(?<![\w.\-])/[^/\n]*/")),  # also paths that contain spaces
    ("rooted_single_component", re.compile(r"(?<![\w.\-])[/\\][^\s/\\]")),
    ("steam2_id", re.compile(r"(?i)(?<![A-Za-z0-9])STEAM_[0-9]:[0-9]:[0-9]+")),
    ("steam3_id", re.compile(r"\[[A-Za-z]:[0-9]:[0-9]+(?::[0-9]+)?\]|(?<![A-Za-z0-9])U:[0-9]:[0-9]+")),
    ("steam_id", re.compile(r"(?<!\d)(?:7656119\d{10}|7656120[0-2]\d{9})(?!\d)")),
)
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d)")  # letters and underscores may touch an address
_STEAM_RANGE = (76561190000000000, 76561203000000000)  # individual SteamID64s end at 76561202255233023


class Pseudonymizer:
    def __init__(self, key=None):
        self._key = key if key is not None else os.urandom(32)

    def __call__(self, kind, value):
        if value in (None, "", 0, b""):
            return None
        digest = hmac.new(self._key, f"{kind}\0{value}".encode("utf-8", "replace"), hashlib.sha256).hexdigest()
        return "h:" + digest[:16]

    def __repr__(self):  # never expose the key through logging
        return "Pseudonymizer(<ephemeral>)"


MAX_SCAN_CHARS = 2048  # captured strings are bounded far below this; anything longer fails closed
_IPV6_RUN = re.compile(r"[0-9A-Fa-f:.]{3,}")  # a plain character-class run: linear time
_IPV6_MAX_LEN = 45  # longest textual IPv6 form (including an embedded IPv4 tail)


def _has_ipv6(text):
    """True when any bounded substring of an address-shaped run parses as a non-trivial IPv6 address.

    Every window of at most 45 characters is examined, so adjacent letters, digits, brackets or ports cannot hide an
    address, and the cost is linear in the string length.
    """
    for match in _IPV6_RUN.finditer(text):
        run = match.group()
        if run.count(":") < 2:
            continue
        for start in range(len(run)):
            for end in range(start + 3, min(len(run), start + _IPV6_MAX_LEN) + 1):
                window = run[start:end]
                if window.count(":") < 2:
                    continue
                try:
                    address = ipaddress.ip_address(window)
                except ValueError:
                    continue
                if address.version == 6 and not (address.is_loopback or address.is_unspecified):
                    return True
    return False


def _scan_string(text, path, findings):
    if len(text) > MAX_SCAN_CHARS:
        findings.append((path, "oversized_string"))
        return
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            findings.append((path, name))
    if _has_ipv6(text):
        findings.append((path, "ipv6"))
    for match in _IPV4.findall(text):
        try:
            address = ipaddress.ip_address(match)
        except ValueError:
            continue
        if not (address.is_loopback or address.is_unspecified):
            findings.append((path, "ipv4"))


def looks_private(text):
    """True when a free-form string carries a path, address or Steam-ID-shaped value."""
    found = []
    _scan_string(text, "$", found)
    return bool(found)


def _safe_key(key):
    """A key is echoed into finding paths only when it is plain and itself passes every privacy pattern."""
    if not (isinstance(key, str) and len(key) <= 64 and re.fullmatch(r"[A-Za-z0-9_]+", key)):
        return "<key>"
    probe = []
    _scan_string(key, "", probe)
    return "<key>" if probe else key


def scan_record(record, path="$"):
    """Return a list of ``(json_path, finding)`` tuples; empty means the record passed.

    Every string, every dictionary key and every element of every container is examined; a value type that JSON
    encoding of this format never produces fails closed. Paths never echo an unsafe key.
    """
    findings = []
    stack = [(path, record)]
    while stack:
        where, value = stack.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                label = _safe_key(key)
                if key in FORBIDDEN_KEYS:
                    findings.append((f"{where}.{label}", "forbidden_key"))
                _scan_string(key if isinstance(key, str) else str(key), f"{where}.{label}#key", findings)
                stack.append((f"{where}.{label}", item))
        elif isinstance(value, (list, tuple)):
            stack.extend((f"{where}[{i}]", item) for i, item in enumerate(value))
        elif isinstance(value, str):
            _scan_string(value, where, findings)
        elif isinstance(value, bool) or value is None or isinstance(value, float):
            continue
        elif isinstance(value, int):
            if _STEAM_RANGE[0] <= value < _STEAM_RANGE[1]:
                findings.append((where, "steam_id"))
        else:
            findings.append((where, "unsupported_type"))
    return findings
