# Stintara architecture

## Status and purpose

This document records the agreed architecture for Stintara, a simulator-independent live-timing, telemetry and race-intelligence platform. These decisions guide development; they do not imply that every capability is already implemented. See the V0.1 limits below and [README.md](../README.md) for current operation and setup.

## Providers and boundaries

- Initial simulator: Le Mans Ultimate (LMU), with RaceControl as the intended official identity and race source where stable identifiers are available. Full RaceControl integration is planned.
- Planned providers: iRacing, Assetto Corsa Competizione (ACC), RaceRoom and later other simulators.
- Use a modular monolith. The server and PostgreSQL are initially the only central containers.
- Keep the backend domain model simulator-independent. Provider-specific protocols and fields belong in adapters.
- LMU Pitwall is an initial data source, not a dependency of the domain model. It must work unmodified.
- The local Stintara Agent is replaceable and handles local ingestion and transport, not domain matching or database logic.
- Introduce microservices only when a measured need justifies them.

## Driver identity

- All internal persistent entity IDs use UUIDv7.
- A stable external identity is the pair `(provider, external_id)`, enforced by `UNIQUE(provider, external_id)` in `driver_identities`.
- A driver may own multiple provider identities. Simulator identifiers and identity-provider namespaces must not be conflated: LMU data does not by itself establish a RaceControl identity.
- Display names and handles are presentation data, never identities. Never merge drivers because names are equal or similar.
- `drivers` holds the global internal driver identity; `driver_identities` maps stable provider identities to it.
- `session_participants` describes a participation, including an optional `driver_id`, provider identity if known, local vehicle/session identifier, historical display name, team and vehicle.
- Unresolved participants are valid. Leave `driver_id` unset when a stable association is unavailable; do not invent a global identity from a name or local vehicle ID.
- Preserve the display name at the time of participation even if a driver's current name changes.

## Event, race, session and observation

Keep four concepts separate:

| Concept | Meaning |
| --- | --- |
| Event | The scheduled or logical event, potentially containing multiple splits. |
| Race | One concrete race/split. Each split is a separate race. |
| Session | A practice, qualifying or race session associated with that race where known. |
| Observation | One agent's data stream contributing to a session. |

Prefer official provider event, race and session IDs, scoped by provider. An event ID alone must not collapse separate splits into one race.

Observations from multiple agents identified as belonging to the same official race/session must converge on the same central objects. A new connection is not automatically a new race. Track, time, names or local vehicle IDs alone do not establish shared official race identity. Private/offline sessions do not require perfect global external identity.

Short connection interruptions should preserve the session. Race completion or a sufficiently long disconnect should close it and remove the driver from live listings. V0.1 hides a driver after 15 seconds without scoring from their own observation. It ends stale observations after 120 seconds (configurable via `SESSION_TIMEOUT_SECONDS`, minimum 15); cleanup runs every 5 seconds. A session closes only when no active observations remain.

## LMU telemetry pipeline

```text
LMU -> unmodified LMU Pitwall Bridge -> local Stintara Agent
    -> Stintara Server -> PostgreSQL -> live website
```

The agent connects to the localhost Pitwall WebSocket, initially `ws://127.0.0.1:9000` (the current agent requests `?format=json`). It establishes an outbound connection to the Stintara Server. No incoming port forwarding to the gaming PC is required.

- `ConnectionStatus`: track game connectivity, telemetry validity and version information.
- `SessionInfo`: track, track length, session duration/laps and available weather/temperature context.
- `ScoringUpdate`: live standings at approximately 2-5 Hz; not every update needs permanent storage.
- `AllDriversUpdate`: persist completed-lap snapshots, including timing and available strategy/vehicle data.
- `TelemetryUpdate`: initially persist strategy telemetry for the connected Stintara driver at 1 Hz, including fuel, consumption, estimated remaining laps, speed, RPM, gear, engine temperatures and available tyre data.

LMU `mWear` means tyre remaining: `1.0 = new`, `0.0 = destroyed`. Use names such as `tyre_remaining_fl`, `tyre_remaining_fr`, `tyre_remaining_rl` and `tyre_remaining_rr`. Any derived wear-used value must be explicitly labelled.

## Persistence

PostgreSQL is the central structured database. Core models are `drivers`, `driver_identities`, `events`, `races`, `sessions`, `session_participants`, `laps`, `strategy_samples`, agents and their observations. Use foreign keys, uniqueness constraints and indexes consistent with the identity and session rules.

V0.1 persists completed laps and 1 Hz strategy samples. The server enforces sampling, including after reconnects. Current scoring is held in memory at 2-5 Hz and checkpointed at most once per second; it is not stored as a scoring history. Run one server worker for V0.1. Lap snapshot inserts are idempotent and do not overwrite live standings. Wheel temperatures (inner/mid/outer), pressures, brake temperatures and available lap damage are retained. High-frequency raw telemetry is deferred; later storage may use Parquet/Zstandard separately from the structured database.

## Deployment

The primary target is the Unraid host.

| Component | Decision |
| --- | --- |
| Stintara server | Central `stintara-server` role; GHCR image `ghcr.io/kalanur/stintara:latest`. The existing Unraid template names the container `stintara`. |
| Server port | `8080:8080`. |
| Server appdata | `/mnt/user/appdata/stintara/server` mounted at `/data`. |
| Database | PostgreSQL 17; templates use the official `postgres:17` image. |
| Database appdata | `/mnt/user/appdata/stintara/postgres` mounted at `/var/lib/postgresql/data`. |
| Network | Custom Docker network `stintara`, shared by server and PostgreSQL. |
| Database exposure | Do not publish PostgreSQL port 5432 publicly or to the LAN. |
| Distribution | GHCR, built for `linux/amd64` through GitHub Actions. |

The standard application network contains only the Stintara server and PostgreSQL. PostgreSQL remains isolated on `stintara`, without a published host port. "Internal application network" describes this boundary, not a requirement to use Docker's `internal: true` setting.

The application server may additionally join an existing operator-managed `<reverse-proxy-network>`. The proxy and database should not share a network unless a specific technical need requires a reviewed exception. The standard templates and Compose configuration do not attach the proxy to `stintara` or PostgreSQL to the proxy network. Proxy infrastructure belongs to deployment/operator configuration, never to the domain model. Stintara neither creates the optional network nor requires a proxy to run.

Keep the default host mapping `8080:8080` for V0.1 diagnostics and standalone access. Operators may remove that mapping in a verified proxy-only installation. Optional network attachment is an operator step; do not embed a non-idempotent connect command in public Unraid Post Arguments. Private names, addresses, credentials and installation-specific paths belong outside the public repository; `deploy/local/` is ignored for optional local notes/overrides.

Maintain `unraid/stintara.xml` and `unraid/stintara-postgres.xml`. Docker Compose supports local development; preserve Unraid compatibility when changing deployment.

Support `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER` and `POSTGRES_PASSWORD`, with an optional `DATABASE_URL` override. Agent authentication uses `BOOTSTRAP_AGENT_TOKEN`; the deployment timezone is `Europe/Berlin`. Never commit real passwords or tokens, and do not ship usable default secrets.

Container promotion follows feature branch -> PR to `dev` -> CI -> `:dev` -> operator integration test -> PR to `main` -> CI -> `:latest`. Publication uses `GITHUB_TOKEN` with `packages: write` after the complete test job succeeds. Only `dev` can publish `:dev`; only `main`, while it is the default branch, can publish `:latest`. Version tags publish SemVer/SHA references without moving either channel. Pull requests build without publication; feature pushes only test. Manual dispatch follows the same ref restrictions.

Development and stable/production deployments must use separate persistent databases and application data. Test migrations in Dev before promotion. The standard Unraid template remains on `:latest`; an operator can duplicate it locally for `:dev` with isolated data. These are workflow/deployment rules, not confirmation that a Dev branch or deployed integration environment exists.

## V0.1 scope and current limits

V0.1 targets a small end-to-end LMU prototype: live-driver listing, a driver live page with standings and strategy data, persisted lap snapshots and strategy samples.

The local prototype already contains server, agent, schema, live pages, Docker configuration, Unraid templates and a GHCR workflow. The operator subsequently reported a successful baseline LMU-to-live-UI smoke test on a container host; see VALIDATION.md. That result does not validate later revisions automatically.

Known limits of that implementation:

- Official RaceControl event/race/split matching is modeled but not implemented. Conservative LMU cross-agent convergence is implemented below, pending real implementation-specific field validation.
- Reconnect matching reuses a still-active observation for the same authenticated agent, simulator, track and session type, provided the session clock has not moved backwards by more than 2 seconds. These are conservative local heuristics, not official race identity. New same-track/type sessions without an observed clock reset or disconnect remain ambiguous.
- Explicit game disconnects end the agent observation. Track/type changes or session clock resets start a separate session. Timeout cleanup also works after a server restart. Other active observations keep a shared session open. A trusted internal association function supports multiple agents; the bounded LMU convergence matcher below can now select that association.
- Browser pages poll REST endpoints; browser WebSocket fan-out is deferred.
- The schema is a prototype without Alembic-managed migrations. Startup applies additive schema changes and transactionally converts legacy numeric strategy-sample IDs to UUIDv7. Back up an existing database first; no telemetry rows are intentionally discarded.
- Automated unit, PostgreSQL integration, simulated WebSocket end-to-end and frontend rendering tests are present. See [VALIDATION.md](VALIDATION.md) for verified results and remaining deployment checks. Identity/session matching changes require tests under [AGENTS.md](../AGENTS.md).

Deferred work includes full RaceControl integration, iRacing/ACC/RaceRoom adapters, Results XML reconciliation, historical views, accounts/login, team features, rivals, remote engineer controls, OBS widgets, AI analysis and raw telemetry storage. Redis and microservices are not part of V0.1.

## Adapter protocol reference

