# Stintara LMU Native Probe – operator guide (offline field test)

The probe is a **read-only diagnostic recorder**. It opens LMU's built-in shared memory (`LMU_Data`) read-only,
writes a compressed local capture and nothing else. It is not the Stintara agent. It does not replace LMU Pitwall
and sends no data anywhere.

What it never does:

- create the mapping or write to it;
- use the game's lock or its events;
- open the LMU process;
- inject anything;
- call the LMU REST API;
- open network connections;
- read Steam or RaceControl credentials.

## Prerequisites

- Windows 10/11 x64 on the gaming PC.
- Le Mans Ultimate with its built-in shared memory enabled. This is the same setting Pitwall uses; the probe changes
  no game settings.
- Free disk space: plan for **at least 250 MB per hour** of capture and keep **2 GB** free.
  - A synthetic 50-car test measured about 85 MB/h. Real data compresses less well. The probe prints the real
    rate every 5 s.
  - It stops cleanly when free space falls below 1 GB (`--min-free-mb`).
- No installation and no administrator rights. The package is a single `StintaraLmuNativeProbe.exe` plus this guide.

## Unpack and check

1. Unzip `StintaraLmuNativeProbe-<version>-windows-x64.zip` into an empty folder, for example a folder under your
   Documents. Do not use a cloud-synced folder.
2. Compare the checksum with the value from the build report:
   ```powershell
   Get-FileHash .\StintaraLmuNativeProbe.exe -Algorithm SHA256
   ```
   It must match `SHA256SUMS.txt`.
3. Static self-test (needs no game):
   ```powershell
   .\StintaraLmuNativeProbe.exe selftest
   ```
   Expected: `{"ok": true, "errors": [], ...}`. Any other result: stop and report it.

Captures are written **only** to the `data\native-probe\captures\` folder next to the executable.

## Start

Open PowerShell in the folder and run:

```powershell
.\StintaraLmuNativeProbe.exe run
```

You can start the probe before or after LMU, and Pitwall may run at the same time. Run each recorder (Pitwall RAW
capture, probe) exactly once.

Useful options:

- `--max-minutes 120` stops the probe on its own after 120 minutes.
- `--rotate-minutes 30` and `--rotate-mb 500` control file rotation (these are the defaults).

## Expected status messages

| Message | Meaning |
|---|---|
| `mapping unavailable: not_found (waiting; the probe never creates it)` | LMU is not running or its shared memory is off. The probe waits. |
| `mapping opened` | Reading has started. |
| `[probe] mapping=open game_version=… gen=… seg=… player=driving … retry_rate=… drops=0 written=…MB rate=…kB/s` | Health line every 5 s. |
| `data stale; releasing the mapping and reopening later` | Nothing has changed for 10 s, for example in a menu, paused, or after the game closed. The probe lets go so the game can drop the mapping, then reopens it. |
| `mapping reopened` | Reading has resumed after a release; the capture marks the continuity break. |
| `layout self-check FAILED` | This build does not match the expected layout. The probe refuses to read. Report it. |

How to read the health line:

- `player` shows `driving` only while you control your own car and the identification is unambiguous.
- `no_vehicle` means spectating or in a menu. `not_in_control` means AI control, for example in the pit lane.
- `ambiguous` means the identification is unclear; the probe reports no player car rather than guess.
- `drops` should stay 0. `retry_rate` is the measured witness-retry rate.

## Stop cleanly

Press **Ctrl+C** once (Ctrl+Break also works) and wait for:

```
[probe] stopped: status=complete reason=operator_stop
```

The probe then closes the current file, writes the checksums and finalises the run manifest.

Do not close the window with the X button and do not kill the process. That leaves a `*.partial` file and a
manifest with status `running`. It is still readable, but `verify` reports it as an unclean abort.

## Collect Pitwall RAW and Results XML in parallel

To compare against references, record the same session three ways:

1. **Pitwall RAW capture**: use the existing Stintara workflow unchanged (`tools/capture.ps1` or the procedure from
   the replay documentation).
2. **Native probe**: as described above.
3. **LMU Results XML**: after the session, copy the session's results file from LMU's results folder.

Write down the local start and end time (clock time), the session type and anything unusual, such as a restart,
reconnect, pit stop, driver change, red flag or post-race spectating. Keep all three sources together in a private
folder. Never share them publicly.

## Check capture integrity

```powershell
.\StintaraLmuNativeProbe.exe verify
```

This checks every capture in `data\native-probe\captures\`:

- SHA-256 per file against the sidecar and the manifest;
- complete gzip decoding, header and footer records;
- record counts and sequence numbers;
- an automatic privacy scan.

It exits with code `0` and `"directory_ok": true` when everything is in order. A run with status `aborted` (for
example low disk) is readable; `unclean_abort` means the process did not end normally.

## Privacy

Captures contain no plain-text Steam IDs, server addresses or names, player or driver names, file paths, window
handles, memory dumps or scoring stream content.

Names and IDs are replaced by keyed pseudonyms. The key is random per run and is never saved. Pseudonyms therefore
cannot be matched across runs and must not be used for identity correlation. Captures remain private test data all
the same.

## Troubleshooting

| Symptom | Action |
|---|---|
| Stays on `not_found` while driving | Check that shared memory is enabled in LMU and restart LMU. The probe does not need administrator rights; do not run it elevated. |
| `access_denied` | LMU and the probe run under different user accounts or elevation levels. Start both normally as the same user. |
| `too_small` | The mapping is smaller than expected, which suggests a game update changed the layout. Stop and report the game version. |
| `retry_rate` well above 0.01 or `drops` > 0 | Note it in the test log. Check CPU load and disk speed. |
| `stopped: status=aborted reason=low_disk_space` | Free up disk space. Already closed files are complete. |
| `status=failed reason=disk_full` or `write_error` | The disk is full or failed. Closed files are intact; the last file is kept as `.partial`. |
| Antivirus quarantines the exe | Compare the checksum. Do not add global exclusions; report the incident. |
| "An application control policy has blocked this file" (Smart App Control or another application control policy) | The test build is unsigned. Do not turn off the protection. Use the source fallback below or wait for a signed build. |

### Source fallback (same code, no executable)

Use a 64-bit Python 3.11 or newer and a checkout of the NAR-002 branch. Run these from the repository root. No
packages are needed beyond the standard library.

```powershell
python -m tools.lmu_native_probe selftest
python -m tools.lmu_native_probe run
python -m tools.lmu_native_probe verify
```

In this mode captures go to the repository's `data\native-probe\captures\` folder, which is gitignored.
