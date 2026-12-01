# Resource Strategy V0.1

The Engineer page provides a read-only, experimental **next-stop** resource plan.
It is not a multi-stint optimizer or an optimal pit-window recommendation.
References: #22 (spectator milestone), #9 (finished participants), #8 (field validation).
These issues remain open.

## Domain and API

`app/resource_strategy.py` contains provider-independent resource math. Resources
have a kind, current amount, capacity, consumption per lap, range, units,
sample count, freshness and availability. Energy has a distinct `EnergyKind`:
`NONE`, `VIRTUAL_ENERGY`, `HYBRID`, `ERS`. These are not interchangeable systems.
`PitServiceMode` supports `TARGET_LEVEL`, `ADD_AMOUNT`, `FIXED`, `UNSUPPORTED`;
service capability does not alter resource consumption/range formulas.
Only LMU mapping is implemented, in `app/lmu_resources.py`.

`GET /api/sessions/{session_id}/participants/{participant_id}/strategy`
accepts an optional integer `planned_stop_lap`. It validates UUID membership and
uses a read-only repeatable-read transaction for session, lap and sample reads.
Runtime scoring supplies fresh completed laps and the session clock. It returns:

- `status`, `simulator_provider`, `completed_laps`, `finish_projection`;
- `resources`, `reserve_laps`, `limiting_resource`, `effective_range_laps`;
- `latest_safe_stop_lap`, `planned_stop_lap`, `plan_source`, `planned_stop_safe`;
- `shortfall`, `reserve_shortfall`, `possible_shortfall`, `finish_certain`, `at_pit`, `next_stint_requirements`, `additional_stop_required`;
- optional `provider_pit_settings` and independent Fuel diagnostics.

The existing Fuel endpoint and Fuel Foundation are unchanged. Fuel uses Stintara
persisted checkpoint transitions, last five valid samples, minimum three, median.
Provider fuel averages/range remain diagnostics only. Current fuel comes from the
latest strategy sample; freshness is 0–15 seconds. Historical numbers may remain
visible, but stale samples do not enable planning. Ended/stale sessions, missing
fresh participant scoring and nonzero finish codes (including unknown codes)
receive no active pit recommendation. FIN, DNF and DSQ remain provider states.

## Finish range and stop statuses (STR-001, #97)