The LMU adapter was checked against [Swizzjack/lmu-pitwall, commit a171b80](https://github.com/Swizzjack/lmu-pitwall/tree/a171b80a7c8c1e02a9d029e32fd717c834d26e71), particularly `bridge/src/protocol/messages.rs`, `main.rs`, `lap_tracker.rs` and `websocket/server.rs`.

The bridge supports `?format=json`, sends an initial lap snapshot before regular scoring, forwards native `mWear` unchanged and supplies cumulative S1+S2 for sector 2. The agent normalizes tyre naming, individual sector times, missing telemetry and non-finite values before forwarding. The server validates a provider-neutral transport contract. No Pitwall code is modified or imported into Stintara.

## Agent distribution and operator provisioning

V0.1 tester distribution uses the existing Python agent packaged as an unsigned Windows Onefile console executable. Startup resolves immutable config from environment overrides, then private JSON beside the executable, with a default only for local Pitwall. No secrets or production endpoints are embedded in the public artifact. Explicit config paths are supported; the PyInstaller extraction directory is never the operator-config location.

Operator provisioning is an internal `python -m app.provision_agent` CLI, not an HTTP API. A transaction reuses an explicitly supplied driver slug or creates a UUIDv7 driver, and creates a uniquely named UUIDv7 agent with a fresh 32-byte random token. Only SHA-256 is persisted; plaintext is emitted once on successful CLI completion. Duplicate agent names reject the transaction without implicit rotation. Display names do not establish identity. Each tester receives a distinct agent/token; bootstrap credentials are not shared. Existing database settings and password-file semantics apply, without schema changes. Existing duplicate-connection protection, simulator boundaries and session association rules remain unchanged. Packaging and provisioning enable field-data collection, not automatic cross-agent matching or race/split convergence.

### Agent versioning and release distribution

The Windows agent has its own SemVer (`agent/version.py`, currently 0.3.1), independent of server version/revision; the wire protocol stays `stintara-agent-v1`. Build channel and full git revision are injected at build time into a generated, ignored `_build_info.py` (no runtime `.git` dependency); source runs report `dev`/`unknown`, CI/release builds require a 40-character revision. `--version` prints version, build, revision and protocol without config or network. Releases are component-scoped `agent-vX.Y.Z` tags and produce a draft pre-release with `StintaraAgent-<version>-windows-x64.zip` (EXE, public example config, README) and `SHA256SUMS.txt`; server/GHCR releases are unaffected. The EXE is unsigned. Agent 0.2.0 needs a server with PR #39 or newer (`race_control` message type). Agent 0.1.0 is a retroactive, pre-release baseline built from the original CI artifact, not a rebuild.

### Agent identification and compatibility reporting (agent 0.3.0)

Implemented and covered by synthetic tests; not yet verified against a released agent build in the field.

* `agent_hello` carries two optional, additive fields: `agent` (`version`, `channel`, full `revision`; same values as `--version`) and `capabilities` (agent 0.3.0 declares `source_epoch`). Older servers ignore them; older agents do not send them. The protocol name `stintara-agent-v1` is unchanged. `Hello` keeps them untyped and `server/app/agent_compat.py` sanitises them (strict patterns, bounded list, unknown capabilities counted but never echoed); a malformed block never rejects the connection and counts as not declared. A hello over 16 KiB is refused (1009).
* **Declared vs. received.** `agent_welcome` gets a `compat` answer only for agents that identified themselves: `{"status": "compatible"|"limited", "limitations": [...], "required": ["source_epoch"], "verified": false}`. `compatible` only means the declaration is accepted. Limitation codes: `source_epoch_not_declared` (lap tyre/fuel checkpoints and measured lapped intervals stay unavailable), `agent_info_invalid`. Agents without identification get the unchanged welcome (a server cannot tell an old agent from an unknown one beyond that). The agent prints the answer from fixed texts only; an older server's missing answer is shown as unknown.
* **Operator channel only.** Per connection the server logs `agent_connected` (validated version/channel/revision, accepted capabilities, status; a legacy or limited agent is a warning), a one-time `agent_epoch_check` after 20 messages (`verified`, `not_received` or `inconsistent`, from the `source_epoch` values actually received, independent of the declaration) and `agent_disconnected` with the counters. Nothing is exposed through public APIs or the database; no schema change, no change to ingest, timing or telemetry computation, and agents are never disconnected for this.
* `source_epoch` stays bound to the Pitwall socket connection (generated in `bridge` per successful Pitwall connection). Today an uplink reconnect also opens a new Pitwall socket and therefore gets a new value; this feature does not tie the value to the uplink and does not change that lifecycle.

### Agent single-instance protection (agent 0.3.1, Windows)

Implemented and covered by unit and Windows integration tests; the built onefile EXE test runs in the `windows-agent` CI job.

* Purpose: one running agent per local identity `(server_ws, token)` on one computer. It prevents accidental double starts that would otherwise reach the server as `agent already connected`. The protection is local and client-side only; the same token on two computers is still decided by the server. No server, protocol or schema change.
* Mechanism: a named Windows mutex used as an existence marker (`Global\StintaraAgent-<32 hex>`, falling back to `Local\` only if `Global\` creation is denied and no such object exists). The suffix is a truncated SHA-256 over a domain tag and the length-prefixed normalized `server_ws` and token, so the token never appears in the name, messages or logs. The kernel removes the object when the last handle closes, so normal exit, crash and hard kill leave no stale lock. Handles are opened with `CreateMutexExW` and `SYNCHRONIZE` only; a new object gets an explicit DACL (full control for SYSTEM, Administrators and the owner, `SYNCHRONIZE` for everyone), so an elevated first instance is still detected by a normal second start (an object with the default DACL of an elevated process would be unreadable for a normal one). `ACCESS_DENIED` on `Global\` is disambiguated with `OpenMutexW`: an existing but unopenable object blocks the start (fail-closed, because the name derives from the secret identity and a `Local\` fallback would be a bypass); a missing object falls back to `Local\`; any other outcome fails open. Residual risk: a process that knows the name could hold the object and block starts (requires the token), and a Global creation denied by a sandbox leaves only per-session protection.
* Onefile: only the Python child process takes the lock (after configuration is loaded, before the banner and any network access); the bootloader parent never does, so parent and child are not duplicates. No detection by process name or path. If only the parent is killed, the child keeps running, still connected and still holding the lock.
* A rejected copy prints a fixed message to stderr and exits with code 3 without signalling, handshaking with or otherwise touching the running instance. `--version`, `--help` and configuration errors exit earlier and never take the lock.
* Open improvement proposal (not implemented, separate change): normalize default ports so a URL with and without its default port (443 for wss, 80 for ws) map to the same name.
* Fail-open: if the lock cannot be created for any reason other than "already exists" (or an existing but inaccessible object, see above), the agent starts with a fixed warning rather than refusing to run. There is no override switch; use a different token to run two agents in parallel. Non-Windows runs have no lock.

## Maintaining these decisions

Update this document when an architectural decision changes. Keep intended behavior and verified implementation status distinct. For development rules, read [AGENTS.md](../AGENTS.md).


## Real-world V0.1 hardening

After authentication and envelope validation, invalid scoring/telemetry/lap snapshots are discarded before domain handling. A connection-local rolling budget closes a client after ten validation failures in 60 seconds. Protocol/authentication errors remain fatal. Validation logs contain only internal agent ID, known message type, error class and bounded field/type summaries; no input values, tokens or raw payloads. The operator's repeat full online race on 2026-10-16 verified the reconnect fix in that test window (see VALIDATION.md); it does not retrospectively establish the cause of every earlier disconnect.

Provider sentinel normalization belongs in the Pitwall adapter, before transport and persistence. Temperatures <= -200 Celsius become null; nonpositive wheel pressure becomes null only with unavailable surface temperatures and no explicit flat/detached flags. Real temperature or damage evidence preserves zero pressure. Tyre remaining semantics stay unchanged despite an inconsistent external wheel-snapshot comment.

Vehicle identity currently uses an additive API projection: legacy persisted `car_name` maps to `entry_name`, `car_class` to `vehicle_class`, while `vehicle_model` and `manufacturer` remain null. Team and car-number fields stay separate. No database schema or stored history is rewritten; future trustworthy model/manufacturer data will require an explicit persistence change.

Source investigation used [Pitwall a171b80](https://github.com/Swizzjack/lmu-pitwall/tree/a171b80a7c8c1e02a9d029e32fd717c834d26e71): `bridge/src/main.rs`, `bridge/src/protocol/messages.rs`, and `dashboard/src/components/widgets/Standings.tsx`. Scoring `car_name` comes from `mVehicleName`, team is empty, and `car_number` comes from the vehicle slot ID, not a proven race number. Lap snapshots expose `vehicle_name`/`class_name`; these must not be treated as evidence of a real model/manufacturer. The operator observed entry/livery strings, contradicting the protocol comment's model claim. Live TireData lacks flat/detached flags, while wheel snapshots have them.

Scoring forwards `mPlace`, `mTimeBehindLeader` and `mLapsBehindLeader`. Pitwall's own UI derives class positions and uses best-lap differences for practice/qualifying, with configurable reference selection. This establishes a difference from Stintara's raw display, but does not explain repeated raw positions without captured scoring. This fix preserves position/gap values rather than choosing an unverified ranking/reference policy.

## Live vehicle identity investigation (2026-10-16)

Source inspection pinned the upstream default branch to [a171b80a7c8c1e02a9d029e32fd717c834d26e71](https://github.com/Swizzjack/lmu-pitwall/tree/a171b80a7c8c1e02a9d029e32fd717c834d26e71). This is a source-level finding for that revision, not proof about every future Pitwall release or every LMU session.

| Input | Verified origin and current Stintara path |
| --- | --- |
| ScoringUpdate `car_name` | `main.rs` copies scoring `mVehicleName`. The adapter and `Vehicle` contract retain it; participant upserts persist legacy `car_name`; the API projects `entry_name`. Operator-observed entry/livery names do not establish a model despite the upstream protocol comment. |
| ScoringUpdate `vehicle_class` | Scoring `mVehicleClass`, retained through the adapter/contract, stored as `car_class`, projected as `vehicle_class`. |
| ScoringUpdate `team_name` | Upstream explicitly constructs an empty string. The contract/storage can carry a team, but this live source does not supply reliable team data. No team is inferred from the entry. |
| ScoringUpdate `car_number` | Upstream copies `mID`, the local slot ID, not a verified visible race number. The adapter now sets `car_number` to null and preserves `id` for local association. The participant API also suppresses legacy LMU `car_number` values; stored history is not rewritten. `local_vehicle_id` remains available under its correct name. |
| AllDriversUpdate `vehicle_name` / `class_name` | `lap_tracker.rs` copies the same scoring `mVehicleName` / `mVehicleClass`. The adapter does not map these aliases; the `Lap` contract ignores these extra fields. Lap persistence uses local `id` to associate timing/strategy snapshots with participants already established by scoring; it does not overwrite their vehicle metadata. This is not an independent model source. |

### Available interfaces versus internal candidates

- [Live construction](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/main.rs), [lap snapshots](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/lap_tracker.rs) and [WebSocket contracts](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/protocol/messages.rs) expose no separate reliable live model/manufacturer. The reference [Standings UI](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/dashboard/src/components/widgets/Standings.tsx) displays `car_name` and prefixes `car_number` with `#`; presentation is not evidence of those semantics.
- [Shared-memory types](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/shared_memory/types.rs) do define telemetry `mVehicleModel` (30 bytes), alongside `mVehicleName` and class/championship enums. This is a concrete internal candidate, not a field Stintara can currently consume: it is not read into outgoing messages anywhere in the inspected bridge. Its population, truncation and availability across the field would need real verification and upstream exposure. Do not claim that LMU has no model field at all. No separate manufacturer field was found in the inspected live structures.
- [Pitwall HTTP](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/http_server.rs) serves assets, WebSocket upgrades, network/version information and process configuration/control. It has no vehicle identity endpoint. The implemented [LMU REST polling](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/garage_api.rs) covers strategy usage, repair/refuel wearables and weather; none exposes a model through Pitwall. `rest_api/client.rs` is only a stub. This is not a claim that every undocumented LMU REST endpoint has been exhaustively tested.
- Post-race WebSocket session-detail responses and fuel-calculator options can contain model-like `car_type` values already in Pitwall's process/database. They originate from imported results, not a verified mapping to the current live participants. Stintara does not request/import them.

Decision: keep `vehicle_model` and `manufacturer` null. No substring, team/livery or fixed-table guesses. Standings show a separate semantic label and value, with Model -> Manufacturer -> Entry -> Class -> unknown priority; legacy API aliases retain Entry/Class semantics. Blank values are skipped and all displayed values are escaped. No GT3/spec-class presentation policy is enabled without reliable structured models. No schema change, migration, Pitwall modification or direct shared-memory reader is introduced.

### Future post-race enrichment (not implemented)

The [XML parser](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/post_race/xml_parser.rs) reads separate `CarType`, `CarClass`, `CarNumber` and `TeamName` values; the [post-race database](https://github.com/Swizzjack/lmu-pitwall/blob/a171b80a7c8c1e02a9d029e32fd717c834d26e71/bridge/src/post_race/database.rs) stores them as `car_type`, `car_class`, `car_number`, `team_name`. The reference's `Porsche 963 LMDh` example illustrates model semantics. `CarType` appears suitable for provenance-preserving archive model enrichment after a trustworthy participant match. Manufacturer is not a separate parsed field and must remain unknown without another structured source; do not split strings to infer it.

No stable provider external driver ID or live-slot-to-result key is exposed by `ParsedDriver`. Pitwall SQLite driver/session IDs are local import IDs, not Stintara UUIDs or provider identities. Event `driver_id_xml` is not a demonstrated live-slot mapping. Prefer a future verified `(provider, external_id)` association plus an explicit race/session link. A real car number, class, lap timeline and session metadata can support reconciliation only after their scope and uniqueness are established; the current live `mID` must never be equated with XML `CarNumber`. Names are display data, never matching keys. Online `isPlayer` marks humans and cannot uniquely identify the operator.

Outstanding ambiguities include duplicate/missing car numbers, repeated sessions/splits at the same track, driver swaps, slot reuse, incomplete or late XML, and independent observer/import IDs. Unresolved matches must stay unresolved; manual confirmation or new structured keys may be needed. No result import, automatic matching or archive enrichment is implemented in this branch.


## Session spectator projection

The home page and `/api/sessions/live` select central sessions directly, once per UUID, using the existing live status plus an active observation seen within 15 seconds. `/api/sessions/{session_id}/live` reads all persisted participants without requiring a global driver identity; its HTML view polls every 500 ms. Existing identity, observation matching, ingestion and database schema are unchanged.

Verified drivers on live cards (#70, MVP variant A1; implemented, synthetic DB/UI/browser verification only). Each `/api/sessions/live` item carries an additive `verified_drivers: [{slug, display_name}]`, computed in the same single query (correlated `json_agg`, no N+1) from `VERIFIED_BINDING_SQL` in `main.py`: participant bound to the driver, an enabled agent of that same driver, and that agent's not ended observation of the session seen within 15 s. This one predicate also drives `/api/live`, `/api/drivers/{slug}/live` and the pre-race evidence (it adds `agents.enabled` to them). The two public listings, `/api/live` and the cards, also require the binding to be unique (`PUBLIC_BINDING_SQL`): a driver with more than one bound participant in the session is omitted from both (#63, fail-closed); Driver Live and the pre-race evidence keep their own ambiguity handling. Card entries are one per driver, ordered by slug. The home page renders them as escaped chips linking to `/drivers/{slug}/live` (two chips, then `+N`); no chip without a verified binding, never a participant name. `GET /live/{slug}` redirects (307) to `/drivers/{slug}/live` without reading the database. No schema change, no per-driver opt-in (see [SECURITY_VISIBILITY.md](SECURITY_VISIBILITY.md#verified-drivers-on-live-cards-70-mvp-variant-a1)); session convergence and ingest are unchanged.

Session history (#42): `server/app/history.py` is the single persisted-only query behind the home page's RECENT RESULTS (`complete` Race, `ended_at IS NOT NULL`, `ended_at DESC`) and `/history` (`started_at DESC, id DESC`, bounded `limit`, opaque keyset `cursor` instead of OFFSET so inserts and status changes cannot cause duplicates or skips, exact filters). `ended_at` set by `complete_if_unobserved` is the completion time; `last_seen_at` is not used. Runtime state is never consulted. Additive indexes `ix_sessions_history` and `ix_sessions_recent_races` support these queries. Event/Practice/Qualifying/Race linking remains out of scope (#43).

A pure projection overlays timing/position/pit fields from the newest fresh runtime observation of that exact session. It never overlays another session or combines observations by names. The existing session-local vehicle association is retained; reconciliation of differing observer-local IDs is not solved here. Stored participants absent from the newest packet remain visible as part of the recorded field; this is not a claim that every recorded car is still connected. Historical names are preserved. Tied source positions remain tied, with participant UUID as deterministic ordering tie-breaker.

Session `live` describes feed freshness only. Ended or stale sessions retain their last database checkpoint on the direct page, with an explicit stale label; they disappear from the live index. Checkpoint timestamps are not timestamps of individual overlaid packets. The API applies the conservative race timing projection described below without rewriting raw stored values. It uses the existing vehicle identity projection and LMU race-number suppression. No finish state, class ranking, best-lap validity or automatic split convergence is inferred.


### Participant-focused spectator widgets

Focus is client-side state keyed only by `session_participants.id` within the current API response. The optional `focus` query parameter must be a UUID belonging to that response; unknown/invalid values never fall back to names. Only an absent parameter permits initial auto-selection of a unique participant with a driver slug. Manual selection updates history without reload. Subsequent polls preserve membership by UUID or clear the focus and URL parameter when absent; they do not choose a replacement.

Pure JavaScript selection helpers reuse the deterministic API order for a window of at most three entries on either side of focus. Head-to-Head uses unique exact adjacent positive integer provider positions, independently of array order. Neither widget derives physical order; H2H can display the validated race interval relationship described below. The full field and focus cards highlight by UUID. The existing driver API adds `participants[].participant_id` directly from the persisted participant primary key, allowing the driver page to link a uniquely associated own participant. No identity association, session lifecycle, schema, migration or provider normalization changes are involved.


### Fuel validation foundation

`app/fuel.py` contains pure Python checkpoint selection and median calculation. It consumes existing persisted lap checkpoints only, not provider fuel averages/range, session length or leader progress. Consecutive, finite nonnegative checkpoints with unchanged pitstop counters and neither endpoint in pits yield a positive consumption sample. Deterministic exclusion priority is non-consecutive laps, invalid fuel, pitstop transition, pit context, post-finish (the starting checkpoint has a nonzero `finish_status`; the VE checkpoint estimate applies the same exclusion), then non-decreasing fuel. No outlier filter or stint reset is applied. The last five valid samples remain available across excluded transitions, with three required for the estimate. Diagnostics are capped at twelve transitions; selected history may be older than that diagnostic window. Before three samples, `sample_count` is zero, `available_sample_count` reports collecting-window availability and `used_for_estimate` remains false.

The new UUID-scoped fuel endpoint verifies participant/session membership and reads narrow lap fields plus the latest strategy row inside a read-only repeatable-read transaction. Python calculates the report against the database clock. Current fuel is never taken from a lap checkpoint. Freshness is 0–15 seconds inclusive; range requires fresh valid fuel and an available positive consumption estimate. Non-finite outputs become null; no mathematical rounding or reserve is applied. Provider comparison fields are projected separately after estimation and cannot change it. No persistence, schema, protocol, agent or dependency changes are required.

The spectator keeps fuel requests scoped to its participant focus UUID. A monotonically increasing request token rejects late responses, including A→B→A switches. No focus means no fuel request. Selection changes clear the prior participant's display immediately. Fuel errors remain separate from standings; diagnostics expansion survives polling. This validation feature does not establish exact start/finish-line checkpoint timing, inlap/outlap behavior or pit counter timing, and does not implement finish-distance, reserve or strategy recommendations. Issues #9/#10 and observer matching remain unchanged.


### Replay and scenario harness V0.1

`tools/replay` is separate developer/operator tooling, excluded from agent packaging and production services. A second Pitwall WebSocket client records parsed messages with relative monotonic time into versioned JSONL. The wire replay server defaults to literal loopback and restarts the stream per connection; 1× is required for fidelity-critical normal-agent tests. The offline compiler reuses the production adapter and applies existing scoring (0.2 s) / telemetry (1.0 s) throttle decisions against recorded time. Compiled replay authenticates through the unchanged agent protocol and can accelerate sending without changing those logical decisions. The server still persists using actual arrival/database time, so accelerated replay is not persistence-equivalent.

Raw, sanitized-real and compiled real-derived captures remain private under ignored `data/`. Sanitization uses in-memory per-file sequential labels for known identity presentation fields; unknown text remains private and an audit emits only fixed/masked paths and counts. The header requires public review for sanitized-real sources. Only wholly synthetic fixtures are permitted in Git, enforced by hygiene tests. No domain identity matching, session lifecycle, schema, production agent behavior or payload contract changes are involved. See [REPLAY.md](REPLAY.md) for safe operation and outstanding real-provider validation.


### Spectator Timing Pass 1

The Pit / Finish State presentation follow-up uses the existing participant and lap columns. After existing AllDrivers session/type/clock validation, participant `pitstops` is updated atomically with `GREATEST`, while `finish_status` and `has_telemetry` take the last accepted snapshot values. This occurs before the valid-completed-lap guard, so duplicate or uninsertable lap snapshots can still carry current state. It does not update scoring position, pit occupancy or freshness timestamps, and does not change session lifecycle. Existing non-null zero defaults are retained; unknown numeric finish codes stay raw and have no guessed FIN/DNF/DSQ label. No migration or protocol changes are involved.

The session participant query exposes these fields and adds one lateral aggregate over the participant's indexed lap history. `last_pit_lap` is the greatest completed lap number whose nonnegative counter exceeds the maximum earlier persisted nonnegative counter. The first known count has no earlier baseline and cannot prove a stop lap. A running maximum prevents cached counter dips/recoveries from inventing later stops. Skipped laps remain skipped; the result is first observable counter increase, not exact pit entry/exit. There are still two API database round trips regardless of field size, with no per-participant API requests; history scan cost grows with persisted laps. UI state is separate from Gap/Interval, terminal provider codes take precedence over PIT, and no state is inferred from feed age. This does not solve the remaining post-race strategy/lifecycle work in #9 or complete #22.

`app/timing.py` contains pure gap selection, adjacent-position interval and session-context helpers. The session projection overlays provider gaps and lap deficits from the same newest fresh observation used for positions/lap counts, and clears old timing for participants absent from that packet. No cross-observation timing assembly or persistence changes occur. Race time gaps must be finite/nonnegative; positive lap deficits take presentation precedence. Invalid position/deficit or contradictory leader timing remains unknown. Intervals require unique consecutive positions, equal known completed laps, explicit zero deficits and nondecreasing valid gaps. Each interval includes `interval_preceding_id`, allowing H2H to display its sign relative to focus by participant UUID without repeating arithmetic in JavaScript. Non-Race timing remains unknown.

### Race gap and interval semantics (#68, #10; analysis 2026-11-15)

Terms are kept apart: **Overall gap** (to the overall leader, `gap_to_leader`), **lap deficit** (`gap_laps`, an integer, never seconds), **position interval** (to the unique P-1, `interval`) and on-track separation (physical distance; not provided and not derived here).

**Evidence (private local captures of three real LMU races, aggregate counts only; no raw data or names are committed).** In `ScoringUpdate`, `time_behind_leader` was exactly `0.0` for every sample of every car with `laps_behind_leader > 0` (no positive value in about 1.5 million lapped samples across the three races). In these captures two lapped cars therefore had no subtractable leader gap (observed behaviour of those races, not a guarantee about the LMU data source): relaxing the former `laps_behind_leader == 0` condition would only display a fabricated `0.0 s`. The existing condition is not too restrictive; it reflects the data. Negative `time_behind_leader` for cars behind P1 occurs only on the lead lap (tens of thousands of samples per race) and mostly with equal completed laps while the car is physically ahead of P1 on `lap_dist` (typically while P1 is in the pits); a minority of lead-lap adjacent pairs have non-monotonic gaps. These are therefore not sentinel noise tied to lapping, and they are unrelated to the lapped-interval gap: #10 and #68 share the rule "never subtract or sign-correct incompatible leader gaps", not a cause. The cause of the negative values is an association in the captures, not a confirmed provider definition. Pitwall's lap snapshots carry `gap_ahead` (LMU `mTimeBehindNext`); a later analysis (below) refines this first impression: it arrives in `AllDriversUpdate` at an irregular rate, not at a fixed cadence. It is not used as an interval source.

**Decision.** No new time interval is computed. Gap and interval stay unknown (`—`) unless valid: nonnegative finite time, lead-lap cars with equal known completed laps, unique consecutive positions, nondecreasing gaps from the same fresh scoring packet. No `abs()`, no heuristic from `lap_dist`/`lap_start_et`. `interval_reason` (additive API field on `participants[]` and the Driver Live `focus`) states why an interval is unknown: `leader`, `position`, `lapped`, `laps`, `gap`, `not_race`; `null` when the interval is known. The Full Field interval cell shows the reason as short visible text (`lapped`, `laps differ`, `no gap`, `no pos`; explained in the always-present help text and linked with `aria-describedby`; no hover-only title, so keyboard, touch and screen readers are served) and the Driver Live interval card says "lapped: not computable". Wording is deliberately limited to "Stintara cannot compute a reliable interval from the current scoring data". One implementation (`server/app/timing.py:interval_unavailable`) serves Full Field, Relative, Head-to-Head and Driver Live. The single exception, added after the evidence below, is the measured lapped interval of "Lapped interval history"; everything else in this paragraph is unchanged.

**Limits (superseded in part).** The leader gap of lapped cars still carries no time (`time_behind_leader` is exactly 0 in every observed lapped sample), so a lapped interval cannot come from leader gaps. It can come from the scoring history itself, see below. `mTimeBehindNext` / `mLapsBehindNext` exist in Pitwall's shared-memory struct but are not forwarded as live per-car scoring fields (`mLapsBehindNext` not at all; `gap_ahead` only inside `AllDriversUpdate`). Not verified: finish/checkered transitions, multi-class fields, rain and full-course yellow.

### Lapped interval history (#68, phase 1)

**Evidence (private local captures, aggregate only; nothing derived from them is committed).** Two 80-minute Silverstone GT3 races (27-29 cars) and one Spa race, compared with the matching LMU Results files. (1) `AllDriversUpdate` and `ScoringUpdate` of the same session clock are identical in position, laps and leader gap, so they are one snapshot; `AllDriversUpdate` arrives irregularly (median 2.4-3.2 s, up to about 90 s). (2) On the lead lap `gap_ahead` equals the difference of the two leader gaps exactly; it is `0.0` exactly when the car ahead is at least one lap of track distance away; between lapped cars it agrees with a timing measurement within 0.3 s up to about 150 m and degrades with distance (about 65 % within 0.5 s for same-deficit pairs overall). (3) `laps_behind_leader` is derived from the leader's distance, not from `total_laps`: two cars with the same deficit often have different completed laps. (4) Results give start/finish crossing times per lap (`et` is the start of a lap, i.e. the crossing that ended the previous one); the 5 Hz scoring clock lags them by 0-0.32 s.

**Method.** `server/app/interval_history.py` (pure, no database) keeps a bounded per-vehicle history of the provider session clock and the distance `total_laps * track_length + lap_dist`. The interval of car B to the unique car A directly ahead in the standings is `clock_now - t_pass`, where `t_pass` is when A passed the distance B has reached now, linearly interpolated between two stored past samples of A. There is no speed, no extrapolation and no later sample; a truncated stream gives the identical result at the cut (tested).

**Implemented scope (phase 1).** A value exists only for adjacent standings positions where both cars report the same positive integer `laps_behind_leader`, both are on track, neither has been in the pits for 60 s (session clock) and A was not in the pits between passing the point and now, A is ahead in distance, and A's pass of the point lies inside its contiguous history. The lead-lap interval (leader gaps) is unchanged and different deficits remain "lapped". `gap_ahead` is neither used nor a fallback.

**Guards.** History is kept per agent runtime state and keyed by session id and Pitwall `source_epoch`; a different session, epoch, clock rollback of more than 2 s, a requested reset (`changed`) or a missing session/epoch clears it, and a track length change of more than 1 m clears the history (the pit memory is kept). A scoring gap above 1.0 s clears every vehicle's history instead of interpolating over it; a vehicle that is absent, duplicated or reports invalid data loses its past. A vehicle's history is cut whenever its distance moves **back** by more than 3 m (pit-lane distance switch, reset) or **forward** by more than `110 m/s * dt + 10 m` between two consecutive samples (teleport, corrected lap counter): never is a segment interpolated across such a step. The forward limit is derived from the data, not guessed: in 1.6 million consecutive scoring samples of three private captures every forward step but 178 was below 100 m/s (Hypercar top speed about 97 m/s, GT3 about 80 m/s), and the 178 were lap-length jumps and pit-lane distance switches; 110 m/s is about 396 km/h, and the 10 m slack covers the provider's lap-length overshoot around the start/finish line (observed up to about 10 m), so regular lap changes are not jumps (tested at the limit and with overshoot). The car behind additionally needs two own samples, i.e. one plausibility-checked step, before it is measured.

**Pit quarantine.** In-pit samples are recorded for every vehicle before any validity check of the distance, so a car seen in the pits with `lap_dist` missing still starts the 60 s quarantine, and a following valid sample cannot produce a value early. The quarantine uses the provider session clock. Pit knowledge is forgotten only at a real boundary (different session or epoch, a clock rollback of more than 2 s, a requested reset); a packet without a usable session clock, session or epoch drops the measured histories but keeps the quarantine, and pit activity seen in such a packet is dated at the next usable clock. Pit activity in a packet that is ignored as older is still recorded (never lowering a newer sighting). Every path that learns new pit activity without producing a fresh result (an older packet, a repeat of the newest clock) withdraws the numbers of the current result (reason `pit`, same clock, never the older packet's clock), drops the affected vehicles' histories and forgets the remembered content, so replaying the newest packet cannot restore a withdrawn value; `current_pairs` additionally refuses any number the pit memory disallows. Packets that bring no new pit knowledge are still ignored cheaply. A pit state that is not a plain boolean counts as possible pit activity, a row without a usable id quarantines every pair, and an oversized field (not searched row by row) quarantines the whole field for 60 s.

**Position claims.** A pair is formed only when exactly one received row claims each of the two positions; every row counts, including duplicated and invalid ids, so a second claim by another or by the same vehicle id (for example one id reported as P2 and P5) makes the pairs of those positions unknown.

**Repeated clocks.** A scoring snapshot that repeats the previous clock is ignored only when its geometry and its content are identical. The content is compared as a multiset of every received row (position, laps, distance, pit flag, lap deficit per row), so a changed row of a duplicated vehicle id counts as well; the pit flags of every row are recorded before any early return. A track length that changed (by more than 1 m), vanished or became invalid between two packets of the same clock drops every stored history and the result (the pit memory is kept); the stored distances belong to the old geometry. A changed repeat is not ignored: the stored samples of every changed vehicle are dropped, pit activity is recorded, and the result for that clock is replaced by an unknown (`conflicting_snapshot`), so no number measured for the earlier content stays visible next to the new state. Snapshots with an older clock are ignored; the stored scoring then no longer matches the result's clock and the presentation falls back to "lapped".

Limits: 180 s window, 1200 samples per vehicle, 128 vehicles (an oversized field is not indexed or stored at all). The retained state of a 29-car field measured about 0.6 MB (peak about 1.4 MB). The history uses the provider session clock, not arrival time, so it does not depend on the agent's 0.2 s wall-clock throttle: identical duplicate clocks are ignored and irregular spacing of 0.2-0.6 s was verified; a stream thinned to 1.7 Hz gave the same accuracy and coverage. Ingest cost was about 0.1 ms per update on average (p99.9 about 0.6 ms, rare outliers of a few ms) offline.

**Presentation contract.** The result is bound to exactly the scoring observation the API displays: same session, same `source_epoch`, the same `session_time` as the stored scoring, and scoring received at most 3 s ago; `timing.history_interval` additionally requires that the recorded vehicle ahead is the participant now at P-1, and that both positions and the deficit match. Otherwise the previous "lapped" semantics apply. Driver Live takes every live field of its overlay (position, laps, pit flag, lap deficit, leader gap) and the measured pair from the single newest fresh observation of the session; the choice is deterministic (newest receive time, then arrival sequence), independent of the order in which agents registered, and a measured value is attached only when both cars of the pair were overlaid from that observation. Two observations are never combined. `interval_source` (additive on `participants[]` and the Driver Live `focus`) is `leader_gap`, `history` or `null`; only `history` lets Full Field, Relative, H2H and Driver Live show seconds for a lapped car (the Gap column still shows the lap count).

**Offline acceptance (private captures, read only).** The product module reproduces the offline prototype exactly on the same input (maximum difference 0.0 over 56,539 shared values; no value that the prototype did not also give). It withholds 2,432 values inside the 60 s pit guard and 64 values after the review round (4 at implausible distance jumps, 60 while the car behind has no checked step yet); the Results comparison below is unchanged by that. Inside the phase-1 scope in the race window: 108,241 adjacent same-deficit pair-samples; 98.7 % of those in normal situations (no pit within 60 s, no position swap within 10 s) have a value, the remaining unknowns are mostly cars in the pits, and overtake situations reach 100 %. Against Results crossing times: 100 reference pairs, 87 with a value, maximum deviation 0.21 s, none above 0.3 s; the other 13 were pit situations. Against `gap_ahead` (diagnostic only): up to 400 m within 0.5 s in 90-98 % of samples. These numbers describe one track, one class, two races and the start/finish line; mid-lap values have no independent reference.

**Known limits.** No value for different deficits, for the lead lap (unchanged), within 60 s of pit activity, at one lap or more of distance (history window), at the race start before enough history exists, and for agents that send no `source_epoch`. Multi-class fields, rain, full-course yellow, restarts and the finish phase are untested. When the car ahead slows abruptly the measured time can exceed `gap_ahead`; the measurement is the time since the car ahead was at this point, not a prediction. Phase 2 (different deficits below one lap) is technically measurable with the same method but is a presentation decision and is not implemented.

The API adds a `timing` object with configured minutes/laps and fresh elapsed seconds. A positive configured duration suppresses configured lap-distance presentation when both exist. No native/derived remainder or current-lap number is supplied. Labels preserve the provider's completed-lap semantics. Fresh clocks require session feed freshness and a matching runtime observation aged 0–less-than-15 seconds; no stored-clock fallback or browser extrapolation is used.

The existing participant query adds one lateral latest-lap lookup per row within the same SQL statement, using the existing unique `(session_participant_id, lap_number)` index and descending limit-one lookup. API round trips remain two regardless of field size; no lap-history scan, new polling endpoint, cache invalidation scheme or schema migration is introduced. Sectors are finite positive values from that single latest lap; invalid/missing components remain null rather than combining laps. Sector validity here is numeric availability only. #10/#20/#22 are partially addressed, not completed; native remaining time, live/best sectors and provider lifecycle semantics remain deferred.

### Weather presentation and single-class fields

`app/weather.py` is a read-only presentation boundary: it decodes JSONB strings or dictionaries and maps the known LMU/Pitwall weather fields into a provider-neutral whitelist. Unknown providers produce unavailable values until an explicit unit mapping exists. Both live APIs expose the same `session.weather` object, replacing the Driver Live API's previous raw weather JSON. Current keys are `air_temp_c`, `track_temp_c`, `rain_intensity`, `cloudiness`, `wetness_avg/min/max` and `wind_speed_mps`. Forecast contains `timeline_complete` and `nodes`, each with `position_percent`, `temperature_c`, `rain_chance`, `humidity_percent`, `wind_speed_mps` and cardinal `wind_direction`. Invalid fields become null, not clamped. No sky code, dark cloud, observer-relative wind or arbitrary provider key is leaked.

The existing session row supplies the latest persisted SessionInfo snapshot. Queries, ingestion and raw storage are unchanged apart from selecting weather in the spectator query; there are no extra database round trips or polling loops. Session `live` governs current versus last-stored labelling, not independent weather freshness. No weather history or measurement timestamp is invented.

Pitwall's filtered forecast list lacks node IDs. Only exactly five source nodes, each with at least one valid understood measurement, establish 0/25/50/75/100 positions. Malformed, partial or oversized lists preserve valid nodes in source order with null positions. Missing points are never interpolated. Shared `static/weather.js` is included into both HTML templates by the server and formats only the normalized contract; Driver Live collapses forecast details.

The pure frontend `singleClass` helper checks the entire recorded field, trims strings and requires exact case-sensitive equality of every nonempty class. It controls header context and repeated class presentation in Full Field, Relative and H2H, without modifying API or stored data. Unknown classes remain unknown. This bounded work references #19/#21/#22; other spectator, provider and lifecycle work remains separate.


### Conservative same-LMU-session convergence, Pass 1 (#24)

The existing canonical `sessions` row and `UNIQUE(session_id, agent_id)` observations remain the model. No new table/migration or historical repair is introduced. Same-agent active/fresh observations and existing `same_session` metadata/reset rules take priority. An observed backwards jump over 2 seconds (persisted or current runtime clock) blocks cross-agent fallback for that resolution, including jumps inside the broader cross-agent jitter tolerance.

`app/convergence.py` contains pure provider-aware evidence rules, not persistent identity matching. LMU candidates require the same provider/track/type and live status. Use the freshest suitable other-agent active observation with finite clock and age in [0,15) seconds. Compare incoming clock against stored clock plus wall-clock age with a 5-second tolerance. A newer valid but incompatible clock cannot be bypassed for an older matching one. No started-at equality or event/split inference is used.

LMU evidence is an exact slot ID plus trimmed `(driver_name, team_name, car_name, vehicle_class)` tuple, using the corresponding persisted fields. Empty/missing optional strings normalize to empty. Comparable entries require a nonempty non-fallback driver name plus some team/entry/class context. Duplicate/invalid slots invalidate the roster. At least 5 shared matching slots, at least 80% overlap relative to the smaller comparable roster, and zero conflicting comparable slots are required. All thresholds are named and tested. Only one matching candidate permits association; none/multiple retain separation. No names become driver identities and no local slot is treated as globally stable identity.

Resolution and participant persistence now share one short database transaction. A deterministic signed 64-bit SHA-256-derived PostgreSQL transaction advisory lock covers the provider/track/type namespace before resolution and remains held until the initial roster is committed. Namespace collisions would only over-serialize, not cause matches. Same-agent locking remains; runtime session state changes only after commit. No external network calls occur in the transaction, and no new global application mutex is introduced. Existing single-worker ingestion serialization remains; concurrency tests bypass it and prove DB locking at the former resolve/upsert visibility gap. Session-row locking coordinates attach/end/expiry decisions, including simultaneous final disconnects.

Post-race idle state (#46): after a Race the provider can report an empty session (clock at about 0, every vehicle at 0 laps). Observed in production on 2026-10-24 and 2026-11-01 (previous Race clock past its configured duration, new state with a 5 s placeholder duration, clock frozen at 0 for 30-97 s), it previously completed the Race and created a second Race row. `resolve_session` now treats a clock reset to `<= 1 s` with all vehicles at 0 laps, arriving for a same-agent live Race whose clock reached the bound session end `session_end_et_seconds` (or whose laps reached `session_laps`; an unknown end never counts as reached, see the session-limits section below), as that idle state: the finished Race is completed immediately (`ended_at` unchanged in meaning) and no session is created until the clock advances or a lap is counted. The suppression flag is runtime-only (`post_finish_idle`); after a server restart the idle frames are treated like any other reset. Mid-race restarts, other tracks/types and partial-lap states still create a new session. The idle state is deliberately not re-attached to the finished session, because its zero laps would overwrite the final standings. SessionInfo can describe the next, still unconfirmed session before the reset scoring arrives (real order: placeholder SessionInfo, then clock-0 scoring), so it updates only the runtime context immediately and marks the metadata pending; track length, laps, minutes and weather are written to a `sessions` row in the same transaction as `resolve_session` and the participant upsert, and only for the session that scoring resolved. The next scoring frame resolves at once while metadata is pending. SessionInfo carries no session identity, clock or sequence tie to the next scoring frame, so a scoring frame resolving to A does not prove that the preceding SessionInfo describes A (placeholder SessionInfo, one more old frame of A, then the reset). `session_minutes` and `session_laps` are therefore captured when the session row is inserted and are immutable afterwards, including unknown to known and across dimensions (a lap race must not gain a time limit, a time race must not gain a lap limit). Later SessionInfo changes only the runtime context. This is deliberately conservative: a session whose limits were unknown at creation keeps them unknown, so `race_ran_its_course()` cannot recognise it as finished and a later empty state may create an additional session; false separation is preferred to unsafe lifecycle inference. `track_length_m` is still filled in while unknown, and weather stays mutable session state. A finished Race therefore keeps its own limits, and a newly created session takes the current SessionInfo.

Event session chain (#43): the existing `events` / `races` / `sessions.race_id` model carries the shared Practice/Qualifying/Race context; no second event structure and no `sessions.event_id`. A directly observed transition links sessions: in `resolve_session`, when exactly one fresh live session of the same agent is left, the same provider and track (length within 1 m when both known) hold, and the session type moves strictly forward Practice -> Qualifying -> Race, the newly created session gets `previous_session_id` and the predecessor's `race_id`; the first link creates an internal `events` + `races` pair (no external IDs). `UNIQUE(previous_session_id)` allows one successor per session, and the link is skipped if a successor already exists, so convergence of several observers cannot create parallel chains. Same-type resets, backwards steps, other tracks, stale observations, unknown types and sessions joined by convergence are never linked; nothing is grouped by a later database scan. `GET /api/sessions/{id}/live` returns `event_id`, `race_id`, `previous_session` and `next_session` (id + type, persisted only); history and recent-result rows carry `race_id` and `previous_session`. The session page shows `Previous: <type>` / `<type> over · Go to <type>` only for persisted neighbours. Limitation: a server restart between two sessions, or a transition observed only by another agent, yields an unlinked session.

Participant upserts retain `(session_id, local_vehicle_id)`, existing UUIDs, historical display names and the existing COALESCE guard on resolved driver IDs. Additional vehicles extend the union; each authenticated agent can fill its unresolved player row. Observer-specific scoring projections and 1 Hz persistence continue unchanged. The existing schema stores no per-observer roster history, so stale/changed participant metadata can conservatively prevent later convergence. Once attached, normal same-agent lifecycle resolution remains first; continuous split reclassification is not introduced.

Public aggregate evidence in #24 showed a compatible 45/49 same-split roster with 45 matching slots and disjoint 19/20 different-split fields despite close clocks. This supports provisional thresholds, not universal LMU slot stability. Real validation of this implementation remains required. False negatives are preferred to false merges. RaceControl identity, human-readable split numbers, local Results XML, same-agent transient fragment repair and historical backfill remain outside this pass.

### Bounded transition convergence retry (#24)

A newly resolving LMU observer still tries same-agent resolution first, then the unchanged strict cross-agent clock and roster rules. When strict matching fails but exactly one live candidate has a fresh suitable observation and satisfies the existing roster rules, publication may wait for up to `TRANSITION_GRACE_SECONDS = 10.0`. The bound covers the reported roughly six-second transition skew with a small margin; it does not increase the normal five-second clock tolerance. Freshness means observation age in [0,15) seconds, not equality of session start times.

Each incoming scoring frame retries under the same namespace advisory lock and session-row locks. Actual attachment still requires strict clock plus roster agreement. The runtime-only pending record contains the namespace, candidate UUID, original deadline origin and last incoming clock. Repeated mismatched frames never extend the window. While pending, this observer has no published session/scoring or persisted telemetry; existing observers remain available. Initial candidate selection never uses track/type/time alone or fuzzy names.

Expiry (including an aligned frame at or after ten seconds), a stale/closed/replaced candidate, conflicting or insufficient roster evidence, multiple plausible roster candidates, invalid clock, changed provider/track/type, or a further backwards reset causes conservative independent creation. During retry, even one clock-compatible candidate among multiple roster-compatible candidates is ambiguous. Successful attachment, independent creation and finalization clear pending state. Socket disconnect clears it without ending existing persisted observations. Runtime resolution changes become visible only after the database transaction commits, including rollback on participant persistence failure.

Restart/disconnect loses the pending deadline; the next connection resolves afresh with all normal safety checks and may start a new bounded wait or remain separate. There is no durable grace guarantee across restarts and no later merge of already-created sessions. No schema, protocol, agent, frontend or historical repair changes are introduced. Synthetic regression tests cover the delayed transition and safety boundaries; real Driver/Race Engineer transition validation remains necessary, so #24 remains open.


### Resource Strategy V0.1

`app/resource_strategy.py` is a pure simulator-neutral next-stop planner over resource amounts, capacities, independent consumption, range, freshness and sample counts. `EnergyKind` distinguishes NONE/VIRTUAL_ENERGY/HYBRID/ERS; `PitServiceMode` distinguishes TARGET_LEVEL/ADD_AMOUNT/FIXED/UNSUPPORTED. No LMU setting participates in canonical range, reserve, stop feasibility or finish projection formulas. `app/lmu_resources.py` maps the supported LMU resource capability and post-stop requirements to target fuel or VE target/Fuel Ratio settings. Future adapters must supply their own semantics; none is implemented here. Finish projection is a range (earliest / conservative bound) and a reserve-only shortfall is advisory, not a stop instruction (STR-001; see `docs/RESOURCE_STRATEGY.md`).

The existing Fuel Foundation stays unchanged. Optional fraction-based Energy fields are normalized by the LMU agent adapter and stored in four nullable columns on the existing 1 Hz strategy sample. The same observer's scoring provides current player Energy; telemetry supplies explicit tri-state availability and completed-level history. The evolving last provider history entry is excluded. Because real LMU captures delivered no history, the primary VE consumption source is the nullable `laps.energy_remaining_fraction` (fresh scoring VE stored with each lap checkpoint, same exclusions as fuel); provider history is a fallback and each resource exposes an explicit data state (unknown/stale/collecting/ready). The GET Strategy endpoint reads existing session/lap/sample data in a read-only transaction and uses fresh session scoring; no plan state is persisted. Browser plans are versioned and scoped by session/participant UUID. The Engineer replaces its Fuel fetch with the Strategy fetch using the same polling loop and stale-response guard. Full details, source evidence and outstanding field uncertainties are in [RESOURCE_STRATEGY.md](RESOURCE_STRATEGY.md). This pass references #22/#9/#8 and does not complete those milestones.

## Pre-race planning (#66; implemented MVP, synthetic and browser-viewport verification only)

A race-distance and starting-resource estimate that is available before green, including during Qualifying. It is a **manual planning aid**, distinct from the live next-stop Strategy, and it never changes LMU pit settings.

### Data availability (verified against the code and the documented Pitwall contract)

| Information | State | Basis |
| --- | --- | --- |
| Duration / lap limit of the **current** session | confirmed only after the #20 binding | `SessionInfo` carries `session_laps` and `session_minutes`; `session_minutes` is the session **end on the session clock**, not a configured duration. Only `session_meta` commits `session_laps_confirmed` / `session_duration_seconds`. |
| Duration / lap limit of the **upcoming race**, seen from Qualifying | **not available** | `SessionInfo` describes the current session; nothing in the adapter or in the Pitwall interfaces reviewed here describes the next one. Qualifying values are never reused for the race. Other local LMU sources were not validated and are not used. |
| Fuel and VE multipliers, tyre/fuel rules | **not available** | Not part of any consumed message. Consumption is measured, never derived from a multiplier. |
| Tank capacity of the own car | confirmed (own car) | `fuel_capacity_l` of the driver's own strategy sample (player-only fields, see lap sensor provenance). |
| VE capability of the own car | confirmed when reported, otherwise unknown | `energy_available` of the own strategy sample. Unknown is never treated as "no VE". |
| Lap time, fuel per lap, VE per lap | **estimated**, same session/car/track only | Median of the last valid laps / checkpoint transitions of the driver's own participant (existing `fuel.consumption_estimate`, VE checkpoints, clean non-pit laps). Qualifying values are flagged as not race-representative. |
| Race duration or lap count, pace, consumption (fallback) | **manual** | Required whenever the above is unavailable. |

### Model

`app/prerace.py` is pure and simulator-neutral: `plan_prerace` (calculation from explicit inputs with their origin) and `prerace_evidence` (suggested values for one own participant; never applied automatically).

- Timed race: `laps_min = ceil(T / pace)`, `laps_planning = ceil(T / (pace · (1 − 2 %))) + 1` (the flag falls at the first leader crossing after the clock, as in `finish_projection`). Lap-limited race: exact.
- `required fuel = (laps_planning + reserve_laps) · fuel_per_lap`, default reserve 1.0 lap (0..5); VE analogously in percent against 100 %. Fuel and VE are separate results; formation, out-lap and in-lap are not modelled.
- Status `ready` (start values), `ready_capacity_unchecked`, `stop_required` (one load does not cover the race; no start value, no stop optimisation), `incomplete` (missing inputs), `invalid_input`, `conflicting_input`. Missing or invalid inputs, contradictory race length, a VE car without VE consumption and an **unknown** VE capability all yield **no recommendation**; there is no fuel-only advice for a VE-capable or unknown car.

### API and UI

`GET /api/drivers/{slug}/prerace` is read-only and writes nothing. Plan inputs come only from query parameters (manual values or adopted suggestions, each with its origin). `evidence` and `context` come from the driver's own participant in the one live session that this driver's own agent observes; two simultaneous live sessions of one driver, or a missing/ambiguous own participant, yield no evidence. Other drivers' sessions and other splits are never read.

The plan itself lives only in the browser (`localStorage`, per driver slug, not per session or participant), so it is not session telemetry and survives the Qualifying → Race session change **without linking sessions by track or time**. Every value keeps its own origin and a track/car stamp from when it was entered or adopted; Calculate and Use never restamp untouched values. Values stamped for another car or track are flagged as not verified (in Driver Live and Engineer) until explicitly confirmed ("Still valid"); the same car and track across Qualifying → Race is not flagged. Unsaved form input lives in an in-memory draft: Use only fills the chosen field. Fields hidden by the chosen race-length mode or by "no VE" are neither validated nor saved, but their saved value, origin and stamp and their draft text (with adoption metadata) are kept for switching back; which fields are active is defined once (`activeFields(state, draft)`): the Engineer form and its warnings use the draft, the plan query and Driver Live the saved state only; hidden values are omitted from the plan query and from stale flags. The Engineer applies suggestions only when the response's `context.session_id` equals the session being viewed; evidence of another session (second split, or the driver moving on) is hidden and ignored. Driver Live shows a compact read-only "Race prep" panel; the Engineer has an on-demand Pre-Race overlay (toolbar button, `#prerace`) with manual inputs, adoptable evidence and the full derivation. The session overview shows nothing private.

### Limitations

- The upcoming race's duration cannot be read automatically; it must be entered once. After green in a Race session, confirmed rules are offered as a suggestion (not applied silently).
- The plan is per browser profile and driver slug: Driver Live and Engineer in the same profile share it; another PC or profile does not.
- Qualifying pace and fuel are suggestions marked as not race-representative; no cross-car, cross-track or cross-session consumption history is used.
- No multi-stint optimisation, no VE/fuel ratio recommendation for pit settings, no real-LMU validation yet.

## Track map and race control (experimental)

The Engineer shows a learned track outline, current vehicle positions and a small simulator-neutral race-control state. Spatial scoring fields and a `race_control` message are additive on `stintara-agent-v1`; vehicle positions and race control live only in bounded runtime memory (no PostgreSQL history), the closed track geometry is persisted in `track_geometries` (V0.2: PostgreSQL is the durable source, `TrackStore` the hot cache, fail-closed validation on load, static-only payload for historical sessions, AUTO/ORIGINAL orientation is browser presentation only), and `GET /api/sessions/{id}/live` carries a read-only `track_map` object. For smoother vehicle motion (#55) `GET /api/sessions/{id}/vehicles` serves only the runtime positions of the newest fresh observation of that session, polled by the page every 250 ms alongside the unchanged 500 ms `/live` poll; it performs no PostgreSQL query (participant IDs come from a session-tagged runtime cache filled by the existing participant upsert), orders samples by a process-wide sequence plus server epoch, and adds no schema, agent-protocol or Strategy/Driver Live change. The outline is never closed by lap-distance wrap alone; closure requires lap-distance and spatial plausibility together. Provider flag semantics are evidence-based and unknown values degrade safely. Details, evidence table and limitations: [TRACKMAP_RACE_CONTROL.md](TRACKMAP_RACE_CONTROL.md).

## Race Overview V2, first pass: Full Field (implemented, replay-verified)

Full Field columns: `P | Driver / entry | Laps | S1 | S2 | S3 | Last | Best | Gap | Interval | Tyre | Dmg | Stops | Status`.

| Item | Raw source (Pitwall) | Server field | Semantics |
| --- | --- | --- | --- |
| S1/S2/S3 | `AllDriversUpdate.last_sector1/2/3` (S2 is cumulative in the raw data; the adapter converts it) | `sector1..3` from the newest persisted lap row | Sectors of the newest stored lap checkpoint, with or without a valid lap time (`sector_lap_number`, `sector_lap_status`; a non-valid one is marked `*`). ~5 s snapshot cadence. Unknown stays `—`. Raw: sum equals `last_lap_time` in all 18,844 known rows checked. |
| Tyre compound | `tire_compound_front_name` | `tyre_compound` | Front compound name. |
| Tyre remaining | `wheels[].wear` (mWear, 1.0 new) | `tyre_remaining_min` (worst corner) | Only trusted if a wheel has a real sensor value. For all cars except the player, Pitwall sends wear 1.0 with sentinel temperatures, so it is shown as unknown. |
| Damage (experimental) | `dent_severity[8]` | `damage_regions`, `damage_max` | Count of body regions the provider reports as damaged (`0` = none reported, unknown `—`). Not validated in-game. Only values 0 and 1 were observed. Rises on track and drops in the pit in the captures, so it behaves like real damage. |

Lap time colours (Full Field, Focus line, Head-to-Head, Relative; classified server-side in `timing.classify_lap_times` from the same payload, never across sessions):

| Column | Colour | Class | Meaning |
| --- | --- | --- | --- |
| Best | Purple | `overall` | The single fastest Best of the session (all classes together). A tie at millisecond precision is attributed to nobody. |
| Best | Uncoloured | none | Every other Best, including ordinary personal bests (no green), and unknown, non-positive or non-finite values. |
| Last | Purple | `overall` | Last equals the unique session best. |
| Last | Green | `personal` | Last equals the driver's own Best but is not the session best. |
| Last | Yellow | `slower` | Last slower than the driver's Best. |
| Last | Uncoloured | none | Unknown values, no Best to compare with, or Last faster than Best (inconsistent mix). |

There is no red: the provider reports no lap validity, so no invalid-lap rule is invented (Best is taken as the provider's valid-lap best). Sectors are never coloured because no reliable per-session sector bests are available.

Tyre and damage use the live snapshot while it is under 30 s old, otherwise the last completed-lap checkpoint. They are never persisted beyond the existing lap rows.

Known data limits: `ScoringUpdate` also carries live `cur_sector*`, but those are not used. `best_sector3` looks unreliable, and `best_sector*` is unused. The replay compiler accepts `race_control` (PR #51), so `VehicleStatusUpdate` captures compile unchanged.

## Driver Live V2, work package 2 (implemented; synthetic and replay-free verification only)

`/api/drivers/{slug}/live` gains one additive top-level field, `focus`, for the unique own participant of the followed driver (`null` when the own participant is missing or ambiguous; every existing field is unchanged). It is built by `server/app/driver_live.py` from data the endpoint already holds plus **one** extra read: the own participant's last stored completed lap (lap number, lap time, S1/S2/S3) and last pit lap, via the unique `(session_participant_id, lap_number)` index. The heavy session endpoint is not polled and no migration or protocol field is involved.

| Field | Source and rule |
|---|---|
| `status` | `PIT`/`TRACK`/`FIN`/`DNF`/`DSQ` with the semantics of `participantStatus`; unknown codes or a missing pit flag give `null` |
| `position`, `gap_to_leader`, `gap_laps`, `interval` | the existing conservative `project_timing` semantics, computed on copies |
| `completed_laps`, `current_lap` | live scoring total; `current_lap` = completed + 1 only while `finish_status == 0`, else `null` |
| `last_lap`, `last_lap_number`, `last_lap_time` | `last_lap_number`/`last_lap_time` are the live scoring's last completed lap (one frame, always a pair). `last_lap` (number, time, `sector1..3`) is the stored `laps` row and is present **only** when its lap number equals the scoring's completed laps and, when both times are known, the times agree within 5 ms; otherwise it is `null` and no sectors are claimed. This covers scoring ahead of or behind the persisted checkpoint. Non-positive or non-finite sectors become `null` |
| `best_lap_time`, `pitstops` | live scoring / participant counters, unknown as `null` |
| `last_pit_lap` | The stored checkpoint (completed-lap snapshot) with the highest lap number whose stop counter is **greater than every earlier stored counter**; i.e. the first checkpoint seen after the latest increase. It is not pit entry/exit: a missing checkpoint delays it to the next stored lap, and a counter already above zero at the first stored checkpoint has no baseline and is not detected. Reported only while the live stop counter is > 0, else `null` |
| `player_sector` | 1-3 only from fresh race control (≤ 5 s) and scoring (≤ 1 s) of this driver's **own** agent in exactly this session, whose player vehicle is the tracked own participant and which is not in the pits; several own observations must agree. Never from a spectating agent of another driver |
| `live_age_s` | age of the newest scoring of the session; the page treats missing or > 5 s as stale |

Running sector times are not provided (the provider does not deliver reliable current-sector values). Tyre history stays out of scope until the lap tyre snapshot quality issue (#59) is resolved; the root-cause analysis is documented there. `live.html` renders the focus strip (status, position, gap/interval, lap, last/best lap, last-lap sectors, current sector when known), keeps the existing tyre/fuel/weather/standings content, preserves disclosure state, keyboard focus and scroll position across the 500 ms refresh, and is covered by `tests/ui.test.cjs` (vm) and the Chromium gate `tools/driver_live_demo.cjs --viewports` at 1920×911 and 2560×1271 with synthetic fixtures. No real LMU session has verified this view yet.

## Lap sensor provenance (#59; implemented, verified with synthetic multi-observer tests only)

LMU delivers real tyre and fuel telemetry only for the car the observing agent drives. For every other car Pitwall reports placeholders (wear 1.0 without sensor values, a default fuel level) while still flagging `has_telemetry`. Every observing agent writes a lap checkpoint for every car it sees, so the first writer used to decide the stored values (`ON CONFLICT DO NOTHING`). Pitwall freezes a snapshot per lap (verified in the captures: fuel, wear, temperatures, pit state, stop counter and speed are constant across all repeats of one lap), but also builds a snapshot when it first sees a car (connect or restart mid-lap) which carries later readings under the same lap number. `lap_start_et` is the same in both and the envelope clock is the current time, so the capture time of a snapshot cannot be derived from the snapshot.

**Player-only fields:** `tyre_remaining_*`, `tyre_snapshot`, `fuel_remaining_l`, `fuel_capacity_l` (`server/app/lap_sensors.py`, `store_lap_snapshots`). They are persisted only when all of these hold; otherwise they stay unknown (NULL):

1. **Ownership.** The writing agent's server-side `driver_id` equals the participant's resolved `driver_id` (database state; never names, vehicle ids, positions or runtime state) **and** the snapshot carries complete real tyre data. Complete means exactly four corners, each `remaining` finite in 0..1, and at least one real sensor value (a finite temperature, or a pressure above 0: a pressure of exactly 0 is what Pitwall also leaves for a flat/detached marker and is not evidence); this is the same predicate the display uses (`timing.wheels_trusted`, `field_status`). Real tyre sensors exist only on the agent's own car, so they corroborate ownership independently of the stored mapping. Fuel is accepted only together with such tyres, never alone. In addition the agent's driver must map to **exactly one** participant of the session and that participant must be the player vehicle of the agent's current scoring frame; a duplicate or stale mapping makes every own-car claim ambiguous and all sensor values stay unknown (fail closed, nothing is re-assigned).
2. **Observed lap start on one Pitwall connection.** The agent's own scoring stream was seen taking its player car from N-1 to N completed laps (`observe_crossing`, runtime only), and the lap snapshot carries the same `source_epoch` as that scoring (see below). Any discontinuity (a different or missing `source_epoch`, scoring silence over 5 s, another session id, other session type, clock going back, other player vehicle, a lap jump) forgets everything. Silence counts from the moment it is over 5 s: a lap snapshot that arrives afterwards but before the next scoring frame gets no sensor values either. A scoring frame retained from before a session change is never used as the previous frame of the new session. The lap a connection, restart or reconnect lands in therefore gets no sensor values, and a snapshot repeated later for an unobserved lap never does either. This is the fail-closed answer to the first-seen ambiguity; an exact answer would need a capture-time field from the adapter or protocol (see alternatives below).
3. **Quality.** Fuel level 0..capacity x 1.01 and capacity > 0 (the tolerance covers provider float precision and rounded capacities; 0 %, 50 % and 100 % are valid, there is no heuristic on the level itself, and a pair with a missing capacity is not stored).

**`source_epoch` (additive agent field).** The Stintara uplink survives a Pitwall reconnect (`bridge` retries every 2 s, shorter than any scoring-silence threshold), so the server cannot tell a Pitwall restart from a continuous stream. The agent now generates a random `source_epoch` (UUID hex) for every successful Pitwall socket connection and adds it to the envelope of every forwarded message (`{"protocol", "message_type", "payload", "source_epoch"}`; the payload schemas are unchanged). The server accepts 8-64 characters of `[A-Za-z0-9_-]`, anything else counts as absent. A change of epoch (seen on any message) drops all crossing evidence; the previous scoring frame of another epoch is never used; lap snapshots are trusted only when their epoch equals the epoch of the last scoring frame. A `first_seen` snapshot of a new epoch therefore stays untrusted until a genuine crossing is watched on that epoch. No fake `game_connected=false` is used. **Compatibility and rollout:** servers without this change ignore the extra envelope key (verified: the envelope is read key by key); an agent without it sends no epoch, so scoring, standings and live timing keep working, but its lap checkpoints carry no tyre/fuel provenance (stored as unknown) and its participant flag is never set. Trusted tyre/fuel checkpoints therefore need the updated server **and** the updated Windows agent (next agent release; the version number is not bumped in this PR); deploy the server first (it is backward compatible), then update the agents. Replay files (`tools/replay`) have no epoch and are replayed as old-agent traffic. No change to LMU Pitwall.

**Completion.** When the owner's checkpoint meets a row another observer wrote first, it may complete it only if it describes the same lap record: lap time within 5 ms, equal stop counter, and equal sectors wherever both sides know them. Otherwise nothing is written. Completion fills only missing or unusable values (tyres when the stored snapshot is not complete real data; fuel when the stored pair is not valid; a valid stored level with a missing or non-positive capacity gets only the capacity), never replaces a valid value and never writes NULL or placeholders. An unlocked read ends the common steady state (complete row); a change happens under `SELECT … FOR UPDATE`, so concurrent writers serialise. The lap INSERT and the participant flag share one transaction; the completion UPDATE and the flag share another. A failure between INSERT and completion leaves the first-writer facts and the frozen snapshot repeated by Pitwall completes the row.

**Open to every observer, unchanged:** lap time, sectors, position, gaps, pit state, stop counter, finish status, compound, energy fraction. `damage` is unchanged and remains experimental.

**`has_telemetry`.** `laps.has_telemetry`: trusted own-agent sensor data (tyres and/or fuel) was accepted for that lap. `session_participants.has_telemetry`: trusted own-agent sensor data was **ever** accepted for that participant in the session; it is set only after trusted sensor values were actually persisted (a new row with accepted sensors, or a compatible completion; a checkpoint rejected as incompatible never sets it), by owner snapshots only, never reset, and not a freshness indicator (age is a separate matter). Historical rows keep the flags written before this change (they were set from the raw provider flag by any observer and prove no provenance). Consumers: the API exposes the participant flag as stored (`/api/sessions/{id}/live`, `/api/drivers/{slug}/live`); the pages do not use it; tyre display trust comes from `field_status`, not from this flag.

**Identity findings.** `player_vehicle_id` is `-1` for seconds around session transitions (matches no vehicle) and can be stale in the first frames of a capture (a car of the previous session, for about 20 s in the second race capture). The existing `upsert_participants_on_connection` keeps the first mapping (`COALESCE`), so a stale frame followed by the real one leaves one driver on two slots (reproduced; test `test_stale_player_vehicle_id_cannot_turn_foreign_placeholders_into_owner_data`). The sensor gate no longer trusts the stored mapping alone: foreign placeholders never carry complete real tyres, so no fuel is accepted for the stale slot. What the gate cannot repair: the stale slot keeps the driver, and the correct driver of that slot is refused by the existing identity rules (their agent resolves no session). Fixing that means re-assigning or retracting participant identities, a change of the participant invariants that is **not** part of this change. Alternatives for an explicit decision: (a) attach `driver_id` only after real tyre sensors of that vehicle were seen (identity attached by physical evidence, changes when `is_stintara_driver` appears); (b) drop an agent's earlier mapping when a later frame names another player vehicle in the same continuous observation; (c) add `source_agent_id` to checkpoints and resolve by provenance. Not verified: what `player_vehicle_id` reports for a spectating client, and that all observers use the same `local_vehicle_id` for one car (convergence assumption, #24).

**Not done:** no historical rewrite (no writer is recorded for old rows), no migration. The only protocol change is the additive envelope field `source_epoch`. The persistent wrong participant mapping (stale `player_vehicle_id`, rejected rightful driver) is a separate P1 identity problem, deliberately not repaired here. Real two-observer LMU validation, including an agent connecting mid-lap, is outstanding.

**Performance.** `python -m tools.bench_lap_sensors` (10-car snapshot; 40 warm-up and 300 iterations; loopback PostgreSQL 17 in Docker on a desktop, so noisy: single runs varied by more than the differences below). Medians in ms, before (`8f0acdc`) / after: first insert 46 / 48-54, repeat by owner 46 / 39-45, repeat by observer 38 / 38-43, owner completion 40 / 47-54. No change beyond the noise is established; per snapshot the new path adds at most one unlocked read for the owner's car and, only when it actually changes a row, one short locked transaction.

## Strategy sample provenance (#108; implemented, verified with synthetic PostgreSQL tests only)

A telemetry message carries no vehicle identity: the provider can only say "the player's car". It is stored as a
`strategy_samples` row only while all of the following hold, otherwise it is dropped (fail closed; nothing is
inferred from names, a first participant or `LIMIT 1`):

- the agent's current scoring frame (at most 15 s old, unchanged) names a player vehicle that is a vehicle of that
  frame (no player while spectating, in the garage, in a session transition or after the car vanished);
- the telemetry carries the same Pitwall connection generation (`source_epoch`) as that scoring frame; two agents
  without epochs (legacy) stay comparable, an epoch on one side only does not;
- the participant is the verified player slot itself, bound to the agent's driver, the driver is bound exactly once in
  the session (#63), and the agent is enabled with an open observation of the session;
- the existing telemetry-valid, sampling and track checks, and the telemetry clock inside the window of the current
  scoring frame (not before it by more than 2 s, not ahead of it by more than its age plus 2 s).

Consequences: after a vehicle change to a slot that was never bound to the driver, or while the player vehicle is lost,
no samples are stored. If the unbound slot was only seen between two 1 Hz persistence points, returning to the bound
vehicle resumes them; once the persistence has bound the new slot too, the driver is bound twice (#63) and no samples are
stored for the rest of that session (fail closed, the same ambiguity the public listings already treat as unverified). Driver Live separates **current telemetry** from **last known values**: `strategy` holds the newest stored sample only
if it is at most 15 s old (`FUEL_FRESH_SECONDS`) **and** the agent's current scoring frame still shows that sample's vehicle
as its verified player vehicle; otherwise the same values appear as `strategy_last_known` (with their `recorded_at`)
and the UI shows no live fuel/tyre values. So a sample that is still fresh when the player car is lost is already
"last known". Stored samples are not deleted or corrected. Telemetry or scoring without a clock (`current_et`,
`session_time`) is not attributed (Pitwall delivers both with every message, so this does not affect agent 0.3.1).

Limits (not verified in the field): the provider's behaviour without a player vehicle is known only from its reference
code. Telemetry delayed across a player change cannot be distinguished by the server because messages have no vehicle
identity; the 15 s freshness, the ET lower bound and the epoch check bound but do not exclude this. A complete solution
would need a vehicle identity or lap-start marker in the telemetry message (agent/protocol change, not part of #108).
Pre-race capacity/energy fields deliberately keep reading the latest stored sample of the unambiguous own participant
(historical evidence whose provenance is this contract, shown as race preparation, never as live vehicle telemetry).

## Lap time validity (#101 PR A; schema and readers only, verified with synthetic PostgreSQL tests)

`laps.lap_time_status` is `valid`, `invalid` (the provider reported "no valid time", `-1`) or `unknown`. One constraint
(`ck_laps_time_status`) ties it to `lap_time`: `valid` means a finite positive time, `invalid` and `unknown` mean SQL
`NULL`; no sentinel, NaN or infinity is storable. `lap_completed_et` is a nullable, finite-or-NULL provenance column
(provider lap-completion clock) and never a lap time. Both columns are additive; the default `valid` keeps writers of
earlier versions correct (they only store positive times), a time-less insert without an explicit status fails loudly.
The writer is described in the next section.

Startup migration (`apply_schema`, one transaction, idempotent): `SET LOCAL lock_timeout = '5s'` (a lock that cannot
be taken fails the whole start instead of hanging; the next start retries), the schema script, `migrate_sample_ids`.
The constraints are added `NOT VALID` and validated only when no existing row violates them, so legacy violations
never stop the server from starting; an unvalidated constraint still checks every new and changed row (an update of a
violating legacy row is rejected) and its presence is logged as a warning without values. Operator rule: a production
preflight that finds violating rows pauses the deployment for an owner decision. Readers treat such a row as
`unknown` (`lap_times.effective_status`): Pace, Best and the finish projection use only effective `valid` rows.

Scoring times: new writes store `last_lap_time`/`best_lap_time` only if finite and positive (`-1` becomes NULL), and
every live endpoint (`/api/live`, session live, Driver Live, including the live observation overlay) shows a
non-positive stored or observed value as `null`. Stored legacy `-1` values are not rewritten. Driver Live
`focus.last_lap_status` names the validity of the completed lap's stored checkpoint (`invalid` is shown as "no valid
time", never as a number).

Rollback: a previous image runs against the migrated schema (the old writer stores `valid` rows, the old readers
tolerate NULL times); the lap checkpoints it does not store while running stay gaps. Not part of this PR: agent
protocol, fuel/VE algorithms, backfills.

## Lap checkpoint writer (#101 PR B; verified with synthetic PostgreSQL tests only, no field validation)

Every completed lap (`total_laps > 0`) that a connected agent delivers in a lap snapshot gets exactly one row, with or
without a valid time (`server/app/lap_timing.py`, `store_lap_snapshots`). Laps completed while no agent observed the
car (disconnect, server or agent downtime) are not recorded and never reconstructed: a snapshot only describes the
last completed lap, so the intermediate lap numbers stay missing. The timing group (`lap_time`, `lap_time_status`, `sector1..3`,
`lap_completed_et`) always comes from one snapshot. No time is estimated or derived.

**Completion-clock evidence.** The lap snapshot's `lap_start_et` (sent by the existing agent, now part of the `Lap`
model) is stored as `lap_completed_et`. If one agent saw lap N-1 and lap N of a car on one provider connection, a
reported time is *consistent* when it matches the clock difference within 0.025 s (0.010 s if it repeats the previous
time of lap N-1, as seen by this agent or as stored). This is consistency evidence, not proof. The memory is per agent and runtime only; another `source_epoch` or
none, scoring silence over 5 s, another session, a clock going back, a car missing from scoring or a lap count that
does not continue forgets it.

**New row.** A positive time is stored as `valid`, except when it is not consistent and equals the stored valid time
of lap N-1 within 5 ms: that may be a stale repeat and is stored as `unknown`. Without a positive time the row is
`unknown`. `invalid` is not produced: the current agent turns the provider's `-1` into "no value" (agent field is a
later step of the design).

**Further snapshots.** Only `unknown`/`invalid` can become `valid`, only with consistent evidence and the same stop
counter, and for a row that holds sensor values only if known sectors agree. A `valid` row never changes its timing
group. Context columns keep their first writer. Sensor provenance (#59, below) is unchanged; completion additionally
needs a valid time on both sides, so another observer's row without a time gets no owner sensors (a later step needs
two-agent evidence that completion clocks are comparable). Upgrade and sensor completion are decided on the locked row
and written together. Blocked upgrades, sectors replaced by an upgrade and differing valid times are logged once per
lap, without values.

**Order dependence (accepted).** An unproven time against `unknown`: the first writer decides. Two different valid
times: the first writer stays. The stale check sees only an already stored lap N-1. A server restart or reconnect
removes the evidence for the next lap.

**Rollback** to the previous image keeps the schema and all rows; while it runs, laps without a valid time are not
stored, no upgrades happen and the post-finish exclusion of fuel/VE is absent. Nothing is backfilled.

## Session limits and SessionInfo binding (#20; implemented, synthetic and capture-derived verification only)

**Fault.** A SessionInfo message carries no session identity. On every session change of a real LMU capture (2026-11-11) the new session's first scoring frame arrived 0.3-0.8 s *before* the first SessionInfo of that session, so the session row was created with the value still held from the previous session. A Race inherited the 10.5 (minutes) of the Qualifying, was never corrected, and the projected finish followed the current lap because the "end" lay behind the race clock. The same stale value also made `race_ran_its_course()` report a finished race for any later idle reset.

**Semantics (provider-specific, LMU/Pitwall).** `session_minutes` is the session END on the session clock (the clock of the scoring `session_time`), in minutes - not a configured duration. Observed: Practice 120.5 and 2.5, Qualifying 10.5 (10 minutes plus a 30 s start offset), Race countdown 1.07, 0.0, 2.23 and then 32.23 at green for a 30 minute race; an earlier capture shows 2.6 -> 82.6 for an 80 minute race. During the pre-race period the value is a countdown and jumps to the real end at green. The adapter mapping lives in `session_meta.provider_end_clock_seconds`; other providers return no end clock until their own semantics are defined, so this time semantic is never assumed for another simulator.

**Data model.** `sessions.session_end_et_seconds` (end on the provider's session clock) and `sessions.session_duration_seconds` (configured duration) are separate nullable columns; `session_laps` keeps its meaning. The legacy `session_minutes` column is no longer written and never read; existing rows keep their values untouched (no backfill, no repair of historical sessions, whose values cannot be told apart from stale ones). Each limit dimension is write-once per session, and a session is limited by time or by laps, never both (a SessionInfo carrying both counts as time). **Lap-limit provenance:** `sessions.session_laps_confirmed` (additive, `NOT NULL DEFAULT false`, idempotent `ADD COLUMN IF NOT EXISTS` at startup) marks a `session_laps` value as bound by the rule above. Rows written before it keep their stored value untouched (no backfill, no rewrite of historical race values) but are unverified, so an old value - for example a `999` placeholder - is treated as unknown: it does not count as a race length in `timing.configured_laps`, does not let `race_ran_its_course()` judge a reset as finished, and does not block a confirmed end. All three consumers and `session_meta.merge()` use the single rule `session_meta.trusted_laps()` (a positive integer value with `session_laps_confirmed = true`). A newly confirmed lap limit replaces an unverified legacy value and is then write-once; a confirmed end leaves a legacy lap value as it is. The legacy `session_minutes` column is still never read. Consequence: a lap-limited race that was already stored before this revision loses its configured lap distance and post-finish recognition by laps until a new SessionInfo is confirmed for it (fails towards unknown; false separation is preferred to unsafe lifecycle inference).

**Binding rule (`server/app/session_meta.py`).** A SessionInfo is only a candidate when it arrives. It is committed when the next scoring frame resolves to the very same session that was resolved when it arrived ("bracketing"), that frame is not a session change or clock rollback, the track and the Pitwall connection generation (`source_epoch`) are unchanged, and the candidate is not older than 5 s. The same claim must be bracketed twice in a row. Anything else is dropped; unknown stays unknown. A message that arrives before, after or repeatedly around a session change can therefore never move values into another session. An end is additionally accepted only while the fresh race-control phase is green or full-course-yellow and the end lies ahead of the clock, so the pre-race countdown is never an end. **Evidence generation:** the race-control phase used for session metadata must have been received after the latest boundary of the stream. A boundary is a changed frame (session type, track, clock rollback), another resolved session, another `source_epoch` or a clock rollback of more than 2 s against the previous resolved frame; it sets `meta_phase_floor` and discards the repetition count, the pre-race reference and the previous phase. The general race-control cache is not cleared (it still feeds the track map); only `session_meta.phase_of()` ignores a phase received at or before the floor, so a Qualifying green that is still within the 5 s freshness window can no longer make a Race countdown look like an end. The first resolved frame of a stream is not a boundary (race control seen before it cannot belong to an earlier session of the same runtime state). **Lap limits** need the same evidence as an end (fresh running phase, green or full-course-yellow, at arrival and at confirmation), only for a Race, never in the pre-race period (a timed race reports a countdown of 0 together with a lap placeholder there), and are ignored beside a time end. The evidence class is part of the repeated claim: repetitions made without running-phase evidence do not count towards a confirmation under a running phase. Residual risk, deliberately documented: a lap placeholder reported during a running phase while the time end is momentarily absent cannot be told from a real lap limit and would, once confirmed twice, be write-once; a race-control message of the old session that is delivered after the boundary frame cannot be told from a new one. The configured duration is derived only for a Race, from the last bracketed pre-race countdown value (the reference, `meta_pre`) and the end accepted at green (observed: 2.23 -> 32.23 gives 1800 s, 2.6 -> 82.6 gives 4800 s). The reference must belong to the actual green transition: it is bound to the same confirmed session and the same `source_epoch` (dropped on a session change, a changed frame or a reconnect), it expires 30 s after it was last refreshed, and the session clock of the first frame that enters a timed phase directly after an observed pre-race phase (`green_clock`, taken once and never overwritten) must coincide with the reference end within 5 s, besides the reference end coinciding with its own clock. The green transition is tracked on every resolved scoring frame, with or without a SessionInfo candidate, and a pre-race candidate bracketed by the very frame that turns green is recorded before that frame's transition is evaluated, so it cannot erase it; a candidate that is not bracketed (other session, epoch, track or too old) never becomes or replaces a reference. A stale reference (for example countdown at clock 64, green at 134, end 1934), a missing or delayed transition (race control silent or late) or a foreign session/epoch therefore leaves the duration unknown while the end is still bound independently. The 30 s limit and the 1 Hz persistence of scoring frames make this deliberately strict: it fails towards unknown. Without that reference (for example when joining a running race) the end is known and the duration stays unknown; Practice and Qualifying never derive a duration.

**Agents without `source_epoch`.** Older agents send no connection generation. The epoch check then compares `None` with `None`, so a Pitwall reconnect between two messages cannot be seen directly. The remaining guards still apply unchanged (bracketing by resolved session, two identical claims, the 5 s candidate age, green phase, end ahead of the clock), and a restarted game resets the runtime state. This is weaker evidence than with an epoch and is documented as such; it fails towards "unknown".

**API and UI.** `timing` now carries `elapsed_seconds`, `end_et_seconds`, `remaining_seconds` (end minus clock, never negative), `configured_duration_seconds` and `configured_laps`. `configured_minutes` is removed. The session page shows "Configured distance / duration", the elapsed clock and "Time remaining"; unknown values show a dash. `finish_projection` consumes `remaining_seconds`; its formula is unchanged in this change, and without a bound end a timed race has no projection instead of a wrong one.

**Not part of this change (open).** The finish projection is still a single lap number (`completed + ceil(remaining / pace) + 1`). In the 2026-11-11 race the flag fell at the first crossing of the overall leader after the end (the leader finished at clock 1940.3 s for a 1934 s end; three cars crossed in between and ran one more lap), so a range with a conservative upper bound is the intended direction for strategy planning. Lap-limited races were only tested with synthetic data; no real capture exists.

## Public session visibility (SEC-002)

Active live sessions are public; completed sessions are readable for exactly 168 hours after the server-written `sessions.ended_at` (database clock), unknown completions fail closed, and blocked sessions answer exactly like unknown ids (404). The rule lives in `app/visibility.py` and is applied to history, filters, recent results, session detail, fuel and strategy; all HTTP responses are `Cache-Control: no-store`. Agent ingest is unchanged. Full contract, enforcement points and limits: [SECURITY_VISIBILITY.md](SECURITY_VISIBILITY.md). A future per-user visibility (Public/Team/Private) replaces this module and is not implemented.

## Native LMU shared-memory probe (NAR-002; standalone tool, synthetic verification only)

`tools/lmu_native_probe/` is a standalone, offline diagnostic recorder. It reads LMU's built-in `LMU_Data` mapping
read-only as a shadow source next to the unchanged Pitwall pipeline. It exists to measure whether a native source
could replace Pitwall later.

What stays unchanged:

- The production adapter is still LMU Pitwall.
- The agent, the agent/server protocol, the server and the database are not touched.
- The probe imports nothing from them and has no network code.

What the probe does:

- **Layout:** it pins the x64 layout statically and fails closed on a mismatch.
- **Witness read:** it brackets each copy with a best-effort witness read and records per-source consistency.
- **Vehicles and player:** it tracks vehicles by `mID` and associates the player only when that is unambiguous.
- **Laps:** it detects lap transitions from raw signals without synthesising laps.
- **Capture:** it writes a versioned gzip JSONL capture with checksums and pseudonymised identities.

Format, ABI notes, decisions and the acceptance-criteria status: [LMU_NATIVE_PROBE.md](LMU_NATIVE_PROBE.md).

Runtime behaviour against a real LMU instance is **unverified**. Integrating a native source into the agent would
be a separate architectural decision.
