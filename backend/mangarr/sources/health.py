"""Which sources are failing right now, kept in memory for the UI.

A source that stops working otherwise only shows up as missing results: the
error is handled where it happens (one bad source must not stop a pass) and
logged, so nobody looking at the app can tell "no releases" from "not asked".
A source is listed from its first failure until it next answers."""

from dataclasses import dataclass
from datetime import datetime

import httpx

from ..models import utcnow


@dataclass
class SourceFailure:
    source_name: str
    reason: str
    since: datetime
    last_failed_at: datetime


_failures: dict[str, SourceFailure] = {}
# Asked, but behind an optional service the user has not started.
_not_started: set[str] = set()


def describe(exc: BaseException) -> str:
    """A short reason fit for the UI. Exception text is never used: it can
    carry signed URLs or credentials."""
    if reason := getattr(exc, "public_reason", ""):
        return reason
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return f"refused the request (HTTP {status})"
    if status == 429:
        return "is limiting requests (HTTP 429)"
    if status is not None:
        return f"answered with HTTP {status}"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timed out"
    if isinstance(exc, httpx.TransportError):
        return "could not be reached"
    return f"sent something Mangarr can't read ({type(exc).__name__})"


def record_failure(name: str, exc: BaseException) -> None:
    if getattr(exc, "not_a_failure", False):
        _not_started.add(name)
        return
    _not_started.discard(name)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (404, 410):
        return  # that one title is gone; the source itself is fine
    now = utcnow()
    known = _failures.get(name)
    _failures[name] = SourceFailure(name, describe(exc), known.since if known else now, now)


def record_success(name: str) -> None:
    _failures.pop(name, None)
    _not_started.discard(name)


def forget(prefix: str, reason: str) -> None:
    """Drop what is known about sources named `prefix…` that failed for
    `reason`, once that no longer holds."""
    for name, failure in list(_failures.items()):
        if name.startswith(prefix) and failure.reason == reason:
            del _failures[name]
    _not_started.difference_update([name for name in _not_started if name.startswith(prefix)])


def not_started() -> frozenset[str]:
    return frozenset(_not_started)


def failing() -> list[SourceFailure]:
    return sorted(_failures.values(), key=lambda failure: failure.source_name)
