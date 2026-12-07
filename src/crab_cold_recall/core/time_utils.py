"""Strict ISO-8601 evaluation-time validation shared by recall and claim breaker.

The recall interface treats a *filled-in but malformed* evaluation timestamp as
a hard request error (HTTP 400) instead of silently falling back to wall-clock
now. Validation happens before any embargo-window or circuit-breaker logic, so
the same malformed input produces the identical error regardless of whether
the destination city currently sits inside a high-temperature stop window.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


class InvalidEvaluationTimeError(ValueError):
    """Raised when a supplied evaluation timestamp cannot be parsed as ISO-8601 UTC."""

    error_code = "INVALID_EVALUATION_TIME"

    def __init__(self, raw_value: Any, detail: str = "") -> None:
        self.raw_value = raw_value
        self.field_name = "eval_time_utc"
        self.error_code = "INVALID_EVALUATION_TIME"
        message = (
            f"Invalid evaluation time {raw_value!r}: expected ISO-8601 "
            f"(e.g. 2026-09-14T08:00:00Z)"
        )
        if detail:
            message = f"{message}; {detail}"
        super().__init__(message)


def parse_evaluation_time(
    raw_ts: str | None,
    *,
    field_name: str = "eval_time_utc",
    allow_empty: bool = False,
) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to timezone-aware UTC.

    ``allow_empty=True`` treats an empty/whitespace string as "no explicit
    evaluation time" and returns the current UTC instant (the historical
    parser default). Any *non-empty* unparseable value raises
    :class:`InvalidEvaluationTimeError`.
    """
    if raw_ts is None:
        if allow_empty:
            return datetime.now(timezone.utc)
        raise InvalidEvaluationTimeError(raw_ts, "timestamp is missing")

    cleaned = str(raw_ts).strip()
    if not cleaned:
        if allow_empty:
            return datetime.now(timezone.utc)
        raise InvalidEvaluationTimeError(raw_ts, "timestamp is empty")

    iso_str = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError as exc:
        raise InvalidEvaluationTimeError(cleaned, str(exc)) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_evaluation_time(
    raw_ts: str | None,
    *,
    allow_empty: bool = True,
) -> str:
    """Validate and render the timestamp as the canonical ``...Z`` UTC string."""
    dt = parse_evaluation_time(raw_ts, allow_empty=allow_empty)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# Name aliases for callers/tests that refer to the strict timestamp error by
# the domain phrasing used in the task ("评估时间填错").
InvalidTimestampError = InvalidEvaluationTimeError
InvalidEvalTimeError = InvalidEvaluationTimeError
InvalidEvaluationTimestampError = InvalidEvaluationTimeError