Status: implemented and covered by synthetic tests (`tests/test_strategy_finish.py`, API and UI regressions);
**not yet validated against a live race**. The motivating evidence is an offline reconstruction of one timed
race (see #97); no live Strategy screenshots exist.

**Finish projection is a range.** A car finishes at its first line crossing after the *leader* took the flag, and
the leader takes it at its first crossing after the clock expired. Neither the car's position in time within its lap
nor the leader's flag time is observed, so `finish_projection` returns, for a timed race:

**These are pace-based estimates, not guaranteed bounds on the actual finish.** They assume the recent median lap
pace remains representative; traffic, incidents, pace changes and unknown leader flag timing can shift the real
finish outside this range. The API names `finish_lap_min`, `finish_lap_max` and `finish_certain` describe only the
modeled scenarios; `finish_certain` is **not** a guarantee that the car will finish without stopping.

- `finish_lap_min = completed + max(1, ceil(remaining / pace))`: the earliest estimated finish at the current median pace, not a strict lower bound if pace changes;
- `finish_lap = finish_lap_min + 1`: the established conservative planning bound (the previous single value);
- `finish_lap_max = finish_lap_min + 2` (`+ 1` once the clock expired): the conservative upper scenario within this pace model. Only `finish_certain`
  relies on it. An expired clock alone never collapses the range, because a car may still cross before the leader.

A lap-limited race is exact (all three equal). The earlier projection reported only `finish_lap`.

**Lap position is used for distance only.** With a trusted share of the current lap already driven
(`lap_dist / track_length_m` of a fresh observation of this car, not in the pits, plausible value only; reported as
`lap_phase_known`), the planner measures distances from the car's position: finish distance, latest safe stop and
the arrival amounts at the stop. It is **not** used to shift the crossing count, because distance is not elapsed time
on a circuit with varying speed. Unknown position counts as 0 (the car just crossed the line), which is conservative.

**Three outcomes instead of two.** `r` is the fixed 1.0 lap reserve; `d` the range of the limiting resource.

| Status | Condition | Instruction |
| --- | --- | --- |
| `no_stop_required` | `d >= needed(finish_lap) + r` | none |
| `finish_reachable_low_reserve` | `needed(finish_lap_min) <= d < needed(finish_lap) + r` | **none**; `finish_certain` is true only when `d` reaches even `finish_lap_max`; `reserve_shortfall` / `possible_shortfall` list the resources and laps |
| `stop_required` / `box_this_lap` | `d < needed(finish_lap_min)` and a stop before the earliest finish helps | stop, with pit settings |
| `finish_shortfall` | `d < needed(finish_lap_min)` and the stop would fall on or after the earliest possible final lap | warning only; no stop lap, no pit settings, shortfall without reserve (`includes_reserve: false`) |

Fuel and VE are judged independently (`d` is the minimum of both). A manual `planned_stop_lap` keeps its
previous behaviour. The reserve is unchanged and not configurable (a configurable reserve is a possible follow-up;
it must never hide a real shortfall). A green `no_stop_required` covers the modeled conservative finish bound plus reserve at the current estimated
pace. It does not guarantee that the real race will end within the predicted lap range. The page shows the range as `finish_lap_min`–`finish_lap_max` and names the latest possible lap in its warnings.

**Known limit.** Because the position in time is unknown, the earliest finish dips by one lap late in a lap and
status can alternate between the advisory and the stop statuses when the range is within about one lap of the
finish distance. A car with about a lap of spare range never sees an urgent status (regression-tested); a car that is
genuinely short is still warned, though the warning can flicker in that one-lap band. Observed crossing times would remove
this and are a possible follow-up.

**Pre-race planning is unchanged.** `prerace.py` keeps its extra flag lap, 2 % pace margin and reserve for the *start
load*: there is no position, pace or consumption yet, and too little at the start cannot be repaired by a stop
decision later. The conservative bound belongs there; it is pinned by a test.

## Energy transport and persistence

The LMU adapter maps scoring `virtual_energy` to `energy_current_fraction` and
telemetry `ve_available`/`ve_history` to `energy_available`, `energy_kind` and
`energy_history`. Finite numbers in [0,1] are accepted; bools, strings, nonfinite
and out-of-range levels become unknown in the adapter and are rejected by the
server contract if sent directly. Capability is tri-state; zero VE never implies
fuel-only. Older agents omit the optional fields and therefore yield unknown
Energy capability, not a complete fuel-only recommendation.

The inspected [Pitwall contract at a171b80](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/protocol/messages.rs)
defines oldest-to-newest lap levels with the **last entry as current level**.
The adapter excludes this evolving last entry before computing lap consumption,
retains at most 512 completed checkpoints, and preserves invalid entries as null
to prevent bridging across missing evidence. Positive decreases count; increases
(refill/reset), equal values and invalid adjacent endpoints do not. Use the last
five valid transitions, minimum three, median. They are not called clean laps.

The inspected upstream implementation derives `ve_available` heuristically from
positive virtual energy or battery charge. Stintara follows the explicit signal
but cannot independently prove vehicle capability. This remains a provider
limitation, particularly at zero/depleted readings. No vehicle-name/class inference
or ElectronicsUpdate support is added.

**Observed in real captures (2026-11-01 championship, inspector reports).**
`TelemetryUpdate.ve_history` was null in every record while `ve_available` was true.
Scoring `virtual_energy` for the player vehicle was valid and, at lap rollovers, matched
`ElectronicsUpdate.virtual_energy` within about 0.0003 (for example 0.1670 → 0.1330 →
0.0986 on consecutive laps). The provider history is therefore treated only as a fallback.

**Lap-checkpoint VE consumption (primary source).** Each persisted lap checkpoint stores
`laps.energy_remaining_fraction`: the scoring VE of that vehicle at the moment the lap
snapshot is stored, or NULL when scoring is older than 5 seconds or the value is not a
finite number in [0,1]. Consumption uses the same exclusions as fuel: consecutive laps,
unchanged pit-stop count, no pit context on either checkpoint and a strictly positive
decrease; last five transitions, minimum three, median. The checkpoint is taken when the
snapshot arrives, not at the start/finish line, so it carries the same small timing
offset as fuel checkpoints. Existing rows keep NULL and simply yield "collecting".
If checkpoints are insufficient the older `energy_history` estimate is used when present.
`diagnostics.energy` reports the source (`lap_checkpoints`, `provider_history` or null).

**Resource data states.** Every resource carries `state`: `no_current_value` (unknown or
invalid level), `stale` (strategy sample older than 15 s), `collecting` (live value, fewer
than three valid transitions) or `ready`. The Engineer page shows live VE whenever it is
fresh, labels unknown values `UNKNOWN`, marks consumption as unknown while collecting and
shows no range, VE target, Fuel Ratio or pit recommendation until every resource required by
the capability is ready. A VE-capable car never falls back to a fuel-only recommendation.

Four nullable columns are added idempotently to existing `strategy_samples` (and one, `laps.energy_remaining_fraction`, to `laps`):
`energy_current_fraction` (double precision), `energy_available` (boolean),
`energy_kind` (text), `energy_history` (JSONB). Each accepted 1 Hz sample stores
the same observer's current player scoring level plus normalized telemetry
history/capability. No new table, identity model or history repair is introduced.
Existing rows remain unknown. Repeated history is stored with each sample;
this bounded implementation favors simplicity over history deduplication.
The transport remains `stintara-agent-v1` with additive optional fields.
Deploy the updated server schema before using the rebuilt agent; back up databases
before schema updates. No deployment is performed by this development change.

## Formulas and semantics

All internal Energy quantities/consumption are **fractions**, not percent points.
Display conversion is `fraction × 100`; `.106` consumption is `10.6 % VE/lap`.

- Each usable resource range = current / consumption.
- Effective range = minimum required resource range. A range difference <=0.1 lap
  adds a BALANCED presentation hint; the exact minimum still governs safety.
- Reserve = **1.0 lap**, explicit for every required resource.
- Exact lap race: finish lap = configured lap count. Positive configured duration
  takes precedence if both duration and lap count are supplied.
- Timed race: exclude persisted rows explicitly marked `in_pits == true`, then take
  the median of up to five recent positive finite completed lap times,
  minimum three. Remaining seconds = max(0, duration − elapsed). Finish estimate =
  completed laps + ceil(remaining seconds / pace) + 1. It is labelled projected,
  never official remaining laps; without pace/fresh clock it is unavailable. No additional
  inlaps/outlaps are guessed. Provider pit-context timing is incomplete and requires
  real LMU field validation.
- Latest resource-safe boundary = completed + floor(effective range − reserve).
  An immediate boundary displays BOX THIS LAP; its projection uses the end of the
  current running lap (completed + 1). No stop is recommended at/after finish.
- Manual plan: pit at the **end of lap N**, integer later than completed and before
  finish. Projected resource at pit = current − (N − completed) × consumption.
  Negative values are retained. Shortfall laps include the 1-lap reserve.
- Post-stop requirement = (finish lap − N + reserve) × consumption.
  Requirements exceeding capacity flag an additional stop, not a feasible one-stop plan.

LMU uses `TARGET_LEVEL`. For confirmed fuel-only vehicles the instruction is
`SET FUEL TO` the required post-stop litres. For VE-enabled vehicles:

- Measured Fuel Ratio = fuel L/lap / (Energy fraction/lap × 100), in **L / 1% VE**.
- Recommended ratio rounds upward to 0.01; no hidden percentage safety factor.
- VE target = ceil(required fraction × 100), at most 100%. A requirement above
  100% explicitly reports ADDITIONAL STOP REQUIRED.
- Setting-derived Fuel Target (`resulting_fuel_target_l`) = VE target percent × recommended ratio. For example,
  51 × 0.86 = 43.86 L. Above tank capacity is explicitly infeasible, not silently clamped.
- Expected added fuel = max(0, resulting target − projected fuel at pit), secondary
  information only. It is not the LMU pit-menu input.
- Projected Fuel Out (`projected_fuel_out_l`) = max(projected fuel at pit, fuel target),
  equivalently arrival fuel + expected added. LMU is not assumed to remove excess fuel.
  This applies both to VE setting-derived targets and fuel-only `fuel_target_l`.
  For example, arrival 51.6 L and target 43.0 L gives 0.0 L added and 51.6 L out.
  Output is null when capacity is unknown/exceeded or projected arrival fuel is negative;
  capacity feasibility checks the projected output as well as the target. Targets remain
  visible separately, including explicitly infeasible settings.

Only binary floating-point noise within 1e-10 of a setting increment boundary is
removed before upward rounding. Unknown tank capacity is labelled unverified.
The UI never claims a known current in-game Fuel Ratio or writes settings to LMU.

## Local Engineer controls and validation

Plans use `stintara:strategy:v1:<session UUID>:<participant UUID>` in localStorage.
Apply validates integer input; AUTO removes the override. Focus changes restore
the correct local plan. The server persists nothing from these GET parameters.
Existing refresh scheduling and late-response guards are reused; no new polling
loop is introduced. Diagnostics stay collapsed by default.

`node tools/engineer_demo.cjs --json` supplies a wholly synthetic 40-car fixture.
With optional local Playwright, `node tools/engineer_demo.cjs --screenshot --browser msedge`
renders the actual template at 1920×1080 and 900×900 into ignored
`build/engineer-resource-strategy-1920.png` and `build/engineer-resource-strategy-900.png`.
The fixture mocks API responses; it is not an end-to-end ingestion replay.

Remaining uncertainties: lap-checkpoint VE consumption is verified only against synthetic tests and capture reports, not yet in a live container run; real LMU VE-history timing and capability signals require
field validation; current in-game Fuel Ratio is unavailable through this WebSocket
path; timed finish is a conservative estimate without within-lap progress; other
simulator mappings remain future work. Tyre/weather/traffic strategy, automation,
Race Control, full ElectronicsUpdate and multi-stint optimization remain outside scope.
