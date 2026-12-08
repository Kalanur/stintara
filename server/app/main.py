from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

import asyncpg
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import ValidationError

from . import agent_compat, history, session_meta, track_repo, visibility
from .build import APP_VERSION, build_info, inject_build_label
from .chain import CHAIN_COLUMNS, chain_joins, pop_chain
from .domain import sample_due
from .driver_live import focus_block
from .fuel import FUEL_FRESH_SECONDS, fuel_report
from .interval_history import current_pairs
from .interval_history import observe as observe_intervals
from .lap_sensors import (
    CROSSING_MAX_GAP_S,
    accepted_sensors,
    observe_crossing,
    owns_sensor_fields,
)
from .lap_times import effective_status, positive_finite_sql, scoring_time, valid_pace_times
from .lap_timing import forget_discontinuities, initial_group, observe_lap, plan_amendment
from .lifecycle import end_observation, expire_observations, resolve_session
from .lmu_resources import energy_diagnostics, lmu_resources, pit_settings
from .migrations import migrate_sample_ids
from .prerace import plan_prerace, prerace_evidence
from .protocol import PAYLOADS, Hello, Lap, Vehicle, Wheel
from .resource_strategy import finish_projection, fraction, lap_fraction, plan_resources
from .secrets import read_secret
from .timing import field_status, newest_scoring, newest_state, project_timing, session_timing
from .trackmap import (
    TrackModel,
    TrackStore,
    attach_track,
    feed_race_control,
    feed_scoring,
    next_sample_seq,
    static_track_map_payload,
    track_key,
    track_map_payload,
    vehicles_payload,
)
from .uuid7 import uuid7
from .weather import normalize_weather

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "localhost")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.environ.get("POSTGRES_DB", "stintara")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "stintara")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SCHEMA_FILE = Path(__file__).resolve().parent.parent / "db" / "schema.sql"
# A lock that cannot be taken within this time fails the startup migration (and with it the whole transaction)
# instead of hanging behind, for example, a running dump; the next start retries the idempotent migration.
STARTUP_LOCK_TIMEOUT = "5s"


async def apply_schema(conn) -> None:
    """The idempotent startup migration, atomic: everything or nothing."""
    async with conn.transaction():
        await conn.execute(f"SET LOCAL lock_timeout = '{STARTUP_LOCK_TIMEOUT}'")
        await conn.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
        await migrate_sample_ids(conn)
        pending = await conn.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE conrelid='laps'::regclass AND NOT convalidated")
    if pending:   # legacy rows violate a lap constraint: it guards new rows, validation waits for an operator decision
        logger.warning("laps constraint(s) not validated because existing rows violate them: %s", pending)

ENERGY_CHECKPOINT_MAX_AGE_SECONDS = 5
SESSION_TIMEOUT_SECONDS = int(os.environ.get("SESSION_TIMEOUT_SECONDS", "120"))
if SESSION_TIMEOUT_SECONDS < 15:
    raise ValueError("SESSION_TIMEOUT_SECONDS must be at least 15")
active_agents: set[str] = set()
ingest_lock = asyncio.Lock()
logger = logging.getLogger("stintara.ingest")
# Operator-channel diagnostics about agent connections (version, capabilities, received source_epoch). A separate
# logger so that invalid-message accounting stays unchanged; INFO is visible even without logging configuration.
agent_logger = logging.getLogger("stintara.agent")
agent_logger.setLevel(logging.INFO)
if not logging.getLogger().handlers and not agent_logger.handlers:
    _agent_handler = logging.StreamHandler()
    _agent_handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    agent_logger.addHandler(_agent_handler)
MAX_INVALID_PAYLOADS = 10
INVALID_PAYLOAD_WINDOW_SECONDS = 60


def log_invalid(agent_key, kind, exc, code=None, reason=None):
    fields = {name for model in (*PAYLOADS.values(), Hello, Vehicle, Lap, Wheel) for name in model.model_fields}
    errors = []
    if isinstance(exc, ValidationError):
        for error in exc.errors(include_input=False, include_context=False, include_url=False)[:5]:
            errors.append({"field": [part if isinstance(part, int) or part in fields else "?"
                                      for part in error["loc"][:6]], "type": error["type"]})
    logger.warning(json.dumps({"event": "invalid_ingest_message", "agent_id": agent_key,
                              "message_type": kind, "error_class": type(exc).__name__,
                              "validation": errors, "close_code": code, "close_reason": reason}))


def log_agent(event, agent_key, **fields):
    """Operator-channel diagnostics about one agent connection. Only validated, bounded values; no payloads, tokens
    or free text from the peer. A restriction (no usable source_epoch) is a warning, everything else is info."""
    restricted = (fields.get("verdict") in ("not_received", "inconsistent")
                  or "limitations" in fields and bool(fields["limitations"])
                  or fields.get("compat_status") == "unknown_legacy"
                  or fields.get("epoch_valid", 0) > 0 and fields.get("epoch_missing", 0) + fields.get("epoch_invalid", 0) > 0)
    agent_logger.log(logging.WARNING if restricted else logging.INFO,
               json.dumps({"event": event, "agent_id": agent_key, **fields}))


def vehicle_identity(row):
    # Legacy storage/API fields remain compatible. Pitwall mVehicleName is an
    # entry/livery label, not a reliable vehicle model or manufacturer.
    return {"entry_name": row.get("car_name"), "vehicle_class": row.get("car_class"),
            "vehicle_model": None, "manufacturer": None}


@asynccontextmanager
async def lifespan(app):
    await bootstrap()
    cleanup = asyncio.create_task(cleanup_sessions())
    try:
        yield
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        if pool:
            await pool.close()


app = FastAPI(title="Stintara", version=APP_VERSION, lifespan=lifespan)
pool: asyncpg.Pool | None = None

# Per-agent runtime state. PostgreSQL remains the source of persisted history.
runtime: dict[str, dict[str, Any]] = {}
track_store = TrackStore()  # hot cache of learned geometry; PostgreSQL (track_geometries) is the durable source
track_lock = asyncio.Lock()  # serialises persistence of shared track models within this process
TRACK_STORE_RETRY_SECONDS = 30.0
TRACK_STORE_CONFLICT_RETRY_SECONDS = 5.0


async def sync_track_store(state):
    """Lazily load a known track from PostgreSQL and persist a closed one. Never raises into message handling."""
    model, key = state.get("track_model"), state.get("track_key")
    if pool is None or model is None or key is None or model.persist_blocked:
        return
    sector_stale = (model.complete and model.stored and model.sector_boundaries() is not None
                    and model.sector_snapshot() != model.stored_sectors)
    if model.store_checked and not (model.complete and not model.stored) and not sector_stale:
        return
    now = time.monotonic()
    if now < model.store_retry_at:
        return
    async with track_lock:
        try:
            async with pool.acquire() as conn:
                if not model.store_checked:
                    record = await track_repo.load_geometry(conn, key)
                    if record is not None and not model.complete:
                        model.adopt(record)
                    model.store_checked = True
                if model.complete and not model.stored:
                    outcome, canonical = await track_repo.save_geometry(conn, key, model)
                    if outcome in (track_repo.SAVED, track_repo.EXISTING):
                        if canonical["points"] != model.points:   # another writer's lap is canonical
                            model.adopt(canonical)
                        model.stored, model.stored_sectors = True, model.sector_snapshot()
                    elif outcome == track_repo.INCOMPATIBLE:
                        model.persist_blocked = "schema"        # stable: never overwritten, never retried per message
                    elif outcome == track_repo.INVALID:
                        model.persist_blocked = "invalid"
                    else:                                       # concurrent change: a later attempt may succeed
                        model.store_retry_at = now + TRACK_STORE_CONFLICT_RETRY_SECONDS
                elif (model.complete and model.sector_boundaries() is not None
                      and model.sector_snapshot() != model.stored_sectors):
                    if await track_repo.save_sectors(conn, key, model):
                        model.stored_sectors = model.sector_snapshot()
                    else:                                       # row gone or of another schema: no per-message retries
                        model.store_retry_at = now + TRACK_STORE_RETRY_SECONDS
        except Exception as exc:
            model.store_retry_at = now + TRACK_STORE_RETRY_SECONDS
            logger.warning(json.dumps({"event": "track_geometry_sync_failed", "error_class": type(exc).__name__}))


async def stored_track_model(conn, provider, name, length):
    """Static geometry for a session without live runtime state. Read-only; unknown stays unknown.

    Only what PostgreSQL holds and validates counts: a complete geometry that merely exists in the hot cache (not
    saved, or blocked by an incompatible schema) is never presented as a stored track.
    """
    key = track_key(provider, name, length)
    if key is None:
        return None
    record = await track_repo.load_geometry(conn, key)
    if record is None:
        return None
    model = TrackModel(record["length_m"])
    model.adopt(record)
    return model


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def decode_message(raw):
    def reject_nonfinite(value):
        raise ValueError("Non-finite JSON number")
    return json.loads(raw, parse_constant=reject_nonfinite)


async def create_db_pool() -> asyncpg.Pool:
    kwargs: dict[str, Any] = {"min_size": 1, "max_size": 10}
    if DATABASE_URL:
        return await asyncpg.create_pool(DATABASE_URL, **kwargs)
    return await asyncpg.create_pool(
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        database=POSTGRES_DB,
        user=POSTGRES_USER,
        password=POSTGRES_PASSWORD,
        **kwargs,
    )


