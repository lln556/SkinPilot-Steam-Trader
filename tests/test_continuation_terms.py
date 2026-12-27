"""No default trading authority; only an independent reviewed snapshot can supply pins."""
import json

import pytest

from app.services import continuation_terms as terms


def test_missing_or_writable_mount_does_not_authorize(monkeypatch, tmp_path):
    path = tmp_path / "terms.json"
    monkeypatch.setattr(terms, "_PATH", path)
    with pytest.raises(ValueError):
        terms.load()
    path.write_text(json.dumps(EXAMPLE))
    with pytest.raises(ValueError):
        terms.load()


EXAMPLE = dict(original_minor=22500, spent_minor=1500, count=10, legacy_count=50,
               legacy_max_id=56, legacy_cost_minor=13500, offers=8,
               strategy_id="fixture.strategy", since=45.5, entry=.75, final=.80)


def test_only_consistent_terms():
    result = terms.parse(json.dumps(EXAMPLE))
    assert result.boundary() == dict(legacy_count=50, legacy_max_id=56,
                                    legacy_cost_minor=13500, budget_minor=21000)
    for change in [dict(original_minor=1500), dict(spent_minor=-1), dict(count=True),
                   dict(legacy_count=9), dict(legacy_max_id=49), dict(offers=-1),
                   dict(strategy_id=""), dict(since=float("inf")), dict(final=1.1),
                   dict(legacy_cost_minor=1499), dict(extra=True)]:
        with pytest.raises(ValueError):
            terms.parse(json.dumps(EXAMPLE | change))
    with pytest.raises(ValueError):
        terms.parse('{"count":10,' + json.dumps(EXAMPLE)[1:])
