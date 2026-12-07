# LMU native shared-memory probe (NAR-002)

**Status:**
- Standalone diagnostic tool under `tools/lmu_native_probe/`.
- Implemented and verified with synthetic data only.
- Not integrated into the agent, the protocol, the server or the database.
- No runtime validation against a real LMU instance yet. Every runtime criterion below is **UNVERIFIED**.
- Operator instructions: [`tools/lmu_native_probe/OPERATOR_GUIDE.md`](../tools/lmu_native_probe/OPERATOR_GUIDE.md).

## Purpose and boundaries

The probe records LMU's built-in shared memory (`LMU_Data`) read-only, as a shadow source next to the existing
Pitwall pipeline. It answers whether a native source could replace Pitwall later. It does not change production
behaviour and LMU Pitwall remains the production adapter.

Hard boundaries, enforced in code and by tests:

- It only calls `OpenFileMappingW(FILE_MAP_READ)` and `MapViewOfFile(FILE_MAP_READ)`.
- It never creates a mapping and never opens one for writing. Python's `mmap` is not used, because it would create
  a missing mapping.
- It does not use the vendor lock or the gate events, does not open process handles and does no DLL injection.
- It makes no REST calls and opens no network connections. The test suite rejects socket, HTTP, SSL, asyncio and
  websockets imports and runs the engine with sockets disabled.
- A missing mapping produces a clear status and a wait.
- Stale data (no change for 10 s) releases view and handle, so the game can drop the mapping after it exits.
  Reopening is explicit and creates a continuity event.