async def bootstrap() -> None:
    global pool, POSTGRES_PASSWORD
    agent_token = read_secret("BOOTSTRAP_AGENT_TOKEN", "BOOTSTRAP_AGENT_TOKEN_FILE")
    if "BOOTSTRAP_AGENT_TOKEN_FILE" not in os.environ:
        agent_token = agent_token.strip()  # Preserve environment-only behavior.
    if not agent_token.strip() or agent_token.strip().startswith(("change-", "replace-")):
        raise ValueError("Configure BOOTSTRAP_AGENT_TOKEN; default/placeholder tokens are rejected")
    if not DATABASE_URL:
        POSTGRES_PASSWORD = read_secret("POSTGRES_PASSWORD", "POSTGRES_PASSWORD_FILE", POSTGRES_PASSWORD)
        if not POSTGRES_PASSWORD or POSTGRES_PASSWORD.startswith(("change-", "replace-")):
            raise ValueError("Configure POSTGRES_PASSWORD or DATABASE_URL")
    driver_slug = os.environ.get("BOOTSTRAP_DRIVER_SLUG", "driver").strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", driver_slug):
        raise ValueError("BOOTSTRAP_DRIVER_SLUG must contain lowercase letters, digits and hyphens")
    last_error: Exception | None = None
    for attempt in range(1, 31):
        try:
            pool = await create_db_pool()
            break
        except Exception as exc:
            last_error = exc
            if attempt == 30:
                raise
            await asyncio.sleep(2)
    if pool is None:
        raise RuntimeError("database connection failed") from last_error
    async with pool.acquire() as conn:
        await apply_schema(conn)
        driver_name = os.environ.get("BOOTSTRAP_DRIVER_NAME", "Stintara Driver")
        driver_slug = os.environ.get("BOOTSTRAP_DRIVER_SLUG", "driver").strip().lower()
        agent_name = os.environ.get("BOOTSTRAP_AGENT_NAME", "gaming-pc")

        driver = await conn.fetchrow("SELECT id FROM drivers WHERE slug=$1", driver_slug)
        if not driver:
            driver_id = uuid7()
            await conn.execute(
                "INSERT INTO drivers(id,slug,display_name) VALUES($1,$2,$3)",
                driver_id, driver_slug, driver_name,
            )
        else:
            driver_id = driver["id"]
            await conn.execute("UPDATE drivers SET display_name=$2, updated_at=now() WHERE id=$1", driver_id, driver_name)

        agent = await conn.fetchrow("SELECT id FROM agents WHERE name=$1", agent_name)
        if not agent:
            await conn.execute(
                "INSERT INTO agents(id,driver_id,name,token_sha256) VALUES($1,$2,$3,$4)",
                uuid7(), driver_id, agent_name, token_hash(agent_token),
            )
        else:
            await conn.execute(
                "UPDATE agents SET driver_id=$2, token_sha256=$3, enabled=true WHERE id=$1",
                agent["id"], driver_id, token_hash(agent_token),
            )


async def cleanup_sessions():
    while True:
        async with ingest_lock:
            async with pool.acquire() as conn, conn.transaction():
                await expire_observations(conn, SESSION_TIMEOUT_SECONDS)
            now = time.monotonic()
            for key in list(runtime):
                if now - runtime[key].get("last_scoring_at", now) > SESSION_TIMEOUT_SECONDS:
                    runtime.pop(key, None)
        await asyncio.sleep(5)


@app.middleware("http")
async def no_store(request, call_next):
    """One cache rule for every HTTP response (SEC-002): public data is never cacheable by browsers or proxies, so
    a session that leaves the public window disappears at once. Websocket ingest is not affected."""
    response = await call_next(request)
    for name, value in visibility.cache_headers().items():
        response.headers.setdefault(name, value)
    return response


@app.exception_handler(Exception)
async def unhandled_error(request, exc):
    """Starlette's outermost ServerErrorMiddleware builds the 500 for an exception that escaped every middleware, so
    the no_store middleware above never sees that response. Handling it here (this handler is run by that
    middleware) keeps the cache rule on error responses; the body is fixed, never derived from the exception."""
    return PlainTextResponse("Internal Server Error", status_code=500, headers=visibility.cache_headers())


async def public_window(conn) -> visibility.Window:
    return await visibility.current_window(conn, SESSION_TIMEOUT_SECONDS)


def public_driver(row) -> dict[str, Any]:
    """Allowlist: the internal driver id is never part of a public response."""
    return {"slug": row["slug"], "display_name": row["display_name"]}


STRATEGY_INTERNAL_COLUMNS = ("id", "session_participant_id")


def slug_state_binding(driver_slug, session_id, states, now):
    """Local vehicle ids that EVERY fresh scoring frame of this driver's agents in the session verifies as the player vehicle.

    Conservative: a frame without a verified player vehicle, or from a connection (source epoch) newer than its last
    scoring frame, cancels the binding; several agents must agree (intersection). A retained, disconnected state does
    not count once its scoring is older than FUEL_FRESH_SECONDS.
    """
    slots = None
    for state in states:
        if (state.get("driver_slug") == driver_slug and state.get("session_id") == session_id
                and now - state.get("last_scoring_at", -1e9) < FUEL_FRESH_SECONDS):
            slot = verified_player_slot(state, state.get("source_epoch"))
            found = set() if slot is None else {slot}
            slots = found if slots is None else slots & found
    return slots or set()


def driver_strategy_blocks(row, verified_slots):
    """Driver Live strategy semantics (#108). `strategy` is CURRENT telemetry only: a sample of the last
    FUEL_FRESH_SECONDS whose vehicle the agent's current scoring frame still shows as its player vehicle. Anything
    else the participant has stored is `strategy_last_known` (its `recorded_at` says when): never presented as live."""
    if not row:
        return {"strategy": None, "strategy_last_known": None}
    row = dict(row)
    vehicle, age = row.pop("sample_vehicle_id", None), row.pop("sample_age_s", None)
    block = public_strategy(row)
    current = age is not None and age <= FUEL_FRESH_SECONDS and vehicle in verified_slots
    return {"strategy": block if current else None, "strategy_last_known": None if current else block}


def public_strategy(row) -> dict[str, Any] | None:
    """The latest sample of the own participant (fuel, tyres, temperatures: public race information in the test
    phase) without row identifiers."""
    return {k: v for k, v in dict(row).items() if k not in STRATEGY_INTERNAL_COLUMNS} if row else None


SESSION_NOT_FOUND = "session not found"   # blocked and non-existent sessions are indistinguishable


@app.get("/health")
async def health() -> dict[str, str]:
    assert pool
    async with pool.acquire() as conn:
        await conn.fetchval("SELECT 1")
    return {"status": "ok", **build_info()}


@app.get("/", response_class=HTMLResponse)
async def frontpage() -> HTMLResponse:
    return HTMLResponse(inject_build_label((STATIC_DIR / "index.html").read_text(encoding="utf-8")))


@app.get("/history", response_class=HTMLResponse)
async def history_page() -> HTMLResponse:
    return HTMLResponse(inject_build_label((STATIC_DIR / "history.html").read_text(encoding="utf-8")))


@app.get("/drivers/{slug}/live", response_class=HTMLResponse)
async def driver_live_page(slug: str) -> HTMLResponse:
    html = (STATIC_DIR / "live.html").read_text(encoding="utf-8")
    html = html.replace("__WEATHER_UI__", (STATIC_DIR / "weather.js").read_text(encoding="utf-8"))
    html = html.replace("/*__PRERACE_UI__*/", (STATIC_DIR / "prerace.js").read_text(encoding="utf-8"))
    return HTMLResponse(inject_build_label(html.replace("__DRIVER_SLUG__", json.dumps(slug).replace("<", "\\u003c"))))


@app.get("/live/{slug}")
async def driver_live_alias(slug: str) -> RedirectResponse:
    """Short link to Driver Live (#70). No database read: known and unknown slugs get the same redirect, so the
    status code never reveals whether a driver exists."""
    return RedirectResponse(f"/drivers/{quote(slug, safe='')}/live", status_code=307)


# Verified driver binding (#70), the one rule behind /api/live, Driver Live, the pre-race evidence and the
# verified_drivers of /api/sessions/live. Participant `sp` of live session `s` counts as driven by the Stintara driver
# sp.driver_id only while an *enabled*, token-authenticated agent of that very driver holds a fresh (<= 15 s), not
# ended observation of `s`. A display name never establishes a binding; a disabled agent never keeps one alive
# (enabled is otherwise checked only when an agent connects). Freshness is the same window as SESSION_LIVE_SQL.
LIVE_FRESHNESS_SQL = "o.ended_at IS NULL AND o.last_seen_at > now() - interval '15 seconds'"
VERIFIED_BINDING_SQL = f"""s.status='live' AND EXISTS (
    SELECT 1 FROM session_observations o JOIN agents a ON a.id=o.agent_id
    WHERE o.session_id=s.id AND a.driver_id=sp.driver_id AND a.enabled AND {LIVE_FRESHNESS_SQL})"""
# Public driver<->session listings (/api/live and the live cards) additionally require the binding to be unambiguous:
# a driver bound to more than one participant of the session (#63, e.g. a stale player_vehicle_id) is not listed at
# all (fail-closed, the same rule as store_lap_snapshots' `mapped == 1`). Driver Live and the pre-race evidence keep
# following such a session and handle the ambiguity themselves (no focus, no evidence), so the driver's own view does
# not go offline for the rest of a session in which #63 occurred.
PUBLIC_BINDING_SQL = f"""{VERIFIED_BINDING_SQL} AND (
    SELECT count(*) FROM session_participants same WHERE same.session_id=s.id AND same.driver_id=sp.driver_id) = 1"""


