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
    ("steam_id", re.compile(r"(?<!\d)7656119\d{10}(?!\d)")),
)
_IPV6_CANDIDATE = re.compile(r"[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d)")  # letters and underscores may touch an address
_STEAM_RANGE = (76561190000000000, 76561200000000000)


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


def _has_ipv6(text):
    """True when any address-shaped run, or any suffix of it (adjacent hex letters like ``ID2001:db8::1``), parses."""
    for candidate in _IPV6_CANDIDATE.findall(text):
        candidate = candidate[:100]
        for start in range(len(candidate)):
            tail = candidate[start:]
            if tail.count(":") < 2:
                break
            for variant in (tail, tail.strip(":"), tail.rsplit(":", 1)[0]):  # last: "addr:port"
                try:
                    address = ipaddress.ip_address(variant)
                except ValueError:
                    continue
                if address.version == 6 and not (address.is_loopback or address.is_unspecified):
                    return True
    return False


def _scan_string(text, path, findings):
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


def scan_record(record, path="$"):
    """Return a list of ``(json_path, finding)`` tuples; empty means the record passed."""
    findings = []
    stack = [(path, record)]
    while stack:
        where, value = stack.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if key in FORBIDDEN_KEYS:
                    findings.append((f"{where}.{key}", "forbidden_key"))
                stack.append((f"{where}.{key}", item))
        elif isinstance(value, list):
            stack.extend((f"{where}[{i}]", item) for i, item in enumerate(value))
        elif isinstance(value, str):
            _scan_string(value, where, findings)
        elif isinstance(value, int) and not isinstance(value, bool) and _STEAM_RANGE[0] <= value < _STEAM_RANGE[1]:
            findings.append((where, "steam_id"))
    return findings
