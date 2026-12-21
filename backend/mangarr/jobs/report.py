from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class TaskReport:
    """What a recurring task has to say about the check it just finished."""

    detail: str = ""
    outcome: str = "done"  # done, warning, or off when Settings disables the task


# Source errors are handled where they happen so one bad source can't stop a
# pass. The pass collects their names here to say so in its report.
_source_errors: ContextVar[set[str] | None] = ContextVar("source_errors", default=None)


def note_source_error(name: str) -> None:
    errors = _source_errors.get()
    if errors is not None:
        errors.add(name)


@contextmanager
def collect_source_errors() -> Iterator[set[str]]:
    errors: set[str] = set()
    token = _source_errors.set(errors)
    try:
        yield errors
    finally:
        _source_errors.reset(token)