def overlay_value(key, value):
    """Live scoring value as shown to clients; the provider's `-1`/0 "no time" sentinel never leaves the server (#101)."""
    return scoring_time(value) if key in ("last_lap_time", "best_lap_time") else value


async def get_live_rows(slug: str | None = None) -> list[dict[str, Any]]:
    assert pool
    query = f"""
        SELECT s.id AS session_id, s.session_type, s.track_name, s.track_length_m,
               s.started_at, d.slug, d.display_name,
               sp.position, sp.total_laps, {positive_finite_sql('sp.last_lap_time', 'last_lap_time')},
               {positive_finite_sql('sp.best_lap_time', 'best_lap_time')},
               sp.car_name, sp.car_class, sp.in_pits
          FROM sessions s
          JOIN session_participants sp ON sp.session_id=s.id
          JOIN drivers d ON d.id=sp.driver_id
         WHERE {PUBLIC_BINDING_SQL}
    """
    args: list[Any] = []
    if slug is not None:
        query += " AND d.slug=$1"
        args.append(slug.lower())
    query += " ORDER BY s.started_at DESC"
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, *args)
    result = [dict(r) for r in rows]
    for row in result:
        for state in runtime.values():
            if state.get("session_id") == row["session_id"] and state.get("driver_slug") == row["slug"]:
                scoring = state.get("scoring", {})
                vehicle = next((v for v in scoring.get("vehicles", []) if v["id"] == scoring.get("player_vehicle_id")), None)
                if vehicle:
                    for key in ("position", "total_laps", "last_lap_time", "best_lap_time", "car_name", "in_pits"):
                        row[key] = overlay_value(key, vehicle.get(key))
    for row in result:
        row.update(vehicle_identity(row))
    return result


@app.get("/api/live")
async def api_live() -> list[dict[str, Any]]:
    return await get_live_rows()


@app.get("/sessions/{session_id}/live", response_class=HTMLResponse)
async def session_live_page(session_id: UUID) -> HTMLResponse:
    html = (STATIC_DIR / "session.html").read_text(encoding="utf-8")
    html = html.replace("__WEATHER_UI__", (STATIC_DIR / "weather.js").read_text(encoding="utf-8"))
    html = html.replace("/*__PRERACE_UI__*/", (STATIC_DIR / "prerace.js").read_text(encoding="utf-8"))
    return HTMLResponse(inject_build_label(html.replace("__SESSION_ID__", json.dumps(str(session_id)))))


# Freshness describes the observation feed, not whether a race is finished.
SESSION_LIVE_SQL = f"""s.status='live' AND EXISTS (
    SELECT 1 FROM session_observations o WHERE o.session_id=s.id AND {LIVE_FRESHNESS_SQL})"""


# Per live session: the drivers of PUBLIC_BINDING_SQL (the same rows /api/live lists), ordered by slug. Being
# unambiguous, each driver has exactly one row per session; only the public driver fields leave the database.
LIVE_CARD_DRIVERS_SQL = f"""
    SELECT json_agg(json_build_object('slug', d.slug, 'display_name', d.display_name) ORDER BY d.slug)
    FROM session_participants sp JOIN drivers d ON d.id=sp.driver_id
    WHERE sp.session_id=s.id AND {PUBLIC_BINDING_SQL}"""


