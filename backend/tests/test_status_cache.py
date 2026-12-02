"""Tests for the status cache's freshness handling."""

import pytest

from services import status_cache


@pytest.fixture(autouse=True)
def _clean_cache():
    for d in (status_cache._caches, status_cache._distinct, status_cache._loaded_at):
        d.clear()
    yield
    for d in (status_cache._caches, status_cache._distinct, status_cache._loaded_at):
        d.clear()


def test_a_fresh_cache_answers():
    status_cache.populate("c1", {"d1": "approved"})
    assert status_cache.get("c1", "d1", max_age=300) == "approved"


def test_an_old_cache_is_ignored_when_a_max_age_is_given(monkeypatch):
    status_cache.populate("c1", {"d1": "approved"})
    status_cache._loaded_at["c1"] -= 1000          # loaded 1000s ago
    assert status_cache.get("c1", "d1", max_age=300) is None
    assert status_cache.get("c1", "d1") == "approved"   # still fine for callers that don't mind


def test_a_connection_never_loaded_has_no_fresh_answer():
    assert status_cache.get("nope", "d1", max_age=300) is None
    assert status_cache.age("nope") is None


def test_distinct_values_are_worked_out_once_at_load():
    status_cache.populate("c1", {"a": "approved", "b": "draft", "c": "approved", "d": ""})
    assert status_cache.get_distinct_values("c1") == ["approved", "draft"]
    # Callers get a copy, so changing it cannot corrupt the cache.
    status_cache.get_distinct_values("c1").append("x")
    assert status_cache.get_distinct_values("c1") == ["approved", "draft"]
