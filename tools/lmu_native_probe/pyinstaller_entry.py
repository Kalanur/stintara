"""Entry point for the standalone Windows executable (PyInstaller needs a script, not ``-m``)."""
from tools.lmu_native_probe.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
