"""The seven ledger states and the allowed state changes (feature F8).

Source: AstraGrid Team Handbook, section 9 ("Ledger states" and
"Allowed changes"). This file is a direct copy of that section in code.
Do not add, remove or rename a state or a change here without team
approval and an entry in the change log.

This module only answers the question "is this change allowed?".
It never changes a stretch itself: only ledger.py does that.
"""

from __future__ import annotations

from enum import Enum
from types import MappingProxyType
from typing import Mapping

from app.brain.errors import ForbiddenTransitionError, UnknownStateError


class StretchState(str, Enum):
    """The seven ledger states, spelled exactly as in the handbook.

    Inheriting from str means StretchState.CONFIRMED == "confirmed" is
    True, so values read from JSON or SQLite compare cleanly.
    """

    PLANNED = "planned"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    CONFIRMED = "confirmed"
    NOT_SURE = "not_sure"
    REFLY_NEEDED = "refly_needed"
    REASSIGNED = "reassigned"


S = StretchState  # short local alias to keep the table readable

# Handbook section 9, "Allowed changes", one line per handbook phrase:
#   planned to assigned
#   assigned to in_progress
#   in_progress to confirmed
#   in_progress to not_sure
#   not_sure to confirmed or refly_needed
#   assigned or in_progress to reassigned, then assigned to the new drone
#   refly_needed to assigned
# "A confirmed stretch changes only by a logged operator correction."
# The handbook does not say which state a correction leads to, so no
# normal change leaves CONFIRMED. Corrections are a separate, later
# feature (open team decision), not a hidden entry in this table.
ALLOWED_TRANSITIONS: Mapping[StretchState, frozenset[StretchState]] = MappingProxyType(
    {
        S.PLANNED: frozenset({S.ASSIGNED}),
        S.ASSIGNED: frozenset({S.IN_PROGRESS, S.REASSIGNED}),
        S.IN_PROGRESS: frozenset({S.CONFIRMED, S.NOT_SURE, S.REASSIGNED}),
        S.CONFIRMED: frozenset(),
        S.NOT_SURE: frozenset({S.CONFIRMED, S.REFLY_NEEDED}),
        S.REFLY_NEEDED: frozenset({S.ASSIGNED}),
        S.REASSIGNED: frozenset({S.ASSIGNED}),
    }
)

ALL_STATES: tuple[str, ...] = tuple(state.value for state in StretchState)


def parse_state(value: object) -> StretchState:
    """Turn a value such as "not_sure" into StretchState.NOT_SURE.

    Raises UnknownStateError for anything that is not exactly one of the
    seven states. No trimming, no case-folding: "Confirmed" or
    " confirmed" are rejected, because contract values must match exactly.
    """
    if isinstance(value, StretchState):
        return value
    if isinstance(value, str):
        try:
            return StretchState(value)
        except ValueError:
            pass
    raise UnknownStateError(value, ALL_STATES)


def is_allowed(from_state: object, to_state: object) -> bool:
    """Return True if the handbook allows from_state -> to_state.

    Unknown states raise UnknownStateError rather than returning False,
    so a typo is never mistaken for a forbidden change.
    """
    source = parse_state(from_state)
    target = parse_state(to_state)
    return target in ALLOWED_TRANSITIONS[source]


def check_transition(from_state: object, to_state: object) -> None:
    """Do nothing if the change is allowed; otherwise raise a clear error.

    This is the function ledger.py will call before every state change.
    """
    source = parse_state(from_state)
    target = parse_state(to_state)
    allowed = ALLOWED_TRANSITIONS[source]
    if target in allowed:
        return

    allowed_targets = tuple(sorted(state.value for state in allowed))
    raise ForbiddenTransitionError(
        from_state=source.value,
        to_state=target.value,
        allowed_targets=allowed_targets,
        explanation=_explain(source, target),
    )


def _explain(source: StretchState, target: StretchState) -> str:
    """Extra wording for the forbidden changes people are most likely to try."""
    if source == target:
        return "A stretch is already in this state; a change to the same state is not a change."
    if target == S.CONFIRMED:
        return (
            "A stretch is confirmed only from in_progress or not_sure, "
            "on the drone's own evidence."
        )
    if source == S.CONFIRMED:
        return "A confirmed stretch changes only by a logged operator correction."
    return ""
