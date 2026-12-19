"""Errors raised by the AstraGrid Brain (Person B).

Every Brain error inherits from BrainError, so a caller (for example
Person C's server) can catch all Brain problems with one except clause,
or catch a specific error when it needs to react differently.

Only the errors needed by the current step exist here. Further errors
(unknown stretch, settings problems) are added in the step that first
needs them.
"""

from __future__ import annotations


class BrainError(Exception):
    """Base class for every error raised by the Brain."""


class UnknownStateError(BrainError, ValueError):
    """A value was given that is not one of the seven ledger states.

    Also a ValueError, because the problem is a bad input value.
    """

    def __init__(self, value: object, valid_states: tuple[str, ...]) -> None:
        self.value = value
        self.valid_states = valid_states
        super().__init__(
            f"Unknown ledger state {value!r}. "
            f"Valid states are: {', '.join(valid_states)}."
        )


class ForbiddenTransitionError(BrainError):
    """A requested state change is not in the handbook's allowed list.

    The attributes let callers (and the event log later) see exactly what
    was asked for and what would have been allowed instead.
    """

    def __init__(
        self,
        from_state: str,
        to_state: str,
        allowed_targets: tuple[str, ...],
        explanation: str = "",
    ) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.allowed_targets = allowed_targets
        self.explanation = explanation

        if allowed_targets:
            allowed_text = (
                f"From {from_state!r} the allowed next states are: "
                f"{', '.join(allowed_targets)}."
            )
        else:
            allowed_text = f"No state change is allowed from {from_state!r}."

        message = f"Forbidden state change {from_state!r} -> {to_state!r}. {allowed_text}"
        if explanation:
            message = f"{message} {explanation}"
        super().__init__(message)


class ContractError(BrainError, ValueError):
    """One incoming record does not match the shared contract (Handbook s.9).

    Examples: a missing field, a misspelt field name, text where a number
    is required, a latitude of 95. The record is rejected as a whole;
    nothing in it is guessed, trimmed or repaired.
    """

    def __init__(self, record: str, field: str | None, problem: str) -> None:
        self.record = record    # which record, e.g. "stretch record #3 (stretch_id 4)"
        self.field = field      # which field, or None if the whole record is wrong
        self.problem = problem  # what is wrong, in plain words
        location = f"{record}, field {field!r}" if field else record
        super().__init__(f"Invalid {location}: {problem}")


class StretchSetError(BrainError, ValueError):
    """The set of stretch records is wrong as a whole, even if each record is valid.

    Examples: two stretches with the same stretch_id, or a gap in the
    chainage between two stretches.
    """
