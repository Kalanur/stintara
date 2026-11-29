# Offline crossing-evidence detector (Issue #94, Phase 1)

**Status: diagnostic tooling only.** It reads private RAW captures offline and reports *evidence*. It computes no start/finish anchor, offers no accepted marker, and is wired into nothing: no agent transport or protocol capability, no server ingest, no database or migration, no public API or UI, and `TrackModel.start_finish_marker()` is unchanged (the Daytona-like regression in `tests/test_trackmap.py` still expects `None`).

## Question it answers

For a recorded Pitwall RAW session: *when does the player's lap counter really rise N → N+1, and which telemetry positions enclose that moment in time?* Nothing more. What the spread of those positions means for a start/finish line is a Phase 2 question that this tool deliberately does not answer.

## Layout

| Module | Role |
| --- | --- |
| `tools/crossing/model.py` | Simulator-independent observations (`ScoringObs`, `TelemetryObs`, `SessionMeta`, `PhaseObs`, `LinkObs`). No provider field names, no driver names. |
| `tools/crossing/detector.py` | Streaming detector over those observations. Bounded memory (telemetry ring buffer, pending list, capped record lists). |
| `tools/crossing/lmu_raw.py` | Separate LMU Pitwall RAW adapter: one line at a time, 32 MiB line ceiling, bulk types (`AllDriversUpdate`, `ElectronicsUpdate`) never parsed, names never copied. |
| `tools/crossing/stats.py` | Percentiles and ground-plane dispersion (radial, longitudinal, lateral). |
| `tools/crossing/cli.py` | Local read-only CLI and versioned JSON report. |

```powershell
python -m tools.crossing data/captures/raw/<capture>.jsonl --output data/reports/<new-name>.json
```

Reports for non-synthetic captures must stay under the ignored `data/` directory and are exclusive-create (same boundary as `tools.replay`). The CLI prints a summary; the JSON carries every transition, wrap, segment and rejection reason.

## Clocks are kept apart

* **Recorder time** (`t` in the capture): transport clock. Only used for gaps, ordering and pairing messages of the same instant.
* **Scoring `session_time`**: only moves on a 5 Hz scoring tick (floor to 0.2 s). Several scoring snapshots per tick are normal; their *positions* are live, their counter/lap-start/lap-distance fields are not. Same tick plus identical tick fields is a repeat; contradicting tick fields are a conflict that blocks any transition spanning them.
* **Telemetry `current_et`**: live, about 16 Hz. This is the clock positions are interpolated on.
* **`lap_start_et`**: the crossing time, on the same scale as the two above. It appears in scoring and in telemetry and the two sources can update at different moments (telemetry before the counter, scoring after it). Both are tracked; the one seen first wins unless they disagree by more than 50 ms (`lap_start_et_conflict`).

## Detection rules

