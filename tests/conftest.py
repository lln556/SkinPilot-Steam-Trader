"""Synthetic terms are opt-in: no live mounts, no global authorization fixture."""
import pytest


@pytest.fixture
def reviewed_terms(monkeypatch):
    from app.services import continuation_terms
    pins = continuation_terms.Terms(
        original_minor=22500, spent_minor=1500, count=10, legacy_count=50,
        legacy_max_id=56, legacy_cost_minor=13500, offers=8,
        strategy_id="fixture.strategy", since=45.5, entry=.75, final=.80)
    monkeypatch.setattr(continuation_terms, "load", lambda: pins)
    return pins
