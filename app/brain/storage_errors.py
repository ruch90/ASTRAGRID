"""Errors raised by Brain storage (F8c).

Kept in their own module so the approved F8a/F8b file errors.py stays
unchanged. Every class here still inherits from BrainError, so a caller
can catch all Brain problems with one except clause.
"""

from __future__ import annotations

import sqlite3

from app.brain.errors import BrainError


class StorageError(BrainError):
    """Something went wrong storing or reading Brain data."""


class SQLiteEnvironmentError(StorageError):
    """This computer's SQLite cannot run the Brain schema (errata A4).

    Raised before any database file is created or opened.
    """


class DatabaseRefusedError(StorageError):
    """The file is not an AstraGrid Brain database this code can open.

    Examples: wrong application_id, unknown schema version, file missing.
    """


class DatabaseRuleError(StorageError):
    """The database refused a write because it breaks a schema rule.

    `code` is the rule's stable code, e.g. "DUPLICATE_KEY" or "IMMUTABLE",
    taken from the trigger message "AG:<CODE>: <detail>". A refusal by a
    plain SQLite constraint (CHECK, NOT NULL, foreign key, STRICT type)
    has code "CONSTRAINT".
    """

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"Database refused the write ({code}): {detail}")


def translate_sqlite_error(error: sqlite3.Error) -> StorageError:
    """Turn a sqlite3 error into a named Brain error. Never hides the error.

    Callers must raise what this returns (`raise translate_sqlite_error(e) from e`).
    """
    message = str(error)
    if message.startswith("AG:"):
        code, _, detail = message[3:].partition(":")
        return DatabaseRuleError(code.strip(), detail.strip())
    if isinstance(error, sqlite3.IntegrityError):
        return DatabaseRuleError("CONSTRAINT", message)
    return StorageError(f"SQLite error: {message}")