@app.get("/api/sessions/live")
async def api_live_sessions() -> list[dict[str, Any]]:
    assert pool
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT s.id, s.track_name, s.session_type, s.simulator_provider, s.started_at,
                   (SELECT count(*) FROM session_participants p WHERE p.session_id=s.id) AS participant_count,
                   ({LIVE_CARD_DRIVERS_SQL}) AS verified_drivers
            FROM sessions s WHERE {SESSION_LIVE_SQL} ORDER BY s.started_at DESC, s.id
        """)
    return [{**dict(row), "verified_drivers": [public_driver(d) for d in json.loads(row["verified_drivers"] or "[]")]}
            for row in rows]


@app.get("/api/sessions/history")
async def api_sessions_history(
        session_type: str | None = Query(None, min_length=1, max_length=128),
        provider: str | None = Query(None, min_length=1, max_length=64),
        track: str | None = Query(None, min_length=1, max_length=256),
        status: str | None = Query(None, pattern="^(live|complete)$"),
        limit: int = Query(history.HISTORY_DEFAULT_LIMIT, ge=1, le=history.HISTORY_MAX_LIMIT),
        cursor: str | None = Query(None, min_length=1, max_length=512)) -> dict[str, Any]:
    assert pool
    if cursor is not None:
        try:
            history.decode_cursor(cursor)
        except ValueError:
            raise HTTPException(422, "invalid cursor") from None
    async with pool.acquire() as conn:
        return await history.query_sessions(conn, await public_window(conn), session_type=session_type,
                                            provider=provider, track=track, status=status, limit=limit, cursor=cursor)


@app.get("/api/sessions/history/filters")
async def api_sessions_history_filters() -> dict[str, list[str]]:
    assert pool
    async with pool.acquire() as conn:
        return await history.filter_options(conn, await public_window(conn))


@app.get("/api/sessions/recent-results")
async def api_recent_results() -> dict[str, Any]:
    assert pool
    async with pool.acquire() as conn:
        return await history.query_sessions(conn, await public_window(conn), limit=history.RECENT_RESULTS_LIMIT,
                                            recent=True)


def stored_field_status(row):
    """Tyre/damage as of the latest persisted completed-lap checkpoint."""
    def decoded(value):
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return None
        return value
    damage, wheels = decoded(row.pop("lap_damage", None)), decoded(row.pop("tyre_snapshot", None))
    dents = damage.get("dent_severity") if isinstance(damage, dict) else None
    return field_status(row.pop("compound_front", None), wheels if isinstance(wheels, list) else None, dents)


def spectator_participants(rows, session_id, live, states, now, session_type=None):
    """Overlay one newest fresh observation; never combine different sessions by names."""
    participants = [dict(row) for row in rows]
    state = newest_state(session_id, live, states, now)
    scoring = state.get("scoring", {})
    snapshots = state.get("snapshots", {}) if now - state.get("snapshots_at", -1e9) < 30 else {}
    vehicles = {v["id"]: v for v in scoring.get("vehicles", [])}
    measured = current_pairs(state, session_id, now) if state else {}
    for p in participants:
        vehicle = vehicles.get(p["local_vehicle_id"])
        if vehicle:
            for key in ("position", "total_laps", "last_lap_time", "best_lap_time", "in_pits"):
                p[key] = overlay_value(key, vehicle.get(key))
            p["gap_to_leader"] = vehicle.get("time_behind_leader")
            p["laps_behind_leader"] = vehicle.get("laps_behind_leader")
            if p["local_vehicle_id"] in measured:
                p["history_interval"] = measured[p["local_vehicle_id"]]
        elif scoring:
            # Retain the recorded participant, but never mix old gaps into this observation.
            p["gap_to_leader"] = p["laps_behind_leader"] = None
        p.update(vehicle_identity(p))
        status = stored_field_status(p)
        snap = snapshots.get(p["local_vehicle_id"])
        if snap and snap.get("has_telemetry"):
            # Fresher than the lap checkpoint; same fields, same semantics.
            status = field_status(snap.get("tire_compound_front_name"),
                                  snap.get("wheels"),
                                  (snap.get("damage") or {}).get("dent_severity"))
        p.update(status)
        if "sector_lap_time" in p:      # validity of the lap the sectors belong to; its time is not repeated here
            time_value = p.pop("sector_lap_time")
            if p["sector_lap_number"] is not None:
                p["sector_lap_status"] = effective_status({"lap_time": time_value,
                                                           "lap_time_status": p["sector_lap_status"]})
    project_timing(participants, session_type)
    for p in participants:
        p.pop("history_interval", None)     # internal evidence for project_timing, not part of the API
    return sorted(participants, key=lambda p: (p["position"] is None,
                                              p["position"] or 0, str(p["id"])))


@app.get("/api/sessions/{session_id}/live")
async def api_session_live(session_id: UUID) -> dict[str, Any]:
    assert pool
    async with pool.acquire() as conn:
        window = await public_window(conn)
        session = await conn.fetchrow(f"""SELECT s.id, s.track_name, s.session_type,
            s.simulator_provider, s.started_at, s.last_seen_at, s.status,
            s.session_laps, s.session_laps_confirmed, s.session_end_et_seconds, s.session_duration_seconds, s.weather, s.track_length_m, ({SESSION_LIVE_SQL}) AS live,
            {CHAIN_COLUMNS}
            FROM sessions s {chain_joins(2)} WHERE s.id=$1 AND {visibility.visible_sql("s", 2)}""",
                                      session_id, *window.args())
        if not session:
            raise HTTPException(404, SESSION_NOT_FOUND)
        participants = await conn.fetch(f"""
            SELECT p.id, d.slug AS driver_slug, p.local_vehicle_id,
                   p.display_name, p.team_name, p.car_name, p.car_class,
                   CASE WHEN p.provider='lmu' THEN NULL ELSE p.car_number END AS car_number,
                   p.position, p.total_laps, {positive_finite_sql('p.last_lap_time', 'last_lap_time')},
                   {positive_finite_sql('p.best_lap_time', 'best_lap_time')}, p.in_pits,
                   p.pitstops, p.finish_status, p.has_telemetry, pit.last_pit_lap,
                   p.gap_to_leader, p.laps_behind_leader,
                   lap.lap_number AS sector_lap_number, lap.sector1, lap.sector2, lap.sector3,
                   lap.lap_time AS sector_lap_time, lap.lap_time_status AS sector_lap_status,
                   lap.compound_front, lap.tyre_snapshot, lap.damage AS lap_damage
            FROM session_participants p LEFT JOIN drivers d ON d.id=p.driver_id
            LEFT JOIN LATERAL (
                SELECT lap_number,lap_time,lap_time_status,sector1,sector2,sector3,compound_front,
                       tyre_snapshot,damage FROM laps
                WHERE session_participant_id=p.id AND lap_number > 0
                ORDER BY lap_number DESC LIMIT 1
            ) lap ON true
            LEFT JOIN LATERAL (
                SELECT max(lap_number) AS last_pit_lap FROM (
                    SELECT lap_number,pitstops,
                           max(pitstops) OVER (ORDER BY lap_number
                               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS previous_max
                    FROM laps WHERE session_participant_id=p.id AND lap_number > 0 AND pitstops >= 0
                ) history WHERE pitstops > previous_max
            ) pit ON true
            WHERE p.session_id=$1
        """, session_id)
    data = pop_chain(dict(session))
    data["weather"] = normalize_weather(data.get("weather"), data.get("simulator_provider"))
    live = data.pop("live")
    track_length = data.pop("track_length_m", None)
    now = time.monotonic()
    states = list(runtime.values())
    projected = spectator_participants(participants, session_id, live, states, now, data.get("session_type"))
    state = newest_state(session_id, live, states, now)
    if state:
        track_map = track_map_payload(state, projected, now)
    else:
        # No fresh observation: only the static, persisted geometry can be shown; never positions or flags.
        async with pool.acquire() as conn:
            stored = await stored_track_model(conn, data.get("simulator_provider"), data.get("track_name"), track_length)
        track_map = static_track_map_payload(stored)
    return {"session": data, "live": live,
            "timing": session_timing(data, newest_scoring(session_id, live, states, now)),
            "participants": projected,
            # Dynamic state is read-only runtime state of the newest fresh observation and never persisted.
            "track_map": track_map}


@app.get("/api/sessions/{session_id}/vehicles")
async def api_session_vehicles(session_id: UUID) -> JSONResponse:
    """Lightweight runtime-only vehicle positions for the Track Map. Never touches PostgreSQL.

    Reads the same in-memory state as `track_map` of the full /live payload, so it exposes nothing new; it is as
    public as /live. Only a fresh runtime observation of exactly this session answers with vehicles. A session
    without one (historical, unknown id, no agent) is reported `live: false` and carries no positions.
    """
    now = time.monotonic()
    state = newest_state(session_id, True, list(runtime.values()), now)
    index = state.get("participant_index") if state else None
    by_local = index["by_local"] if index and index["session_id"] == session_id else {}
    body = ({"session_id": session_id, "live": True, **vehicles_payload(state, by_local, now)} if state
            else {"session_id": session_id, "live": False, "vehicles": []})
    return JSONResponse(jsonable_encoder(body), headers={"Cache-Control": "no-store"})


@app.get("/api/sessions/{session_id}/participants/{participant_id}/fuel")
async def api_participant_fuel(session_id: UUID, participant_id: UUID) -> dict[str, Any]:
    assert pool
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        window = await public_window(conn)
        exists = await conn.fetchval(f"""SELECT p.id FROM session_participants p
            JOIN sessions s ON s.id=p.session_id WHERE p.id=$1 AND s.id=$2 AND {visibility.visible_sql("s", 3)}""",
                                     participant_id, session_id, *window.args())
        if not exists:
            raise HTTPException(404, "session participant not found")
        checkpoints = await conn.fetch("""SELECT lap_number,fuel_remaining_l,pitstops,in_pits,finish_status
            FROM laps WHERE session_participant_id=$1 ORDER BY lap_number""", participant_id)
        strategy = await conn.fetchrow("""SELECT fuel_l,fuel_capacity_l,recorded_at,
            fuel_avg_consumption_lap,fuel_laps_remaining,fuel_stint_number,fuel_stint_laps,fuel_stint_consumption_l
            FROM strategy_samples WHERE session_participant_id=$1 ORDER BY recorded_at DESC,id DESC LIMIT 1""",
                                       participant_id)
        now = await conn.fetchval("SELECT clock_timestamp()")
    return {"session_id": session_id, "participant_id": participant_id,
            **fuel_report(checkpoints, strategy, now)}


@app.get("/api/sessions/{session_id}/participants/{participant_id}/strategy")
async def api_participant_strategy(session_id: UUID, participant_id: UUID,
                                   planned_stop_lap: int | None = Query(default=None, ge=1)) -> dict[str, Any]:
    assert pool
    # The GET is entirely read-only, including local Engineer overrides.
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        window = await public_window(conn)
        context = await conn.fetchrow(f"""SELECT p.total_laps,p.finish_status,p.local_vehicle_id,
            s.session_type,s.session_laps,s.session_laps_confirmed,s.session_end_et_seconds,s.session_duration_seconds,s.simulator_provider,s.track_length_m,({SESSION_LIVE_SQL}) AS live
            FROM sessions s JOIN session_participants p ON p.session_id=s.id
            WHERE s.id=$1 AND p.id=$2 AND {visibility.visible_sql("s", 3)}""",
                                    session_id, participant_id, *window.args())
        if not context:
            raise HTTPException(404, "session participant not found")
        laps = await conn.fetch("""SELECT lap_number,lap_time,lap_time_status,fuel_remaining_l,pitstops,in_pits,energy_remaining_fraction,finish_status
            FROM laps WHERE session_participant_id=$1 ORDER BY lap_number""", participant_id)
        row = await conn.fetchrow("""SELECT * FROM strategy_samples WHERE session_participant_id=$1
            ORDER BY recorded_at DESC,id DESC LIMIT 1""", participant_id)
        now = await conn.fetchval("SELECT clock_timestamp()")
    sample = dict(row) if row else {}
    if isinstance(sample.get("energy_history"), str):
        sample["energy_history"] = json.loads(sample["energy_history"])
    fuel = fuel_report(laps, sample, now)
    scoring = newest_scoring(session_id, context["live"], list(runtime.values()), time.monotonic())
    vehicle = next((v for v in scoring.get("vehicles", []) if v["id"] == context["local_vehicle_id"]), None)
    completed = vehicle["total_laps"] if vehicle else context["total_laps"]
    timing = session_timing(context, scoring)
    pace_times = valid_pace_times(laps)
    # Share of the current lap already driven; only from a fresh observation of this car, never while it is in the pits.
    phase = (lap_fraction(vehicle.get("lap_dist"), context["track_length_m"])
             if vehicle and vehicle.get("in_pits") is not True else None)
    finish = finish_projection(completed, timing, pace_times, context["session_type"] == "Race")
    provider = context["simulator_provider"]
    resources, known = lmu_resources(fuel, sample, laps) if provider == "lmu" else ([], False)
    manual = planned_stop_lap if type(planned_stop_lap) is int else None
    result = plan_resources(resources, completed, finish, manual_stop=manual,
                            active=context["live"] and vehicle is not None and context["session_type"] == "Race"
                            and context["finish_status"] == 0, capability_known=known, phase=phase)
    result.update(session_id=session_id, participant_id=participant_id, simulator_provider=provider,
                  provider_pit_settings=pit_settings(result) if provider == "lmu" else None,
                  diagnostics={"fuel": fuel, "energy_history_samples": len(sample.get("energy_history") or []),
                               "energy": energy_diagnostics(laps, sample)})
    return result


PRERACE_SESSION_SQL = f"""
    SELECT s.id,s.session_type,s.track_name,s.simulator_provider,s.session_laps,s.session_laps_confirmed,
           s.session_duration_seconds
    FROM sessions s JOIN session_participants sp ON sp.session_id=s.id
    WHERE sp.driver_id=$1 AND {VERIFIED_BINDING_SQL}
    ORDER BY s.started_at DESC LIMIT 2"""


@app.get("/api/drivers/{slug}/prerace")
async def api_driver_prerace(
    slug: str,
    duration_minutes: float | None = None, race_laps: int | None = None, lap_time_s: float | None = None,
    fuel_per_lap_l: float | None = None, ve_per_lap_percent: float | None = None,
    tank_capacity_l: float | None = None, reserve_laps: float | None = None, ve_capable: bool | None = None,
    sources: str | None = Query(default=None, max_length=300),
) -> dict[str, Any]:
    """Read-only pre-race plan for one driver. All plan inputs come from the request (manual or adopted
    suggestions); `evidence` only offers suggestions from this driver's own participant in the one live session
    this driver's own agent observes. Nothing is stored, no session or split is linked by track or time."""
    assert pool
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        driver = await conn.fetchrow("SELECT id,slug,display_name FROM drivers WHERE slug=$1", slug.lower())
        if not driver:
            raise HTTPException(404, "driver not found")
        sessions = await conn.fetch(PRERACE_SESSION_SQL, driver["id"])
        evidence = context = None
        if len(sessions) == 1:     # two simultaneous live sessions of one driver are ambiguous: no evidence
            session = sessions[0]
            own = await conn.fetch("""SELECT id,car_name FROM session_participants
                WHERE session_id=$1 AND driver_id=$2 LIMIT 2""", session["id"], driver["id"])
            if len(own) == 1:
                laps = await conn.fetch("""SELECT lap_number,lap_time,lap_time_status,fuel_remaining_l,pitstops,in_pits,
                    energy_remaining_fraction,finish_status FROM laps WHERE session_participant_id=$1 ORDER BY lap_number""",
                                        own[0]["id"])
                sample = await conn.fetchrow("""SELECT fuel_capacity_l,energy_available,energy_kind,energy_history,
                    energy_current_fraction FROM strategy_samples WHERE session_participant_id=$1
                    ORDER BY recorded_at DESC,id DESC LIMIT 1""", own[0]["id"])
                sample = dict(sample) if sample else {}
                if isinstance(sample.get("energy_history"), str):
                    sample["energy_history"] = json.loads(sample["energy_history"])
                evidence = prerace_evidence(dict(session), laps, sample, session["simulator_provider"])
                context = {"session_id": session["id"], "session_type": session["session_type"],
                           "track_name": session["track_name"], "car_name": own[0]["car_name"]}
    origin = {}
    for part in (sources or "").split(","):
        field, _, value = part.partition(":")
        if value in ("manual", "observed", "confirmed"):
            origin[field] = value
    plan = plan_prerace(dict(duration_minutes=duration_minutes, race_laps=race_laps, lap_time_s=lap_time_s,
                             fuel_per_lap_l=fuel_per_lap_l, ve_per_lap_percent=ve_per_lap_percent,
                             tank_capacity_l=tank_capacity_l, reserve_laps=reserve_laps, ve_capable=ve_capable),
                        origin)
    return {"driver": {"slug": driver["slug"]}, "plan": plan, "evidence": evidence, "context": context}


OWN_LAP_HISTORY_SQL = """
    SELECT lap.lap_number, lap.lap_time, lap.lap_time_status, lap.sector1, lap.sector2, lap.sector3, pit.last_pit_lap
    FROM (SELECT 1) one
    LEFT JOIN LATERAL (SELECT lap_number,lap_time,lap_time_status,sector1,sector2,sector3 FROM laps
        WHERE session_participant_id=$1 AND lap_number > 0 ORDER BY lap_number DESC LIMIT 1) lap ON true
    LEFT JOIN LATERAL (
        SELECT max(lap_number) AS last_pit_lap FROM (
            SELECT lap_number,pitstops,
                   max(pitstops) OVER (ORDER BY lap_number ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS previous_max
            FROM laps WHERE session_participant_id=$1 AND lap_number > 0 AND pitstops >= 0
        ) history WHERE pitstops > previous_max
    ) pit ON true"""


@app.get("/api/drivers/{slug}/live")
async def api_driver_live(slug: str) -> dict[str, Any]:
    assert pool
    async with pool.acquire() as conn:
        driver = await conn.fetchrow("SELECT id,slug,display_name FROM drivers WHERE slug=$1", slug.lower())
        if not driver:
            raise HTTPException(404, "driver not found")
        session = await conn.fetchrow(
            f"""
            SELECT s.id, s.track_name, s.session_type, s.simulator_provider, s.started_at, s.status, s.weather
            FROM sessions s
            JOIN session_participants sp ON sp.session_id=s.id
            WHERE sp.driver_id=$1 AND {VERIFIED_BINDING_SQL}
            ORDER BY s.started_at DESC LIMIT 1
            """, driver["id"]
        )
        if not session:
            return {"driver": public_driver(driver), "live": False}
        participants = await conn.fetch(
            f"""
            SELECT id AS participant_id,local_vehicle_id,display_name,team_name,car_name,car_class,
                   CASE WHEN provider='lmu' THEN NULL ELSE car_number END AS car_number,
                   position,total_laps,{positive_finite_sql('last_lap_time', 'last_lap_time')},
                   {positive_finite_sql('best_lap_time', 'best_lap_time')},gap_to_leader,
                   laps_behind_leader,in_pits,pitstops,finish_status,has_telemetry,
                   CASE WHEN driver_id=$2 THEN true ELSE false END AS is_stintara_driver
            FROM session_participants
            WHERE session_id=$1
            ORDER BY position NULLS LAST, display_name
            """, session["id"], driver["id"]
        )
        strategy = await conn.fetchrow(
            """
            SELECT ss.*, sp.local_vehicle_id AS sample_vehicle_id,
                   EXTRACT(EPOCH FROM (clock_timestamp() - ss.recorded_at)) AS sample_age_s
            FROM strategy_samples ss
            JOIN session_participants sp ON sp.id=ss.session_participant_id
            WHERE sp.session_id=$1 AND sp.driver_id=$2
            ORDER BY ss.recorded_at DESC LIMIT 1
            """, session["id"], driver["id"]
        )
    participants = [dict(p) for p in participants]
    own = [p for p in participants if p["is_stintara_driver"]]
    history = None
    if len(own) == 1:
        # One extra indexed read of the own participant only (unique (participant, lap_number) index); the session
        # endpoint's all-field laterals are deliberately not reused here (500 ms polling).
        async with pool.acquire() as conn:
            history = await conn.fetchrow(OWN_LAP_HISTORY_SQL, own[0]["participant_id"])
    now = time.monotonic()
    # One observation (the newest fresh one of this session; deterministic, independent of the order in which the
    # agents were registered) supplies every live field of the overlay, the lap deficit included, and the measured
    # lapped intervals. Two observations are never mixed: a different agent's vehicle state next to this one's
    # history value could show a number together with a contradicting pit state or distance.
    observation = newest_state(session["id"], True, list(runtime.values()), now)
    by_vehicle = {v["id"]: v for v in observation.get("scoring", {}).get("vehicles", [])} if observation else {}
    for participant in participants:
        vehicle = by_vehicle.get(participant["local_vehicle_id"])
        if vehicle:
            for key in ("position", "total_laps", "last_lap_time", "best_lap_time", "in_pits"):
                participant[key] = overlay_value(key, vehicle.get(key))
            participant["gap_to_leader"] = vehicle.get("time_behind_leader")
            participant["laps_behind_leader"] = vehicle.get("laps_behind_leader")
    participants.sort(key=lambda p: p["position"] if p["position"] is not None else 9999)
    for participant in participants:
        participant.update(vehicle_identity(participant))
    # The measured interval needs both cars of the pair to be overlaid from that very observation; otherwise one of
    # them would show stored (older) values next to the measurement and the number stays unknown.
    measured = current_pairs(observation, session["id"], now) if observation else {}
    timing_rows = [{**p, "history_interval": measured[p["local_vehicle_id"]]}
                   if p["local_vehicle_id"] in measured and p["local_vehicle_id"] in by_vehicle
                   and measured[p["local_vehicle_id"]]["ahead_id"] in by_vehicle else p
                   for p in participants]      # evidence for the focus timing only; the response rows stay as before
    return {
        "driver": public_driver(driver),
        "live": True,
        "focus": focus_block(driver["slug"], dict(session), timing_rows, history, list(runtime.values()), now),
        "session": {**dict(session), "weather": normalize_weather(session["weather"], session["simulator_provider"])},
        "participants": participants,
        **driver_strategy_blocks(strategy, slug_state_binding(driver["slug"], session["id"], list(runtime.values()), now)),
    }


async def authenticate_agent(token: str) -> asyncpg.Record | None:
    assert pool
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """
            SELECT a.id,a.name,a.driver_id,d.slug,d.display_name
            FROM agents a JOIN drivers d ON d.id=a.driver_id
            WHERE a.token_sha256=$1 AND a.enabled=true
            """, token_hash(token)
        )


