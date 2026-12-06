"""Lap time validity of stored lap checkpoints and of provider scoring times (#101, PR A).

`laps.lap_time_status` is `valid`, `invalid` (the provider reported "no valid time") or `unknown`. The database
constraint ties it to `lap_time`: `valid` means a finite positive time, the other two mean SQL NULL. Rows written
before the column existed carry the default `valid`; while the constraint is still NOT VALID because legacy rows
violate it, such a row is read as `unknown` here and never trusted as a time.
"""
import math

VALID, INVALID, UNKNOWN = "valid", "invalid", "unknown"

# A positive finite SQL time; used for scoring times (`-1` is the provider's "no time" sentinel) and lap rows.
POSITIVE_FINITE_SQL = "{col} > 0 AND {col} < 'Infinity'::double precision"


def positive_finite_sql(column: str, alias: str | None = None) -> str:
    """SQL expression: the column's value if it is a finite positive time, else NULL."""
    return (f"(CASE WHEN {POSITIVE_FINITE_SQL.format(col=column)} THEN {column} END)"
            + (f" AS {alias}" if alias else ""))


def finite_positive(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def scoring_time(value):
    """A provider scoring time as shown to clients: finite and positive, else None (never `-1`, 0, NaN or Infinity)."""
    return value if finite_positive(value) else None


def effective_status(row) -> str:
    """The status a reader may rely on. A row counts as `valid` only if its status says so AND its time is a finite
    positive number (legacy rows that violate the contract read as `unknown`)."""
    status = row.get("lap_time_status", VALID)
    time_value = row.get("lap_time")
    if status == VALID:
        return VALID if finite_positive(time_value) else UNKNOWN
    if status == INVALID and time_value is None:
        return INVALID
    return UNKNOWN


def valid_pace_times(rows):
    """Lap times usable as pace evidence: valid rows only, not in the pits, in lap order of the given rows."""
    return [row["lap_time"] for row in rows if row.get("in_pits") is not True and effective_status(row) == VALID]


def valid_lap_time(row):
    """The lap time of a stored lap row if and only if it is a valid one."""
    return row["lap_time"] if effective_status(row) == VALID else None
