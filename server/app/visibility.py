"""Public visibility of sessions (SEC-002). The single server-side access contract; see docs/SECURITY_VISIBILITY.md.

A session is publicly readable when it is *active* or its completion lies inside the public window:

* active: status 'live' with an unended observation seen within the observation timeout;
* otherwise the completion instant is ``ended_at`` of a 'complete' session. That column is written only by the server
  (``lifecycle.complete_if_unobserved``, PostgreSQL ``now()``), never by an agent. A stale 'live' row (the cleanup task
  did not run, e.g. after an outage) is anchored at its ``last_seen_at`` instead, so it can never stay public forever;
* public while ``now - completion < 168 h`` (exactly 168 h is blocked) and the completion is not in the future;
* an unknown completion (complete without ``ended_at``, any other status) is blocked: fail closed.

All arithmetic is on absolute instants (timestamptz). The cutoff is computed once as ``now - 168 h`` and compared
as a timestamp, so session TimeZone and DST changes cannot shift the boundary (``interval '7 days'`` would).
Blocked and non-existent sessions are indistinguishable to callers (404). Data is never deleted or modified.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

PUBLIC_WINDOW = timedelta(hours=168)
FUTURE_TOLERANCE = timedelta(minutes=5)   # a completion further ahead than this is corrupt data, not a longer window
DEFAULT_ACTIVE_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class Window:
    cutoff: datetime          # completion must be strictly after this instant
    future_limit: datetime    # ... and not later than this one
    active_after: datetime    # an observation seen after this instant counts as active

    def args(self) -> list[datetime]:
        return [self.cutoff, self.future_limit, self.active_after]


def public_window(now: datetime, timeout_seconds: float = DEFAULT_ACTIVE_TIMEOUT_SECONDS) -> Window:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return Window(now - PUBLIC_WINDOW, now + FUTURE_TOLERANCE, now - timedelta(seconds=timeout_seconds))


async def db_now(conn) -> datetime:
    """The database clock: the same clock that wrote ``ended_at``."""
    return await conn.fetchval("SELECT clock_timestamp()")


async def current_window(conn, timeout_seconds: float = DEFAULT_ACTIVE_TIMEOUT_SECONDS) -> Window:
    return public_window(await db_now(conn), timeout_seconds)


def visible_sql(alias: str, first_param: int) -> str:
    """Boolean SQL for ``alias`` (a sessions row); consumes parameters first_param .. first_param+2 (Window.args())."""
    cutoff, future, active = (f"${first_param + i}" for i in range(3))
    end = (f"(CASE {alias}.status WHEN 'complete' THEN {alias}.ended_at "
           f"WHEN 'live' THEN {alias}.last_seen_at END)")
    return (f"(EXISTS (SELECT 1 FROM session_observations vo_{alias} WHERE vo_{alias}.session_id={alias}.id "
            f"AND {alias}.status='live' AND vo_{alias}.ended_at IS NULL AND vo_{alias}.last_seen_at > {active}::timestamptz) "
            f"OR ({end} > {cutoff}::timestamptz AND {end} <= {future}::timestamptz))")


async def session_visible(conn, session_id, window: Window) -> bool:
    return bool(await conn.fetchval(f"SELECT {visible_sql('s', 2)} FROM sessions s WHERE s.id=$1",
                                    session_id, *window.args()))


def cache_headers() -> dict[str, str]:
    """One caching rule for every public response: never cacheable, so an expiry takes effect at once."""
    return {"Cache-Control": "no-store"}