async def current_or_create_session(agent, payload, *, changed=False, source_epoch=None):
    state = runtime.setdefault(str(agent["id"]), {})
    # Taken out of the runtime state first: whatever happens during resolution, the evidence is used at most once.
    candidate = state.pop("meta_candidate", None)
    resolution_state = state.copy()
    known = {}
    async with pool.acquire() as conn, conn.transaction():
        session_id = await resolve_session(conn, agent, resolution_state, payload, SESSION_TIMEOUT_SECONDS)
        if session_id:
            known = await upsert_participants_on_connection(conn, agent, session_id, payload, state["provider"])
            if state.get("session_meta_pending"):
                # SessionInfo carries no session identity, so a scoring frame resolving to A does not prove the
                # preceding SessionInfo describes A. Session limits (end clock, duration, laps) are therefore never
                # taken from here: session_meta commits them only after the bracketing check below. Weather is
                # mutable; track length is only filled in while unknown.
                await conn.execute("""UPDATE sessions SET
                    track_length_m=CASE WHEN track_length_m IS NULL OR track_length_m<=0 THEN $2 ELSE track_length_m END,
                    weather=$3::jsonb WHERE id=$1 AND status='live'""",
                    session_id, state.get("track_length_m"), state.get("weather_json", "{}"))
    if session_id:
        state.pop("session_meta_pending", None)
        await bind_session_meta(state, candidate, session_id, payload, changed, source_epoch)
    for key in ("pending_convergence", "convergence_invalidated", "post_finish_idle"):
        state.pop(key, None)
        if key in resolution_state:
            state[key] = resolution_state[key]
    if session_id != state.get("session_id"):
        for key in ("last_sample_at", "last_persisted_scoring", "scoring", "snapshots", "snapshots_at",
                    "participant_index", "lap_crossings", "lap_et_memory", "lap_conflicts",
                    "interval_history", "interval_pairs"):
            state.pop(key, None)
    state["session_id"] = session_id
    if session_id:
        remember_participants(state, session_id, known)
    state["session_type"] = payload["session_type"]
    return session_id


