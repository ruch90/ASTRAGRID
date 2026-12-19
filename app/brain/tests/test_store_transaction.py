"""D6 regression tests (2026-12-12): store.transaction() translates BEGIN and COMMIT failures.

Before the fix, a locked database at BEGIN IMMEDIATE, or a failed COMMIT,
escaped as a raw sqlite3 error. Now both become named Brain errors and no
transaction is left open. The behaviour inside the block is unchanged.
"""

from __future__ import annotations

import sqlite3

import pytest

from app.brain import store
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, count, insert_job


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "brain.db"
    store.create_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    opened = store.connect(path, busy_timeout_ms=50)
    yield opened
    opened.close()


class FailingCommit:
    """Passes everything to a real connection, but fails on COMMIT."""

    def __init__(self, connection):
        self._connection = connection

    @property
    def in_transaction(self):
        return self._connection.in_transaction

    def execute(self, sql, *args):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error (simulated)")
        return self._connection.execute(sql, *args)


def test_lock_at_begin_is_translated_and_leaves_no_transaction(connection, tmp_path):
    other = sqlite3.connect(tmp_path / "brain.db", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            with store.transaction(connection):
                pytest.fail("the block must not run when BEGIN fails")
        assert not isinstance(caught.value, DatabaseRuleError)
        assert "locked" in str(caught.value)
        assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
        assert connection.in_transaction is False
    finally:
        other.execute("ROLLBACK")
        other.close()
    with store.transaction(connection):  # works again once the lock is gone
        insert_job(connection)
    assert count(connection, "jobs") == 1


def test_commit_failure_is_translated_and_rolled_back(connection):
    with pytest.raises(StorageError, match="simulated"):
        with store.transaction(FailingCommit(connection)):
            insert_job(connection)
    assert connection.in_transaction is False
    assert count(connection, "jobs") == 0


def test_error_inside_the_block_is_still_translated_and_rolled_back(connection):
    with pytest.raises(DatabaseRuleError):
        with store.transaction(connection):
            insert_job(connection)
            insert_job(connection, job_id=1)  # duplicate key
    assert connection.in_transaction is False
    assert count(connection, "jobs") == 0


def test_other_exception_inside_the_block_rolls_back_and_is_not_changed(connection):
    with pytest.raises(KeyError):
        with store.transaction(connection):
            insert_job(connection)
            raise KeyError("caller error")
    assert connection.in_transaction is False
    assert count(connection, "jobs") == 0


def test_successful_block_commits(connection):
    with store.transaction(connection):
        insert_job(connection)
    assert connection.in_transaction is False
    assert count(connection, "jobs") == 1
