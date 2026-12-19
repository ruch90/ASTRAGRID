"""Tests for app/brain/states.py (feature F8a).

The expected answers below are typed in by hand from Handbook section 9.
They are deliberately NOT read from states.py: if a test reused the
code's own table, a wrong entry in the code would be "confirmed" by the
test. Two independent copies must agree.
"""

from __future__ import annotations

import itertools

import pytest

from app.brain.errors import BrainError, ForbiddenTransitionError, UnknownStateError
from app.brain.states import (
    ALL_STATES,
    ALLOWED_TRANSITIONS,
    StretchState,
    check_transition,
    is_allowed,
    parse_state,
)

# --- Independent copy of Handbook section 9 -------------------------------

HANDBOOK_STATES = [
    "planned",
    "assigned",
    "in_progress",
    "confirmed",
    "not_sure",
    "refly_needed",
    "reassigned",
]

HANDBOOK_ALLOWED = {
    ("planned", "assigned"),
    ("assigned", "in_progress"),
    ("in_progress", "confirmed"),
    ("in_progress", "not_sure"),
    ("not_sure", "confirmed"),
    ("not_sure", "refly_needed"),
    ("assigned", "reassigned"),
    ("in_progress", "reassigned"),
    ("reassigned", "assigned"),
    ("refly_needed", "assigned"),
}

ALL_PAIRS = list(itertools.product(HANDBOOK_STATES, repeat=2))  # 7 x 7 = 49
FORBIDDEN_PAIRS = [pair for pair in ALL_PAIRS if pair not in HANDBOOK_ALLOWED]


# --- The 49 transitions ----------------------------------------------------


@pytest.mark.parametrize(("from_state", "to_state"), ALL_PAIRS, ids=lambda s: s)
def test_every_one_of_the_49_transitions(from_state, to_state):
    """Each of the 49 from/to pairs behaves exactly as the handbook says."""
    if (from_state, to_state) in HANDBOOK_ALLOWED:
        check_transition(from_state, to_state)  # must not raise
        assert is_allowed(from_state, to_state) is True
    else:
        with pytest.raises(ForbiddenTransitionError) as caught:
            check_transition(from_state, to_state)
        error = caught.value
        assert error.from_state == from_state
        assert error.to_state == to_state
        assert f"'{from_state}' -> '{to_state}'" in str(error)
        assert is_allowed(from_state, to_state) is False


def test_pair_counts():
    assert len(ALL_PAIRS) == 49
    assert len(HANDBOOK_ALLOWED) == 10
    assert len(FORBIDDEN_PAIRS) == 39


# --- The table itself matches the handbook, nothing added -----------------


def test_exactly_the_seven_handbook_states():
    assert list(ALL_STATES) == HANDBOOK_STATES
    assert [state.value for state in StretchState] == HANDBOOK_STATES


def test_code_table_equals_handbook_table():
    code_pairs = {
        (source.value, target.value)
        for source, targets in ALLOWED_TRANSITIONS.items()
        for target in targets
    }
    assert code_pairs == HANDBOOK_ALLOWED


def test_every_state_has_an_entry_in_the_table():
    assert set(ALLOWED_TRANSITIONS) == set(StretchState)


def test_table_cannot_be_changed_at_runtime():
    with pytest.raises(TypeError):
        ALLOWED_TRANSITIONS[StretchState.PLANNED] = frozenset({StretchState.CONFIRMED})
    with pytest.raises(AttributeError):
        ALLOWED_TRANSITIONS[StretchState.PLANNED].add(StretchState.CONFIRMED)


# --- Key business rules, stated on their own so they read clearly ---------


def test_planned_can_never_go_straight_to_confirmed():
    with pytest.raises(ForbiddenTransitionError, match="drone's own evidence"):
        check_transition("planned", "confirmed")


def test_assigned_cannot_go_straight_to_confirmed():
    """Assignment is not proof of inspection."""
    with pytest.raises(ForbiddenTransitionError):
        check_transition("assigned", "confirmed")


def test_confirmed_has_no_normal_exit():
    assert ALLOWED_TRANSITIONS[StretchState.CONFIRMED] == frozenset()
    for target in HANDBOOK_STATES:
        with pytest.raises(ForbiddenTransitionError, match="operator correction|already in this state"):
            check_transition("confirmed", target)


def test_not_sure_cannot_be_handed_over_directly():
    """A not_sure stretch must first be settled (confirmed or refly_needed)."""
    with pytest.raises(ForbiddenTransitionError):
        check_transition("not_sure", "reassigned")
    with pytest.raises(ForbiddenTransitionError):
        check_transition("not_sure", "assigned")


def test_same_state_is_not_a_change():
    for state in HANDBOOK_STATES:
        with pytest.raises(ForbiddenTransitionError, match="already in this state"):
            check_transition(state, state)


# --- Error messages and error types ----------------------------------------


def test_forbidden_error_lists_what_is_allowed():
    with pytest.raises(ForbiddenTransitionError) as caught:
        check_transition("in_progress", "refly_needed")
    error = caught.value
    assert error.allowed_targets == ("confirmed", "not_sure", "reassigned")
    assert "allowed next states are: confirmed, not_sure, reassigned" in str(error)


def test_forbidden_error_from_confirmed_says_nothing_is_allowed():
    with pytest.raises(ForbiddenTransitionError) as caught:
        check_transition("confirmed", "planned")
    assert caught.value.allowed_targets == ()
    assert "No state change is allowed from 'confirmed'" in str(caught.value)


def test_brain_errors_share_one_base_class():
    assert issubclass(ForbiddenTransitionError, BrainError)
    assert issubclass(UnknownStateError, BrainError)
    assert issubclass(UnknownStateError, ValueError)


# --- Unknown or badly spelled states ----------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    ["done", "Confirmed", " confirmed", "not sure", "notsure", "", None, 3],
)
def test_unknown_states_are_rejected_not_treated_as_forbidden(bad_value):
    with pytest.raises(UnknownStateError) as caught:
        check_transition(bad_value, "assigned")
    assert "Valid states are: planned, assigned" in str(caught.value)
    with pytest.raises(UnknownStateError):
        check_transition("planned", bad_value)
    with pytest.raises(UnknownStateError):
        is_allowed(bad_value, "assigned")


def test_parse_state_accepts_exact_strings_and_enum_members():
    assert parse_state("not_sure") is StretchState.NOT_SURE
    assert parse_state(StretchState.REFLY_NEEDED) is StretchState.REFLY_NEEDED
    assert StretchState.CONFIRMED == "confirmed"