async def bind_session_meta(state, candidate, session_id, payload, changed, source_epoch):
    """Commit SessionInfo limits only when the candidate is bracketed by frames of this very session (#20)."""
    accepted = session_meta.confirm(
        state, candidate, provider=state["provider"], resolved_session_id=session_id, scoring=payload, changed=changed,
        source_epoch=source_epoch, now=time.monotonic())
    if not accepted:
        return
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("""SELECT session_end_et_seconds,session_duration_seconds,session_laps,
            session_laps_confirmed FROM sessions WHERE id=$1 AND status='live' FOR UPDATE""", session_id)
        if not row:
            return
        end, duration, laps, confirmed = session_meta.merge(row, accepted)
        if (end, duration, laps, confirmed) != (row["session_end_et_seconds"], row["session_duration_seconds"],
                                                row["session_laps"], row["session_laps_confirmed"]):
            await conn.execute("""UPDATE sessions SET session_end_et_seconds=$2,session_duration_seconds=$3,
                session_laps=$4,session_laps_confirmed=$5 WHERE id=$1""", session_id, end, duration, laps, confirmed)


def remember_participants(state, session_id, known):
    """Runtime identity cache for the vehicles endpoint; tagged with its session so it can never leak across."""
    index = state.get("participant_index")
    if not index or index["session_id"] != session_id:
        index = state["participant_index"] = {"session_id": session_id, "by_local": {}}
    index["by_local"].update(known or {})


async def upsert_participants(agent: asyncpg.Record, session_id: Any, payload: dict[str, Any]) -> None:
    assert pool
    state = runtime[str(agent["id"])]
    async with pool.acquire() as conn, conn.transaction():
        known = await upsert_participants_on_connection(conn, agent, session_id, payload, state["provider"])
    remember_participants(state, session_id, known)


async def upsert_participants_on_connection(conn, agent, session_id, payload, provider):
    """Upsert the field; returns {local_vehicle_id: {"id", "display_name"}} as stored (no extra query)."""
    player_vehicle_id = payload.get("player_vehicle_id")
    vehicles = payload.get("vehicles") or []
    known = {}
    for v in vehicles:
        local_id = int(v.get("id", -1))
        driver_id = agent["driver_id"] if local_id == player_vehicle_id else None
        row = await conn.fetchrow(
            """
            INSERT INTO session_participants(
                id,session_id,driver_id,provider,local_vehicle_id,display_name,team_name,car_name,car_class,car_number,
                position,total_laps,last_lap_time,best_lap_time,gap_to_leader,laps_behind_leader,in_pits,last_seen_at)
            VALUES($1,$2,$3,$17,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,now())
            ON CONFLICT(session_id,local_vehicle_id) DO UPDATE SET
                driver_id=COALESCE(session_participants.driver_id,EXCLUDED.driver_id),
                team_name=EXCLUDED.team_name,car_name=EXCLUDED.car_name,
                car_class=EXCLUDED.car_class,car_number=EXCLUDED.car_number,position=EXCLUDED.position,
                total_laps=EXCLUDED.total_laps,last_lap_time=EXCLUDED.last_lap_time,best_lap_time=EXCLUDED.best_lap_time,
                gap_to_leader=EXCLUDED.gap_to_leader,laps_behind_leader=EXCLUDED.laps_behind_leader,
                in_pits=EXCLUDED.in_pits,last_seen_at=now()
            RETURNING id,display_name
            """,
            uuid7(), session_id, driver_id, local_id, v.get("driver_name") or f"Vehicle {local_id}",
            v.get("team_name"), v.get("car_name"), v.get("vehicle_class"), v.get("car_number"),
            v.get("position"), v.get("total_laps", 0), scoring_time(v.get("last_lap_time")), scoring_time(v.get("best_lap_time")),
            v.get("time_behind_leader"), v.get("laps_behind_leader"), bool(v.get("in_pits", False)), provider,
        )
        known[local_id] = {"id": row["id"], "display_name": row["display_name"]}
    await conn.execute("UPDATE sessions SET last_seen_at=now() WHERE id=$1", session_id)
    return known


def checkpoint_energy(state: dict[str, Any], local_id: int) -> float | None:
    """Scoring VE of one vehicle at a lap checkpoint; unknown unless scoring is fresh and valid."""
    if time.monotonic() - state.get("last_scoring_at", 0) > ENERGY_CHECKPOINT_MAX_AGE_SECONDS:
        return None
    vehicle = next((v for v in state.get("scoring", {}).get("vehicles", []) if v.get("id") == local_id), None)
    return fraction(vehicle.get("energy_current_fraction")) if vehicle else None


INSERT_LAP_SQL = """
    INSERT INTO laps(
        id,session_participant_id,lap_number,position,lap_time,sector1,sector2,sector3,
        gap_to_leader,gap_ahead,fuel_remaining_l,fuel_capacity_l,compound_front,compound_rear,
        tyre_remaining_fl,tyre_remaining_fr,tyre_remaining_rl,tyre_remaining_rr,in_pits,pitstops,finish_status,has_telemetry,tyre_snapshot,damage,
        energy_remaining_fraction,lap_time_status,lap_completed_et)
    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23::jsonb,$24::jsonb,$25,
        $26,$27)
    ON CONFLICT(session_participant_id,lap_number) DO NOTHING
"""


STORED_LAP_SQL = """SELECT lap_number,lap_time,lap_time_status,sector1,sector2,sector3,pitstops,has_telemetry,
    tyre_snapshot,fuel_remaining_l,fuel_capacity_l FROM laps WHERE session_participant_id=$1 AND lap_number"""


def count_lap_conflict(state, participant_id, lap_no, kind):
    """One log line per lap and kind of conflict (no values), however often the frozen snapshot repeats."""
    seen = state.setdefault("lap_conflicts", set())
    if (participant_id, lap_no, kind) not in seen:
        seen.add((participant_id, lap_no, kind))
        logger.info("lap timing conflict: %s", kind)


async def amend_lap(conn, participant_id, lap_no, row, snapshot, proven, accepted, state):
    """A further snapshot of a stored lap: upgrade the timing group and complete missing sensor values (lap_timing).

    `row` is an unlocked read. Only if it leaves something to change is the row locked, so concurrent writers
    serialise; both decisions are then made on the locked values and written in one statement. Nothing else is
    touched, a valid stored value is never replaced and the checkpoint context stays with its first writer.
    Returns whether the snapshot's sensor values are held by the row.
    """
    updates, compatible, conflict = plan_amendment(row, snapshot, proven, accepted)
    if updates:
        async with conn.transaction():
            row = await conn.fetchrow(STORED_LAP_SQL + "=$2 FOR UPDATE", participant_id, lap_no)
            if row is None:
                return False
            updates, compatible, conflict = plan_amendment(row, snapshot, proven, accepted)
            if updates:
                # Column names come from the fixed sets in lap_timing and completion_updates; values are bound.
                sets = [f"{name}=${i}" + ("::jsonb" if name == "tyre_snapshot" else "")
                        for i, name in enumerate(updates, 3)]
                if compatible:
                    sets.append("has_telemetry=true")
                await conn.execute(f"UPDATE laps SET {','.join(sets)} WHERE session_participant_id=$1 AND lap_number=$2",
                                   participant_id, lap_no, *updates.values())
                if compatible:
                    await conn.execute("UPDATE session_participants SET has_telemetry=true WHERE id=$1", participant_id)
    if conflict:
        count_lap_conflict(state, participant_id, lap_no, conflict)
    return compatible


