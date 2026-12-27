from types import SimpleNamespace

import pytest

from steamdt import fetcher


def _response(body):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)


def test_successful_empty_ranking_is_not_an_error(monkeypatch):
    monkeypatch.setattr(fetcher.http, "post", lambda *a, **k: _response({"success": True, "data": []}))
    assert fetcher.fetch_steamdt_data(attempts=1) == []


@pytest.mark.parametrize("body", [
    {"success": False, "errorCode": 108, "errorMsg": "private"},
    {"success": True, "data": None},
])
def test_failed_ranking_is_not_an_empty_market(monkeypatch, body):
    monkeypatch.setattr(fetcher.http, "post", lambda *a, **k: _response(body))
    with pytest.raises(RuntimeError) as exc:
        fetcher.fetch_steamdt_data(attempts=1)
    assert "private" not in str(exc.value)


def test_pipeline_sees_exhausted_transport_retries(monkeypatch):
    from app import pipeline

    def timeout(*args, **kwargs):
        raise TimeoutError("private")

    messages = []
    ctx = SimpleNamespace(set_status=lambda *a, **k: None, log=lambda message, *a, **k: messages.append(message))
    monkeypatch.setattr(fetcher.http, "post", timeout)
    monkeypatch.setattr(fetcher.time, "sleep", lambda _: None)
    assert pipeline._fetch_and_filter_deals(ctx, {}, 900) == (None, True)
    assert "TimeoutError" in messages[-1]
    assert "private" not in messages[-1]


def test_bands_deduplicate_rank_and_keep_empty_bands_independent(monkeypatch):
    from app.services.iflow_client import IflowClient, fetch_iflow_rows
    from steamdt.models import SteamDTRow

    calls = []
    def fetch(self, params, **kwargs):
        calls.append((params["min_price"], params["max_price"], params["page_num"], params["min_volume"]))
        return {
            1: [SteamDTRow(name="shared", min_price="2", sell_ratio="0.81", platform="buff")],
            2: [SteamDTRow(name="shared", min_price="2", sell_ratio="0.81", platform="buff")],
            5: [SteamDTRow(name="best", min_price="6", sell_ratio="0.65", platform="buff2")],
        }.get(params["min_price"], [])

    monkeypatch.setattr(IflowClient, "fetch", fetch)
    rows = fetch_iflow_rows({"iflow": {"max_price": 7}, "pipeline": {"iflow_top_n": 1}})
    assert calls == [(1, 2, 1, 20), (2, 3, 1, 20), (3, 5, 1, 20), (5, 7, 1, 20)]
    assert [r.name for r in rows] == ["best", "shared"]


def test_band_failure_cannot_silently_return_partial_ranking(monkeypatch):
    from app.services.iflow_client import IflowClient, fetch_iflow_rows
    from steamdt.models import SteamDTRow

    def fetch(self, params, **kwargs):
        if params["min_price"] == 3:
            raise fetcher.SteamDTFetchError("HTTP 503")
        return [SteamDTRow(name="first", sell_ratio="0.6")]

    monkeypatch.setattr(IflowClient, "fetch", fetch)
    with pytest.raises(fetcher.SteamDTFetchError, match="503"):
        fetch_iflow_rows({"iflow": {"min_price": 2, "max_price": 4}})
