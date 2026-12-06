"""Assemble the MAPC test package: executable + operator guide + SHA256SUMS in a ZIP (stdlib only)."""
import argparse
import hashlib
import zipfile
from pathlib import Path

from .version import PROBE_VERSION

GUIDE = Path(__file__).resolve().parent / "OPERATOR_GUIDE.md"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build(dist):
    dist = Path(dist)
    exe = dist / "StintaraLmuNativeProbe.exe"
    if not exe.is_file():
        raise SystemExit("executable missing; run build-windows.ps1 first")
    name = f"StintaraLmuNativeProbe-{PROBE_VERSION}-windows-x64.zip"
    archive = dist / name
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(exe, exe.name)
        zf.write(GUIDE, "OPERATOR_GUIDE.md")
        zf.writestr("SHA256SUMS.txt", f"{sha256(exe)}  {exe.name}\n")
    sums = dist / "SHA256SUMS-native-probe.txt"
    sums.write_text(f"{sha256(archive)}  {name}\n{sha256(exe)}  {exe.name}\n", encoding="utf-8")
    print(sums.read_text(encoding="utf-8"), end="")
    return archive


def main():
    parser = argparse.ArgumentParser(description="package the native probe test build")
    parser.add_argument("--dist", required=True)
    build(parser.parse_args().dist)


if __name__ == "__main__":
    main()