async def store_lap_snapshots(agent: asyncpg.Record, session_id: Any, payload: dict[str, Any],
                               source_epoch: str | None = None) -> None:
    assert pool
    drivers = payload.get("drivers") or []
    state = runtime.get(str(agent["id"]), {})
    # Scoring silence breaks the observed sequence at once, not only when the next scoring frame arrives: crossings
    # (#59) and completion clocks (#101) collected before it are no evidence for a snapshot that arrives after it.
    # Both are only read under same_source; the next scoring frame then discards them because of the same gap.
    fresh = time.monotonic() - state.get("last_scoring_at", 0) <= CROSSING_MAX_GAP_S
    # Lap-start evidence only counts when scoring and this snapshot come from the same Pitwall connection (#59).
    same_source = fresh and source_epoch is not None and source_epoch == state.get("scoring_epoch")
    player_slot = state.get("scoring", {}).get("player_vehicle_id")
    # Completion clocks seen by this agent on this provider connection; without a shared epoch nothing is proven.
    lap_memory = state.setdefault("lap_et_memory", {}) if same_source else None
    async with pool.acquire() as conn:
        # An agent's driver must map to exactly one participant of the session; a duplicate (stale player_vehicle_id)
        # makes every own-car claim ambiguous, so sensor values stay unknown (fail closed, nothing is re-assigned).
        mapped = await conn.fetchval("SELECT count(*) FROM session_participants WHERE session_id=$1 AND driver_id=$2",
                                     session_id, agent["driver_id"]) if agent["driver_id"] is not None else 0
        for d in drivers:
            local_id = int(d.get("id", -1))
            p = await conn.fetchrow(
                "SELECT id,driver_id,has_telemetry FROM session_participants WHERE session_id=$1 AND local_vehicle_id=$2",
                session_id, local_id,
            )
            if not p:
                continue
            # Tyre and fuel sensor values are real only for the car this agent drives (#59): accepted exclusively
            # from the owning agent, for a lap whose start it observed, and only complete real data (lap_sensors).
            owner = (owns_sensor_fields(agent["driver_id"], p["driver_id"]) and mapped == 1
                     and player_slot == local_id)
            crossing = same_source and int(d.get("total_laps") or 0) in state.get("lap_crossings", {}).get(local_id, ())
            accepted = accepted_sensors(d, owner, crossing)
            telemetry = accepted["wheels"] is not None or accepted["fuel"] is not None
            # Accepted snapshot state is independent of completed-lap insertability.
            # Keep scoring positions/pit occupancy and checkpoint freshness untouched.
            await conn.execute("""UPDATE session_participants SET pitstops=GREATEST(pitstops,$2),finish_status=$3
                WHERE id=$1""", p["id"], d.get("num_pitstops", 0), d.get("finish_status", 0))
            lap_no = int(d.get("total_laps") or 0)
            # Every completed lap is a checkpoint, with or without a valid time (#101).
            stored = {r["lap_number"]: r for r in await conn.fetch(
                STORED_LAP_SQL + " IN ($2,$2-1)", p["id"], lap_no)} if lap_no > 0 else {}
            proven = lap_memory is not None and observe_lap(lap_memory, local_id, d, stored.get(lap_no - 1))
            if lap_no <= 0:
                continue
            if lap_no in stored:
                # Without evidence or sensors nothing can change; a differing valid time is still counted.
                if await amend_lap(conn, p["id"], lap_no, stored[lap_no], d, proven, accepted,
                                   state) and not p["has_telemetry"]:
                    await conn.execute("UPDATE session_participants SET has_telemetry=true WHERE id=$1", p["id"])
                continue
            timed = initial_group(d, proven, stored.get(lap_no - 1))
            wheels = accepted["wheels"] or [{}, {}, {}, {}]
            fuel = accepted["fuel"] or (None, None)
            raw_telemetry = bool(d.get("has_telemetry", False))   # damage keeps its experimental, unchanged handling
            # LMU mWear is tread remaining: 1.0=new, 0.0=destroyed. Preserve that explicit meaning.
            # Participant has_telemetry: trusted own-agent sensor values were persisted (never reset, not a freshness
            # flag). It is set only after a checkpoint was actually stored or completed, in the same transaction.
            async with conn.transaction():
                status = await conn.execute(
                    INSERT_LAP_SQL,
                    uuid7(), p["id"], lap_no, d.get("position"), timed["lap_time"],
                    timed["sector1"], timed["sector2"], timed["sector3"], d.get("gap_to_leader"),
                    d.get("gap_ahead"), fuel[0], fuel[1],
                    d.get("tire_compound_front_name"), d.get("tire_compound_rear_name"),
                    wheels[0].get("remaining"), wheels[1].get("remaining"), wheels[2].get("remaining"), wheels[3].get("remaining"),
                    bool(d.get("in_pits", False)), d.get("num_pitstops", 0), d.get("finish_status", 0), telemetry,
                    json.dumps(wheels) if accepted["wheels"] else None,
                    json.dumps(d.get("damage")) if raw_telemetry else None,
                    checkpoint_energy(state, local_id), timed["lap_time_status"], timed["lap_completed_et"],
                )
                if status.endswith(" 1") and telemetry:
                    await conn.execute("UPDATE session_participants SET has_telemetry=true WHERE id=$1", p["id"])
            if status.endswith(" 0"):      # another observer stored the lap meanwhile
                row = await conn.fetchrow(STORED_LAP_SQL + "=$2", p["id"], lap_no)
                if row is not None and await amend_lap(conn, p["id"], lap_no, row, d, proven, accepted, state):
                    await conn.execute("UPDATE session_participants SET has_telemetry=true WHERE id=$1", p["id"])


def verified_player_slot(state, source_epoch):
    """The local vehicle id the agent's CURRENT scoring frame shows as its player vehicle, else None (#108).

    A telemetry message carries no vehicle identity: the provider can only say "the player's car", and without a
    player vehicle (garage, spectating, session transition, vehicle change) it may report another car or stale
    values. Telemetry is therefore attributed only while the frame the agent just delivered names a player vehicle
    that is part of that frame, and the telemetry comes from the same provider connection (source epoch) as that
    frame. Two legacy agents without epochs (both None) stay comparable; one epoch present on one side only is not.
    """
    scoring = state.get("scoring") or {}
    player = scoring.get("player_vehicle_id")
    if type(player) is not int or source_epoch != state.get("scoring_epoch"):
        return None
    # Vehicle ids are >= 0 in the protocol, so -1 (no player) and None never name a vehicle of the frame.
    return player if any(v.get("id") == player for v in scoring.get("vehicles") or []) else None


# The participant is the verified player slot itself, never "the first participant of the driver": it must be bound to
# this agent's driver, the driver must be bound exactly once in the session (#63), and the agent must still be an
# enabled agent with an open observation of the session.
STRATEGY_PARTICIPANT_SQL = """
    SELECT sp.id FROM session_participants sp
    WHERE sp.session_id=$1 AND sp.local_vehicle_id=$2 AND sp.driver_id=$3
      AND (SELECT count(*) FROM session_participants same WHERE same.session_id=$1 AND same.driver_id=$3) = 1
      AND EXISTS (SELECT 1 FROM session_observations o JOIN agents a ON a.id=o.agent_id
                  WHERE o.session_id=$1 AND o.agent_id=$4 AND o.ended_at IS NULL AND a.enabled)"""


async def store_strategy_sample(agent, session_id, payload, source_epoch=None):
    state = runtime[str(agent["id"])]
    now = time.monotonic()
    if not state.get("telemetry_valid", True) or not sample_due(state.get("last_sample_at"), now):
        return
    slot = verified_player_slot(state, source_epoch)
    if slot is None or agent["driver_id"] is None:
        return          # fail closed: no verified own vehicle, no sample
    async with pool.acquire() as conn, conn.transaction():
        participant = await conn.fetchval(STRATEGY_PARTICIPANT_SQL, session_id, slot, agent["driver_id"], agent["id"])
        if not participant:
            return
        # Database timestamp check also enforces sampling after reconnect/restart.
        latest = await conn.fetchval("SELECT max(recorded_at) FROM strategy_samples WHERE session_participant_id=$1", participant)
        db_now = await conn.fetchval("SELECT now()")
        if latest and (db_now - latest).total_seconds() < 1:
            return
        fields = {
            "id": uuid7(), "session_participant_id": participant,
            "session_time": payload.get("current_et"), "speed_ms": payload.get("speed_ms"),
            "rpm": payload.get("rpm"), "gear": payload.get("gear"), "fuel_l": payload.get("fuel"),
            "fuel_capacity_l": payload.get("fuel_capacity"),
            "fuel_avg_consumption_lap": payload.get("fuel_avg_consumption"),
            "fuel_laps_remaining": payload.get("fuel_laps_remaining"),
            "fuel_stint_number": payload.get("fuel_stint_number"), "fuel_stint_laps": payload.get("fuel_stint_laps"),
            "fuel_stint_consumption_l": payload.get("fuel_stint_consumption"),
            "water_temp_c": payload.get("water_temp"), "oil_temp_c": payload.get("oil_temp"),
            "energy_available": payload.get("energy_available"), "energy_kind": payload.get("energy_kind"),
            "energy_history": json.dumps(payload.get("energy_history", [])),
            "energy_current_fraction": next((v.get("energy_current_fraction")
                for v in state.get("scoring", {}).get("vehicles", [])
                if v["id"] == state.get("scoring", {}).get("player_vehicle_id")), None),
        }
        tires = (payload.get("tires") or []) + [{}, {}, {}, {}]
        for corner, tire in zip(("fl", "fr", "rl", "rr"), tires):
            fields[f"tyre_remaining_{corner}"] = tire.get("remaining")
            fields[f"tyre_pressure_{corner}_kpa"] = tire.get("pressure")
            temps = [tire.get(f"temp_{part}") for part in ("inner", "mid", "outer")]
            temps = [t for t in temps if t is not None]
            fields[f"tyre_temp_{corner}_c"] = sum(temps) / len(temps) if temps else None
            for name in ("temp_inner", "temp_mid", "temp_outer", "brake_temp"):
                fields[f"tyre_{name}_{corner}_c"] = tire.get(name)
        # Column names come exclusively from the whitelist above.
        columns = ','.join(fields)
        placeholders = ','.join(f'${i}' for i in range(1, len(fields) + 1))
        await conn.execute(f"INSERT INTO strategy_samples({columns}) VALUES({placeholders})", *fields.values())
    state["last_sample_at"] = now


async def finalize_agent_session(agent):
    async with pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch("SELECT session_id FROM session_observations WHERE agent_id=$1 AND ended_at IS NULL", agent["id"])
        for row in rows:
            await end_observation(conn, row["session_id"], agent["id"])
    runtime.pop(str(agent["id"]), None)


