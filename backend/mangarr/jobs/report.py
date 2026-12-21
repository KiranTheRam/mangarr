from dataclasses import dataclass


@dataclass
class TaskReport:
    """What a recurring task has to say about the check it just finished."""

    detail: str = ""
    outcome: str = "done"  # done, warning, or off when Settings disables the task
