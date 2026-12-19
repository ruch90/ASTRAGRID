"""Shared fixtures for Brain tests.

pytest loads this file automatically; a test asks for a fixture by naming
it as a function argument. The data itself is built in fake_data.py.
"""

from __future__ import annotations

import copy

import pytest

from app.brain.tests.fake_data import build_stretch_records


@pytest.fixture
def stretch_records() -> list[dict]:
    """24 valid stretch records for a 12 km route. A fresh copy for every test."""
    return build_stretch_records()


@pytest.fixture
def one_record(stretch_records) -> dict:
    """A single valid stretch record (stretch 1, chainage 0-500 m)."""
    return copy.deepcopy(stretch_records[0])