async def handle_message(agent, provider, kind, payload, source_epoch=None):
    state = runtime.setdefault(str(agent["id"]), {})
    # Pitwall connection generation (additive agent field). A new generation invalidates every observed lap
    # crossing; a message without one (older agent) never counts as verified sensor provenance (#59).
    if source_epoch != state.get("source_epoch"):
        state["source_epoch"] = source_epoch
        state.pop("lap_crossings", None)
        state.pop("lap_et_memory", None)
    if state.get("pending_convergence") and (
        state.get("provider") != provider
        or (kind == "session_info" and state.get("track_name") != payload["track_name"])
    ):
        state.pop("pending_convergence")
        state["convergence_invalidated"] = True
    state.update(provider=provider, driver_slug=agent["slug"])
    if kind == "connection":
        state["game_version"] = payload.get("plugin_version")
        state["telemetry_valid"] = payload["telemetry_valid"]
        state["game_connected"] = payload["game_connected"]
        if not payload["game_connected"]:
            await finalize_agent_session(agent)
            runtime[str(agent["id"])] = {"provider": provider, "game_connected": False}
        return
    if kind == "session_info":
        state.update(track_name=payload["track_name"], track_length_m=payload.get("track_length"),
                     session_laps=payload.get("session_laps"), session_minutes=payload.get("session_minutes"),
                     weather_json=json.dumps(payload.get("weather", {})))
        attach_track(state, track_store, provider, payload["track_name"], payload.get("track_length"))
        await sync_track_store(state)
        # Runtime context is current immediately. The persisted session row is only touched after scoring has
        # resolved the target session (current_or_create_session): a SessionInfo may already describe the next,
        # still unconfirmed session while the live row belongs to the previous one (#46).
        state["session_meta_pending"] = True
        session_meta.observe(state, provider, payload, source_epoch, time.monotonic())
        return
    if state.get("game_connected") is False:
        return
    if kind == "scoring":
        # Receive at 2-5 Hz; only persist current scoring at 1 Hz (no scoring history).
        now = time.monotonic()
        previous = state.get("scoring", {})
        previous_at = state.get("last_scoring_at")
        # Lap-crossing evidence needs a continuous frame sequence of one Pitwall connection and one session.
        crossing_previous, crossing_previous_at = previous, previous_at
        if source_epoch is None or state.get("scoring_epoch") != source_epoch:
            crossing_previous, crossing_previous_at = {}, None
        session_before = state.get("session_id")
        changed = (previous.get("session_type") != payload["session_type"]
                   or state.get("persisted_track") != state.get("track_name")
                   or (previous.get("session_time") is not None and payload.get("session_time") is not None
                       and payload["session_time"] < previous["session_time"] - 2))
        if state.get("pending_convergence") or state.get("session_meta_pending") or changed or sample_due(state.get("last_persisted_scoring"), now):
            session_id = await current_or_create_session(agent, payload, changed=changed, source_epoch=source_epoch)
            if not session_id:
                return
            if session_id != session_before:
                crossing_previous, crossing_previous_at = {}, None   # a frame of the former session never confirms one
            state["last_persisted_scoring"] = now
            state["persisted_track"] = state.get("track_name")
            async with pool.acquire() as conn:
                await conn.execute("UPDATE agents SET last_seen_at=now() WHERE id=$1", agent["id"])
        state["scoring"] = payload
        state["scoring_epoch"] = source_epoch
        state["last_scoring_at"] = now
        observe_crossing(state.setdefault("lap_crossings", {}), crossing_previous, crossing_previous_at, payload, now)
        forget_discontinuities(state.setdefault("lap_et_memory", {}), crossing_previous, crossing_previous_at,
                               payload, now)
        state["scoring_seq"] = next_sample_seq()
        feed_scoring(state, payload, reset=changed)
        # Bounded per-agent scoring history for lapped position intervals (#68); epoch-keyed, never shared.
        observe_intervals(state, payload, epoch=source_epoch, reset=changed)
        await sync_track_store(state)
        pending = state.pop("pending_laps", None)
        if pending:
            await handle_message(agent, provider, "lap_snapshots", pending, state.pop("pending_laps_epoch", None))
        return
    if kind == "race_control":
        # Live-only state; valid before any session row exists and never persisted.
        feed_race_control(state, payload, time.monotonic())
        await sync_track_store(state)
        return
    session_id = state.get("session_id")
    if not session_id:
        if kind == "lap_snapshots":
            state["pending_laps"], state["pending_laps_epoch"] = payload, source_epoch
        return
    if kind == "lap_snapshots":
        scoring = state.get("scoring", {})
        elapsed, lap_elapsed = scoring.get("session_time"), payload.get("session_time")
        if payload["session_type"] != state.get("session_type"):
            return
        if elapsed is not None and lap_elapsed is not None and abs(elapsed - lap_elapsed) > 5:
            return  # cached snapshot from another session/reconnect
        # Live-only overlay for the field view (tyre/damage); never persisted beyond lap checkpoints.
        state["snapshots"] = {int(d["id"]): d for d in payload.get("drivers") or [] if d.get("id") is not None}
        state["snapshots_at"] = time.monotonic()
        await store_lap_snapshots(agent, session_id, payload, source_epoch)
    elif kind == "telemetry" and time.monotonic() - state.get("last_scoring_at", 0) < 15:
        if state.get("track_name") != state.get("persisted_track"):
            return
        elapsed = state.get("scoring", {}).get("session_time")
        # The telemetry clock must sit in the window of the current scoring frame, the frame's age included. A
        # message from before a session reset (ET far ahead of the restarted scoring clock) or delayed past it is
        # dropped; a few seconds of skew between the two feeds are tolerated. Both clocks are optional in the
        # protocol, but Pitwall delivers them with every message (docs/CROSSING_EVIDENCE.md): a message without
        # either cannot be placed on the scoring clock and is not attributed (fail closed).
        current_et = payload.get("current_et")
        if elapsed is None or current_et is None:
            return
        age = time.monotonic() - state.get("last_scoring_at", 0)
        if not elapsed - 2 <= current_et <= elapsed + age + 2:
            return
        await store_strategy_sample(agent, session_id, payload, source_epoch)


@app.websocket("/ws/ingest")
async def ingest(ws: WebSocket):
    await ws.accept()
    agent_key = None
    kind = None
    audit = agent_compat.EpochAudit(False)
    invalid_payloads = deque()
    try:
        raw_hello = await asyncio.wait_for(ws.receive_text(), timeout=10)
        if len(raw_hello) > agent_compat.MAX_HELLO_BYTES:
            log_invalid(None, None, ValueError(), 1009, "message too large")
            await ws.close(code=1009, reason="message too large")
            return
        hello = Hello.model_validate(decode_message(raw_hello))
        agent = await authenticate_agent(hello.token)
        if not agent:
            log_invalid(None, None, ValueError(), 1008, "invalid token")
            await ws.close(code=1008, reason="invalid token")
            return
        key = str(agent["id"])
        if key in active_agents:
            log_invalid(key, None, ValueError(), 1008, "agent already connected")
            await ws.close(code=1008, reason="agent already connected")
            return
        agent_key = key
        active_agents.add(key)
        info = agent_compat.parse(hello.agent, hello.capabilities)
        audit = agent_compat.EpochAudit("source_epoch" in info.capabilities)
        welcome = {"type": "agent_welcome", "driver_slug": agent["slug"], "version": APP_VERSION}
        compat = agent_compat.assess(info)
        if compat is not None:      # agents that did not identify themselves get the unchanged welcome
            welcome["compat"] = compat
        await ws.send_json(welcome)
        log_agent("agent_connected", agent_key, declared=info.declared, agent_version=info.version,
                  agent_channel=info.channel, agent_revision=info.revision,
                  capabilities=sorted(info.capabilities), unknown_capabilities=info.unknown_capabilities,
                  compat_status=compat["status"] if compat else "unknown_legacy",
                  limitations=compat["limitations"] if compat else [])
        while True:
            kind = None
            raw = await ws.receive_text()
            if len(raw) > 2 * 1024 * 1024:
                log_invalid(agent_key, None, ValueError(), 1009, "message too large")
                await ws.close(code=1009, reason="message too large")
                return
            message = decode_message(raw)
            candidate = message.get("message_type") if isinstance(message, dict) else None
            kind = candidate if isinstance(candidate, str) and candidate in PAYLOADS else None
            if not isinstance(message, dict) or message.get("protocol") != "stintara-agent-v1":
                raise ValueError("invalid protocol")
            if kind is None:
                raise ValueError("unsupported message")
            if not isinstance(message.get("payload"), dict):
                raise TypeError("payload must be an object")
            try:
                payload = PAYLOADS[kind].model_validate(message["payload"]).model_dump()
            except ValidationError as exc:
                # Only authenticated, recognized provider data can be dropped.
                # A rolling budget cannot be reset by interleaving good messages.
                if kind not in ("scoring", "telemetry", "lap_snapshots", "race_control"):
                    raise
                now = time.monotonic()
                while invalid_payloads and now - invalid_payloads[0] >= INVALID_PAYLOAD_WINDOW_SECONDS:
                    invalid_payloads.popleft()
                invalid_payloads.append(now)
                fatal = len(invalid_payloads) >= MAX_INVALID_PAYLOADS
                reason = "too many invalid payloads" if fatal else None
                log_invalid(agent_key, kind, exc, 1008 if fatal else None, reason)
                if fatal:
                    await ws.close(code=1008, reason=reason)
                    return
                continue
            epoch = audit.observe(message.get("source_epoch"))
            verdict = audit.verdict()
            if verdict:
                log_agent("agent_epoch_check", agent_key, verdict=verdict, declared_source_epoch=audit.declared_epoch,
                          **audit.counts())
            async with ingest_lock:
                await handle_message(agent, hello.simulator, kind, payload, epoch)
    except WebSocketDisconnect:
        pass
    except (asyncio.TimeoutError, json.JSONDecodeError, ValidationError, ValueError, TypeError, KeyError) as exc:
        log_invalid(agent_key, kind, exc, 1008, "invalid Stintara message")
        await ws.close(code=1008, reason="invalid Stintara message")
    finally:
        if agent_key:
            log_agent("agent_disconnected", agent_key, declared_source_epoch=audit.declared_epoch, **audit.counts())
            active_agents.discard(agent_key)
            state = runtime.get(agent_key, {})
            state.pop("pending_convergence", None)
            state.pop("convergence_invalidated", None)
        # Preserve observation for short outages; cleanup closes it after timeout.