* **Wrap candidate**: player `lap_dist` falls by more than half the track length between two scoring ticks. A wrap without counter increase is reported and never becomes a crossing (formation-lap wraps look like this).
* **Transition**: player counter rises by exactly one between two ticks of the same continuity segment. Decreases and jumps are counted as anomalies and ignored.
* **Crossing time** `T` = the new `lap_start_et`. It must lie within ±0.5 s of the scoring tick interval. A missing update is awaited for 5 s of session time; late updates are used, flagged `lap_start_et_late` and reported (not dropped).
* **Position**: linear interpolation of the telemetry position at `T` between the two samples that enclose it, or the sample itself on an exact timestamp. Never extrapolated. Rejected when there is no enclosing sample, when the bracket is wider than 0.5 s, when recorder and ET deltas disagree, when the step implies an implausible speed, or when two contradictory samples share a timestamp.
* **Context filters** (reason is recorded, the transition stays in the report): pit activity, phase other than green/full-course-yellow (unknown phase is not green), `lap_dist` not near the line, speed below 10 m/s, scoring/telemetry clock offset above 0.5 s, repeated lap transition (within the segment), vehicle binding inconsistent or ambiguous, no neighbour evidence for an exact hit. Optional: `pit_cooldown_s` (off).
* **Reference criterion, not a filter:** a positive `last_lap_time` on the counter tick is flagged per crossing and reported as its own population.
* **Same-tick conflicts:** if scoring snapshots of one tick contradict each other in a tick field (counter, lap start, lap distance, last lap time, pit flag or player), every open transition resting on that tick is voided with `scoring_conflict_same_time`. Later repeats of the original snapshot cannot undo this. A transition is held until a later scoring tick has been seen (the counter's own tick is then closed), so a contradiction that arrives after all metadata and samples are present still rejects it; if no later tick arrives within the metadata wait it is rejected as `scoring_tick_not_closed`.
* **Contradicting event time:** a source that reports a `lap_start_et` outside the tick interval or differing from the other source by more than 50 ms rejects the transition (`lap_start_et_conflict`); a missing source is not a conflict, and a late but agreeing value is used.
* **Exact hits** are checked against their previous and next samples (clock and speed plausibility). A jump rejects; no usable neighbour at all rejects (`no_neighbour_evidence`); one-sided evidence is accepted but marked `continuity_checked: one_side`. A neighbour marked by contradicting telemetry (same time, other place) is `poisoned`: it confirms neither continuity nor direction, and an exact hit whose neighbours are all poisoned or missing is rejected. Evidence is also not final while a contradicting twin can still arrive: every telemetry sample a decision relies on (the enclosing samples, or the exact hit and its next neighbour) must be *closed* first, i.e. a newer telemetry sample exists or the recorder has moved on by `settle_s`. This bounded finalisation window replaces any after-the-fact withdrawal, so a late twin never leaves a candidate, a statistic or a seemingly confirmed continuity behind.
* **Continuity segments** end on: recorder gap > 5 s, recorder/scoring/telemetry time going backwards, game disconnect, layout key change, session kind change, player absent or changed. Open transitions fail with `segment_break_before_resolution`. These segments are **derived diagnostics**, not connection epochs.

## Provenance (what is deliberately *not* claimed)

The Codex review found two P1 risks. They are modelled as separate dimensions and are never converted into trust:

1. **Vehicle binding.** `TelemetryUpdate` has no vehicle id and Pitwall may fall back to another telemetry car. The only evidence available offline is positional: scoring snapshots and telemetry samples stamped with the same recorder instant are compared (the player's scoring position equals its telemetry position; both may stem from one underlying source, so this is a consistency check and **not independent proof**). Result per crossing: `position_consistent`, `position_inconsistent`, `ambiguous_multiple_vehicles` (another car within 1 m) or `not_comparable`. Inconsistent and ambiguous exclude the crossing from the filtered population. Even *consistent* only means "same place at the same instant"; report status stays `unverified_position_correlation_only`.
2. **Layout identity.** The track key (name + rounded length from `SessionInfo`) does not prove a layout. A change of the key is a continuity break; an unchanged key is reported as `unverified_track_key_only`.
3. **Source identity.** A RAW file carries no authenticated source and no `source_epoch`. The report states `source_epoch: null`, `unknown_not_recorded_in_history`, `authentication: none_offline_file` and `segments_are_connection_epochs: false`.

## Memory bounds and statistics

Counts (n, min, max, sum, every counter) are exact running values. Distributions and dispersion use deterministic reservoir samples (`sample_size` 1024 values, `max_points` 20000 points by default); reports state `sample_size`, `population_n` and `sample_exact`. Retained crossing and wrap records are the first `max_records`, the rest are counted (`records_omitted`). Duplicate lap-transition detection is exact within a continuity segment and its last `seen_window` laps only. Layout and player inventories are capped and count their overflow. The effective configuration (`config`, `crossing-config-v1`) and the quantile methods are part of every report. Per-source freshness (longest silence of scoring and of telemetry, limit exceedances) is reported apart from global recorder continuity; a source silent longer than `source_gap_s` ends the segment. Both sources are checked on every incoming message, so a permanently lost source is noticed while others keep arriving and at the end of the file (`lost_at_end`, `silence_at_end_s`); one silence is counted once, not again when the source resumes. The recorder time of RAW lines that carry no observation (bulk types such as `AllDriversUpdate`/`ElectronicsUpdate`, unknown types, unusable known types) is forwarded as a payload-free `ClockObs`, read from the line prefix without parsing the payload, so the end-of-file check uses the true last recorder time. The fast path trusts only the recorder's canonical line prefix with a strict JSON number; any other shape takes the full parse (and is counted as invalid if it fails). Clock events also re-evaluate open finalisation windows and the end of file decides every window the last recorder time has closed.

## Report (`crossing-evidence-diagnostic-v1`, wrapped as `crossing-evidence-report-v1`)

`counts` (wrap candidates, with/without counter increase, counter increases, anomalies, diagnostic candidates, distinct candidate lap crossings, late updates by arrival order and by measurable delay), `input` (message and duplicate/conflict/regression counters), `rejections` (first reason and any reason), `interval` (width of the interpolated time intervals, distance travelled inside them, lateness), `dispersion` (unfiltered and filtered: radial, longitudinal, lateral and direction spread), `clock_alignment`, `provenance`, `segments`, `wraps`, `crossings`. Fixed fields: `evidence_class: diagnostic_only`, `anchor.computed: false`, `anchor.production_accepted: false`. Crossing statuses are only `diagnostic_candidate` and `diagnostic_rejected`.

Dispersion is spread about the sample's own median centre and mean direction of travel. It is not an error bound for a line: the longitudinal part reflects timing precision, the lateral part mostly the racing line the driver took.

## Tests

`tests/test_crossing_detector.py`, `tests/test_crossing_lmu_raw.py` and `tests/test_crossing_review_fixes.py` `tests/test_crossing_final_round.py` and `tests/test_crossing_closing_round.py` (review regressions incl. mutation checks) are wholly synthetic (generated in `tests/crossing_synthetic.py`); no private capture data is committed or derived. They cover wraps without counter increase, N → N+1, duplicates, contradicting same-time samples, late metadata, exact hits, missing enclosing samples, backward time, gaps and reconnects, ambiguous player/vehicle, layout change, pits and formation, bounded memory and the CLI boundary.

## Private Daytona acceptance (local, aggregate numbers only)

Both private RAW captures were evaluated locally with the final code (`python -m tools.crossing ...`, reports kept under the ignored `data/` directory). Raw files, per-lap positions and driver data are not committed.

### Championship capture

Two populations are reported side by side and never swapped silently:

* **Broad diagnostic population**: every transition that survives the filters below (41).
* **Reference-comparable population**: those candidates that also have a **positive `last_lap_time` on the counter tick** (38). The provider reports `-1` for laps without a valid time (out-laps, laps spoilt by pit visits). The adapter reads the field reliably, so it is reported as a flag and a separate dispersion block; it does **not** change which transitions are candidates.

| Quantity | Reference | Broad (41) | Reference-comparable (38) |
| --- | --- | --- | --- |
| Wrap candidates / with increase / without | 43 / 42 / 1 | 46 / 45 / 1 | |
| Counter increases | 42 + 3 pit | 45 (the same 3 rejected as `pit_context`) | |
| Radial median | 0.990 m | 1.006 m | 0.990 m |
| Radial p90, **nearest rank** (`sorted[ceil(0.9 n) - 1]`) | 4.245 m | 4.266 m | **4.245 m** |
| Radial p90, linear interpolation (`q (n - 1)`) | | 4.266 m | 2.842 m |
| Radial max | 4.815 m | 4.836 m | 4.815 m |
| Longitudinal max (absolute) | n/a | 0.068 m | 0.064 m |

Findings from the independent event comparison, confirmed on the final code:

* The three extra wraps (46 versus 43) are the known pit-context events; they are rejected as `pit_context`. One of them also fails `lap_dist_not_near_line` and the continuity check (`bracket_position_jump`); the car is in the pit lane. One further transition is rejected as `phase_session_over`.
* 41 versus 38 is explained by the missing positive-last-lap-time criterion. All 38 reference events are in the 41; their positions are identical. The reference-comparable block reproduces the reference n, median, p90 and max exactly once the p90 uses the nearest-rank method.
* **The p90 difference between 4.245 m and 2.842 m is only the quantile method** (nearest rank versus linear interpolation, n = 38 for both). Both are now reported (`p90`, `p90_nearest_rank`) with the denominator, and the report states the method.
* **`pit_cooldown_s` does not explain the difference.** A 120 s cooldown also yields 38 events, but only 36 coincide with the reference population. It is an optional configuration (off by default) and is not part of the reference comparison.
* **Late `lap_start_et`:** there are two notions. *Arrival order*: the telemetry `lap_start_et` was processed after the scoring counter message (10 transitions, all telemetry, both messages carrying the same recorder timestamp). *Measurable delay*: the value arrived at a later recorder time than the counter message (0 transitions here). The ten flags therefore describe message order at one recorder instant, not ten measurable delays. The value is used in all cases; the scoring `lap_start_et` accompanied the counter every time.

| Further quantity | Value |
| --- | --- |
| Interpolation interval (41 candidates) | median 0.070 s, p90 0.090 s, max 0.120 s (at most 9.0 m travelled inside an interval) |
| Longitudinal / lateral, broad | longitudinal median 0.013 m, p90 0.045 m, max 0.068 m; lateral median 1.006 m, p90 4.266 m, max 4.836 m |
| Vehicle correlation | 44 of 44 resolved transitions `position_consistent`, none ambiguous or inconsistent (a consistency check between possibly non-independent sources) |
| Source freshness | longest silence: scoring 0.8 s, telemetry 0.9 s, recorder 0.8 s |

The longitudinal spread is at most 7 cm, so the crossing *time* given by `lap_start_et` is consistent; the lateral spread (about 1 m typical, up to 4.8 m) is mostly the line the driver took across the strip and is not a measurement-error figure.

Continuity: five derived diagnostic segments, split by two backward telemetry-clock jumps and two session-kind changes; no recorder gap, no layout change, one track key. All counter increases fall into the two segments with race running.

### Open-practice capture

9 counter increases, 7 wrap candidates (all with increase), 2 rejected as `pit_context` (the same pit-lane signature as above), 7 diagnostic candidates (`position_consistent`; only 2 have a positive last lap time), radial median 1.347 m, p90 1.937 m (linear; nearest rank is identical at n = 7), max 2.371 m, interval at most 0.09 s, 3 telemetry `lap_start_et` after the counter message by arrival order and none measurably delayed. Three derived segments (one recorder gap, one session-kind change). A sample of 7 is too small for any conclusion about spread.

### Validated versus diagnostic

*Validated against the data (as observation, not as a claim about the track):* counter transitions are separable from `lap_dist` wraps; scoring ticks at 5 Hz while telemetry is live; the scoring `lap_start_et` accompanies the counter in every case seen and telemetry sometimes follows it later; telemetry and the scoring player position are identical at the same recorder instant in every comparison (44 of 44).

*Diagnostic only, nothing accepted:* every crossing position and every dispersion figure; the vehicle binding (positional agreement is not a vehicle id); layout identity (track name and length only); source continuity (derived segments, `source_epoch` unknown).

### Open provenance and layout risks

1. Telemetry has no vehicle id. In these captures the player's telemetry coincides with the scoring player's position, but a different telemetry vehicle would only be detected when it moves differently from the player; a replay from a spectator or a driver swap with identical positions could not be told apart.
2. The Daytona track key is a name plus a length. A different Daytona layout with the same name and length would not be detected. No layout version or checksum exists in the wire data.
3. Historical captures carry no `source_epoch`; segments here are not connection epochs and cannot be mapped to agent connections.
4. Only one driver's car on one layout in one simulator version was observed.
5. The race-end crossing after `session_over` and pit-lane counter increases show the counter also moves for non-line reasons; the filters are tuned on 45 + 9 events.

### Prerequisites before Phase 2

* Agent/transport must provide an authenticated source identity and a `source_epoch`, plus the vehicle id the telemetry belongs to, so binding is a fact and not an inference.
* A layout identity stronger than name + length (or an explicit statement that it is out of scope), including how a layout change within one session is signalled.
* A decision which physical quantity defines the marker (crossing point on the racing line, or a line fitted across laps) and how lateral line variation is treated; in this sample the time component agrees to within 7 cm along the direction of travel, while the lateral component is not an error figure.
* Captures from more than one driver/car and at least one more circuit to see that the filter set generalises, with synthetic regression cases derived for each new failure.
* An independent review of this PR and of the pre-filters behind the reference numbers.
* The existing `start_finish_marker()` behaviour (still `None` for a Daytona-like arc contradiction) must stay unchanged until those are met.
