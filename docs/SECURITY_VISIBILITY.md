# Public session visibility (SEC-002)

Status: implemented on branch `claude/sec-002-session-history-1b88b7`, verified by `tests/test_visibility.py`.
Independent Codex security review of implementation head `622d4dabf8b0de536b7ccfd71b2da56fb944461b` completed with no findings; deployment not performed. Context: SEC-001 / issue #81.

## Product decision (test phase, no user accounts)

1. Actually active live sessions are fully public.
2. Completed sessions stay public for exactly 168 hours (7 days) after their verified completion.
3. Older completed sessions are blocked on every public web and API endpoint.
4. Fuel, VE and strategy are released race information inside that window.
5. Original data is never deleted or modified; only reads are restricted.
6. No user, team or login mechanism is introduced. Future `Public / Team / Private` visibility replaces
   `visibility.py` and is out of scope here.

Agent ingest (`/ws/ingest`, token authentication) is unchanged.

## Design contract

One module, `server/app/visibility.py`, defines the rule; every public read of session data goes through it.

| Question | Decision |
| --- | --- |
| Time source of completion | `sessions.ended_at`. It is written in exactly one place (`lifecycle.complete_if_unobserved`, PostgreSQL `now()`), never from agent-supplied data, so an agent cannot extend or shorten the window. |
| Clock used for "now" | The database clock (`clock_timestamp()`), the same clock that wrote `ended_at`. Injectable in tests as `visibility.db_now`. |
| Boundary | Public while `now - completion < 168 h`. Exactly 168 h is blocked. The cutoff is computed once as an absolute instant and compared as `timestamptz`; `interval '7 days'` is deliberately not used, because it is calendar based and shifts across DST. |
| Active live session | `status='live'` with an unended observation seen within `SESSION_TIMEOUT_SECONDS` (default 120 s). Always public, regardless of start time. |
| Stale live row (cleanup did not run, outage) | Treated as complete with `sessions.last_seen_at` as completion time. It is public for 168 h after its last sign of life and then blocked, so a stale `live` row can never stay public forever. |
| Unknown completion (`complete` without `ended_at`, unknown status) | Blocked (fail closed). Legacy rows need an `ended_at` backfill by the operator to become visible; nothing is guessed. |
| Completion in the future | Blocked beyond a 5 minute skew tolerance. |
| Session transitions | `LIVE → COMPLETE` sets `ended_at` and starts the window. A completed session can never be re-attached (`attach_observation` refuses it), so it cannot become live again to escape the window. A reconnect inside the timeout reuses the same session. |
| Response for blocked sessions | `404 session not found`, byte-identical to a non-existent id (no enumeration). |
| Cache rule | `Cache-Control: no-store` on every HTTP response (middleware). |

### Enforcement points

| Endpoint | Rule |
| --- | --- |
| `GET /api/sessions/history`, `/history/filters`, `/recent-results` | `visible_sql` in every query, parameters `$1..$3`; pagination, cursor and filters only add conditions, so they cannot widen the window. Filter options list only values of public sessions. |
| `GET /api/sessions/{id}/live` | Session row must be visible, else 404. Previous/next navigation references are joined only when that neighbour is itself public. |
| `GET /api/sessions/{id}/participants/{pid}/fuel`, `/strategy` | Same session predicate in the participant lookup; 404 otherwise. |
| `GET /api/sessions/{id}/vehicles` | Runtime-only, answers only for a session with a fresh observation; unchanged. |
| `GET /api/sessions/live`, `/api/live`, `/api/drivers/{slug}/live`, `/prerace` | Only sessions with a fresh (15 s) observation; always inside the contract. A driver appears only through the verified binding `VERIFIED_BINDING_SQL` (enabled agent of that driver with a fresh, not ended observation of the session); see "Verified drivers on live cards". |
| `GET /live/{slug}` | `307` to `/drivers/{slug}/live` without a database read; identical for known and unknown slugs (no enumeration). |
| `GET /sessions/{id}/live` (HTML shell) | Carries no session data (only the requested id); not gated so it needs no database. The page handles a 404 from the API. |

### Public fields

* Session (`/api/sessions/{id}/live`): unchanged contract (`id, track_name, session_type, simulator_provider, started_at,
  last_seen_at, status, session limits, weather, race_id, event_id, previous/next_session`). `race_id`/`event_id` are the
  established chain-navigation contract (#43) and stay; they are opaque ids and give access to nothing.
* Participants: `driver_id` is removed (internal id; `driver_slug` remains).
* Driver live: `driver` is `{slug, display_name}` (no internal id); `session` is the allowlist
  `{id, track_name, session_type, simulator_provider, started_at, status, weather}` instead of `SELECT s.*`;
  `strategy` omits `id` and `session_participant_id`.
* Fuel / strategy: released race information inside the window (decision 4).
* Live sessions (`/api/sessions/live`): `id, track_name, session_type, simulator_provider, started_at,
  participant_count, verified_drivers`. `verified_drivers` (#70, additive) is a list of `{slug, display_name}` only.

### Verified drivers on live cards (#70, MVP variant A1)

Owner decision 2026-12-06: the home page may show the already public `{slug, display_name}` of a Stintara driver on
the card of the live session that driver's agent currently observes. Nothing new is published: `/api/live` and Driver
Live already expose the same driver-to-live-session mapping; the card only makes it easier to find. There is no
per-driver opt-in yet (variant A2, a separate decision with a migration); a broader visibility and consent model is
required before a public release.

* Source: only the token-authenticated agent binding. A driver is listed while an **enabled** agent of that driver
  holds a not ended observation of the session seen within 15 s and the driver is bound to exactly one participant of
  it. Participant display names never produce a chip.
* Fail-closed: a driver bound to two or more participants of one session (#63) is omitted; stale (> 15 s) or ended
  observations and disabled agents remove the chip at the next poll. A session without a verified binding shows none.
* One shared predicate (`VERIFIED_BINDING_SQL`) serves `/api/live`, Driver Live, the pre-race evidence and the cards,
  so the rules cannot drift. `enabled` is now part of it everywhere: a disabled agent whose socket is still open no
  longer keeps its driver visible in `/api/live` or Driver Live (previously `enabled` was checked only at connect).
* Both public driver-to-session listings, `/api/live` and the cards, add the uniqueness rule (`PUBLIC_BINDING_SQL`):
  an ambiguous driver is omitted from both (new for `/api/live`, which listed one row per bound participant). Driver
  Live and the pre-race evidence keep following such a session with their unchanged ambiguity handling (no focus, no
  evidence), so a driver's own view does not go offline for the rest of a session in which #63 occurred.
* No history: only live sessions inside the 15 s window are concerned; completed sessions and SEC-002 are unchanged.

### Frontend

`session.html` treats HTTP 404 as final: polling stops and a "Session not available" panel links to the history and
the home page. History and home only list public sessions, so their links cannot point at expired sessions.

## Known limits

* Within a request, the visibility check and the following reads are not one snapshot; an expiry in those milliseconds
  can release one last response. Acceptable for a time window of days.
* Participants of expired sessions remain in the database and in the Drivers' own historical data; only HTTP access is
  restricted.
* The static HTML shells and `/health` are public by design.