- Output goes only to `<repository>/data/…` (gitignored) or to `data\` next to the packaged executable.

## ABI and layout

The structures are written independently in `layout.py` for Windows x64 (LLP64):

- `long` is 4 bytes; pointers, `HWND` and `size_t` are 8 bytes.
- Record structures use 4-byte packing.
- The four container sections use natural alignment.

| Item | Value |
|---|---|
| `VehicleScoringInfoV01` / `TelemInfoV01` / `TelemWheelV01` | 584 / 1888 / 260 B |
| `ScoringInfoV01` | 548 B, followed by 4 padding bytes; `scoringStreamSize` at +552, vehicles at +560 |
| Sections generic / paths / scoring / telemetry | offset 0 / 332 / 1632 / 128464 |
| End of data | **324 820** |
| Size of the outer object | **324 824** |

Why two sizes:

- With natural alignment the outer object rounds up to a multiple of 8. A C++ `sizeof` of the vendor declaration
  therefore yields 324 824.
- Libraries that declare everything with 4-byte packing (for example pyLMU) report 324 820.
- Both describe the same data: the last 4 bytes are tail padding that nobody writes.
- The reader requires a mapped region of at least 324 820 bytes and never reads beyond it.

Safety rules:

- **Static check.** `verify_layout()` pins every size and the key offsets. A mismatch makes `run` refuse to start
  (fail closed). The layout fingerprint and the game version are stored in every capture header and in each
  `abi_check` record.
- **Bounded reads.** Every read is bounded by the validated range. Vehicle indices are limited to 0..103 regardless
  of the counts in memory.
- **Foreign pointers.** `mResultsStream` and `mVehicle` are kept as opaque integers, never dereferenced and never
  written.
- **Strings.** Decoding stops at the first NUL, is limited by the field length and drops control characters.
- **Floats.** NaN and Inf become `null` and are listed under `issues`.
- **Unknown enums.** Values stay raw and are flagged; they are never mapped to a guessed meaning.
- **Fail-closed scoring.** A scoring frame is rejected when the vehicle count is outside 0..104, the clock is
  implausible, the stream size exceeds its capacity, or vehicle IDs are duplicated or negative.

Licensing:

- The vendor header is proprietary. It is not copied, modified or redistributed.
- Field names follow its published semantics.
- No GPL code is used.
- The MIT-licensed reference projects (LMU Pitwall, pyLMU) were consulted for behaviour only; no code was copied.
- The vendor licence is still unclarified. That must be resolved before any public distribution of the probe
  binary.

## Witness read (best effort, not atomic)

The game writes without a lock that third parties take part in, so a copy can be torn. Each poll works like this:

1. Read the witness values.
2. Copy the whole data range.
3. Read the witness values again.
4. Repeat up to 5 times if they differ.

The witness values are:

- **Scoring:** `mCurrentET` bits and `mNumVehicles`.
- **Telemetry:** `activeVehicles`, `playerVehicleIdx`, `playerHasVehicle` and the player's `mElapsedTime` bits.

Both pairs must also equal the values inside the copy. Consistency is reported per source, and an inconsistent
source is never written as valid.

Limitation: fields that change without touching a witness can still be torn. An example is another car's telemetry
inside the same physics step.

Scoring and telemetry are associated only by `mID`. Different vehicle counts between the two sources are normal and
are measured (`association` in `health`), not rejected.

## Player, session and laps

**Player.** The player is `driving` only when all of these hold:

- `playerHasVehicle = 1`;
- exactly one scoring vehicle has `mIsPlayer = 1`;
- the telemetry slot `playerVehicleIdx` is within `activeVehicles`;
- telemetry IDs are unique and the telemetry `mID` equals that scoring vehicle's `mID`;
- `mControl = 0`.

The other states are:

- `not_in_control`: the association is correct but someone else is in control (AI, remote, replay);
- `no_vehicle`: spectating or in a menu;
- `no_player`;
- `ambiguous`.

Only `driving` and `not_in_control` carry a player car. The probe never falls back to slot 0 or to any other car.

**Generation and segment.**

- `gen` increases on a session or track change and on a restart (scoring clock moving backwards).
- `seg` increases on every continuity break, such as a scoring-clock gap over 2 s or a reopened mapping.
- These are separate events.

**Laps.** Laps are tracked per vehicle by `mID` and vehicle name, never by slot. A `+1` change of `mTotalLaps`
between consecutive valid frames of one segment produces `lap_completed`.

- It records the raw values: `mLapStartET` before and after, `mLastLapTime` at the transition and after a 1 s settle
  window, `mCountLapFlag`, `mFinishStatus`, sector times, place and pit state.
- Lap completion and time validity are independent: a lap with `mLastLapTime ≤ 0`, `-1` or NaN keeps
  `lap_completed` with `time_valid: false`.
- Derived differences go into `derived` and never replace raw values.

These situations never create a lap:

- `lap_counter_jump` (more than +1);
- `lap_counter_decrease`;
- `lap_counter_gap` (the vehicle was absent for more than 2 s);
- `vehicle_identity_changed` (slot reuse);
- `post_finish_lap_counter` (counter changes after an individual finish).

**Player crossing.** The player's telemetry `mLapNumber` change produces `player_telemetry_lap_change`.

- It contains the last sample before the change and the first sample after it, each with its own `mElapsedTime`,
  fuel, virtual energy and `mLapInvalidated`.
- The offsets to the new `mLapStartET` go under `derived`.
- Nothing is interpolated. The first sample after the line is never labelled as measured at the line.

**Finish states.** The checkered phase (`game_phase_changed` to 8), the individual finish status
(`player_finish_status_changed`) and post-finish telemetry (`post_finish: true`) are recorded separately.

## Capture format `stintara-lmu-native-capture` v1

**Files.**

- A run `<run_id>` writes `<run_id>-NNNN.jsonl.gz`: gzip JSON Lines, rotated after 30 min or 500 MB compressed,
  whichever comes first.
  - The size limit is checked against bytes that have actually reached the file, so a file can exceed it by up to
    one compressor buffer.
- The active file is named `….partial` and is renamed after a clean close.
- Each closed file gets `….meta.json`: SHA-256, sizes, record counts, first and last `seq`, duration.
- `<run_id>.manifest.json` lists all files and the run status:
  - `running` while active; `unclean_abort` if the process died;
  - `complete`;
  - `aborted`, for example low disk or an unexpected exception;
  - `failed`, for a write error or full disk.

**Common record fields.**

- `type` and `seq`, which is global and strictly increasing; gaps mark drops.
- `t_mono`: seconds since probe start.
- `t_utc`.
- `gen` and `seg`.
- Where applicable, `scoring_et` and `telemetry_et`, kept separate.

**Record types.**

| `type` | Content |
|---|---|
| `header` | first record of each file: format, version, probe version, layout fingerprint, data end, config |
| `abi_check` | at mapping open and every 60 s: static errors, mapped region size, game version |
| `generic` | on change: game version and raw `events[16]`. The vendor documents a queue while references treat it as counters, so the semantics are unclear and only raw values are stored. |
| `frame_scoring` | each new scoring tick (about 5 Hz): scoring info plus all vehicles (raw values, `issues`) |
| `frame_rejected` | a source failed structural plausibility (reasons) |
| `frame_telemetry_player` | each new player physics sample, at most at the poll rate (50 Hz): full player telemetry including wheels; tyre values use `tyre_remaining` (LMU `mWear`, 1.0 = new) |
| `frame_telemetry_field` | 1 Hz: compact telemetry of all active vehicles |
| `event` | `kind` = session, continuity, phase, player, lap, crossing or mapping lifecycle events |
| `health` | every 5 s: witness retry and inconsistency rates, rejections, player-state counts, ID association, writer statistics (written bytes, write rate, queue depth, drops) |
| `footer` | last record of each closed file: per-type counts, first and last `seq`, cumulative drops |

**Backpressure.** Producers never block. When the bounded queue (8192 records) is full, records are dropped and
counted per type in `health`, `footer` and the manifest.

**Disk.** Free space is checked every 2 s; below the floor (default 1 GB) the run stops as `aborted`. A write error
stops the run as `failed`, the open file stays `.partial` and later records are counted as drops.

**Privacy.** These values are replaced by per-run keyed pseudonyms (HMAC-SHA256 with an in-memory random key):
- driver and player names;
- Steam IDs;
- server name, IP address and port.

These are never written:
- paths;
- `mPlrFileName`;
- `mVehFilename`;
- `mAppWindow`;
- pointers;
- scoring stream content (only its length and line count).

`verify` runs an automatic privacy scan for forbidden keys, absolute paths, non-loopback IPv4 addresses and
Steam-ID-shaped values.

## Acceptance criteria status

| ID | Criterion | Status |
|---|---|---|
| A1 | No mapping created; read-only open only | Static: code scan test; Windows test with an isolated synthetic mapping proves open-only, release and no handle leak. Runtime on MAPC: UNVERIFIED |
| A2/A3 | Probe overhead and capture rate (targets) | Method: `health.writer.write_rate_bytes_per_s`, CPU per tick. Synthetic estimate about 3 ms per 50 Hz tick and about 85 MB/h for 50 cars. MAPC: UNVERIFIED |
| A4 | ABI/layout | Static check PASS (CI on Linux and Windows); runtime `abi_check` on MAPC: UNVERIFIED |
| A5 | Witness failure rate | Measured continuously (`witness_retry_rate`, per-source inconsistency rates). MAPC: UNVERIFIED |
| A6 | Player identity while actively driving | Synthetic PASS; spectator and transition states reported separately. MAPC: UNVERIFIED |
| A7 | Lap time vs `mLapStartET` delta within 0.05 s (target) | `derived.lap_time_minus_start_delta_s` recorded. MAPC: UNVERIFIED |
| A8 | At least 99 % of field laps detected | Detector synthetic PASS; comparison against Results XML needs a MAPC capture: UNVERIFIED |
| A9 | Invalid or unknown times keep lap completion | Synthetic PASS |
| A10 | Crossing bracket deviation (0.02 s not guaranteed at 50 Hz) | `bracket_s` and derived offsets recorded. MAPC: UNVERIFIED |
| A11 | No artificial laps after an individual finish | Synthetic PASS (`post_finish_lap_counter`); real post-finish movement on MAPC: UNVERIFIED |
| A12 | No false crossings across restarts | Synthetic PASS |
| A13 | Automated privacy check | PASS (`verify`, tests) |

## Design requirements for a later productive agent integration

The probe's privacy gate is a defence in depth for an internal, local, offline diagnostic tool. It is regex-based and
therefore a blocklist; repeated independent reviews kept finding new bypass shapes for free-form vendor text. A
productive agent integration must not inherit that approach as its only protection:

- Free-form vendor text is discarded or pseudonymised by default.
- Semantically defined fields (enums, class identifiers, numeric telemetry) are admitted through an explicit allowlist.
- Privacy must not depend solely on pattern matching of strings.
- Capture verification should validate against a strict schema instead of accumulating special cases.

These are recorded as accepted future architecture improvements and are intentionally not part of NAR-002.
