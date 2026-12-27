"""Read-only comparison uses public quotes and never a trading session."""
import json
from types import SimpleNamespace

import pytest

from steamdt import fetcher

CFG = {"iflow": {"min_price": 1, "max_price": 2, "platforms": "buff"},
       "pipeline": {"max_discount": 0.78, "max_final_cost_ratio": 0.80}}


def item(name="Test", buff=80, c5=75, steam=115, game=730):
    return {"marketHashName": name, "name": "测试品", "updateTime": "1788100000",
            "steamUpdateTime": 1788099800, "platformPrice": 1,
            "platformList": [
                {"platformEnum": "BUFF", "price": buff, "sellNum": 2},
                {"platformEnum": "C5", "price": c5, "sellNum": 1},
                {"platformEnum": "STEAM", "price": steam, "biddingPrice": 90,
                 "linkUrl": f"https://steamcommunity.com/market/listings/{game}/{name}"}]}


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for name in ("C5_APP_KEY", "ECO_PARTNER_ID", "ECO_PRIVATE_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)


def response(body):
    return SimpleNamespace(json=lambda: body, raise_for_status=lambda: None)


def compare(monkeypatch, rows, cfg=CFG):
    from app.services.price_comparison import compare_prices

    def post(url, **kwargs):
        assert url.startswith(fetcher.API_URL + "?")
        assert set(json.loads(kwargs["content"])["platformList"]) == {"BUFF", "C5", "YOUPIN"}
        return response({"success": True, "data": rows})

    monkeypatch.setattr(fetcher.http, "post", post)
    return compare_prices(cfg)


def test_c5_is_retained_and_ranked_independently_of_buff(monkeypatch):
    data = compare(monkeypatch, [item(), item(game=570, c5=3), item()])
    row, = data["items"]
    assert row["best"] == ["C5"] and row["saving"] == 500
    assert row["quotes"]["BUFF"]["price"] == 8000
    assert row["quotes"]["BUFF"]["status"] == "entry"
    assert row["quotes"]["C5"]["status"] == "pass"
    assert row["quotes"]["C5"]["ratio"] == .75
    assert row["net"] == 10000
    assert data["sources"]["ECO"] == "unconfigured"
    assert data["summary"]["extra"] == 1
    assert CFG["iflow"]["platforms"] == "buff"


def test_absent_stale_or_invalid_prices_cannot_win(monkeypatch):
    first = item(buff=None, c5="NaN")
    first["platformList"].append({"platformEnum": "YOUPIN", "price": 10, "sellNum": 0})
    second = item("Second", buff=80, c5=80, steam=None)
    third = item("Third", buff=0, c5=90)
    data = compare(monkeypatch, [first, second, third, item("Third", c5=1, buff=1) | {"updateTime": "1"}])
    by_name = {row["name"]: row for row in data["items"]}
    assert by_name["Test"]["best"] == []
    assert by_name["Second"]["best"] == ["BUFF", "C5"]
    assert by_name["Second"]["quotes"]["C5"]["status"] == "unknown"
    assert by_name["Third"]["quotes"]["C5"]["price"] == 9000
    assert by_name["Third"]["saving"] is None
    assert data["summary"]["extra"] == 0


def test_exact_net_floor_and_strict_entry_are_distinct(monkeypatch):
    data = compare(monkeypatch, [item(buff="80.01", c5="78.00")])
    quotes = data["items"][0]["quotes"]
    assert quotes["BUFF"]["status"] == "cap"
    assert quotes["C5"]["status"] == "entry"
    data = compare(monkeypatch, [item()], {**CFG, "pipeline": {"max_discount": None}})
    assert data["items"][0]["quotes"]["BUFF"]["status"] == "pass"


def test_official_batches_signed_and_scoped_to_candidates(monkeypatch, tmp_path):
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa, padding
    from utils.http_client import Client

    key = rsa.generate_private_key(65537, 2048)
    path = tmp_path / "key.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    monkeypatch.setenv("ECO_PRIVATE_KEY_FILE", str(path))
    monkeypatch.setenv("ECO_PARTNER_ID", "test-id")
    monkeypatch.setenv("C5_APP_KEY", "test-key")
    seen = []

    def post(client, url, **kwargs):
        body = kwargs["json"]
        assert client.follow_redirects is False
        if url == "https://openapi.c5game.com/merchant/product/price/batch":
            names = body["marketHashNames"]
            assert kwargs["params"] == {"app-key": "test-key"}
            assert body["appId"] == "730" and len(names) <= 100
            return response({"success": True, "data": {
                n: {"marketHashName": n, "price": 76, "count": 6} for n in names}})
        assert url == "https://openapi.ecosteam.cn/Api/Market/BatchSearchSellingPrice"
        names = body["HashName"]
        assert body["GameID"] == "730" and len(names) <= 100
        packed = json.dumps(names, ensure_ascii=False, separators=(",", ":"))
        msg = f"GameID=730&HashName={packed}&PartnerId=test-id&Timestamp={body['Timestamp']}"
        key.public_key().verify(base64.b64decode(body["Sign"]), msg.encode(), padding.PKCS1v15(), hashes.SHA256())
        seen.extend(names)
        return response({"ResultCode": "0", "ResultData": [
            {"HashName": n, "MinPrice": "74.01", "SellCount": "7"} for n in names]})

    monkeypatch.setattr(Client, "post", post)
    rows = [item(f"★ Gloves {idx}") for idx in range(101)]
    result = compare(monkeypatch, rows)
    assert sorted(seen) == sorted(row["marketHashName"] for row in rows)
    assert result["sources"] == {"C5": "official", "ECO": "official"}
    assert all(row["quotes"]["C5"]["price"] == 7600 and row["saving"] == 599
               and row["best"] == ["ECO"] for row in result["items"])


def test_failed_official_quote_is_labelled_and_remains_read_only(monkeypatch):
    from utils.http_client import Client

    def offline(*args, **kwargs):
        raise TimeoutError("private-key")

    monkeypatch.setenv("C5_APP_KEY", "private-key")
    monkeypatch.setattr(Client, "post", offline)
    result = compare(monkeypatch, [item()], {**CFG, "pipeline": {"target_balance": 70}})
    assert "private-key" not in str(result)
    assert result["sources"]["C5"] == "failed"
    row, = result["items"]
    assert row["quotes"]["C5"]["source"] == "SteamDT"
    assert row["quotes"]["C5"]["status"] == "budget"
    assert row["passed"] == []


def test_route_honors_active_strategy_and_reports_upstream_failure(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import strategies
    from app import strategy_engine

    app = FastAPI()
    app.include_router(strategies.router)
    client = TestClient(app)
    monkeypatch.setattr(strategy_engine, "apply_strategy_to_config", lambda config, kind: CFG)
    replies = iter([{"success": False, "errorCode": 4004, "errorMsg": "private"},
                    {"success": True, "data": [item()]}])
    monkeypatch.setattr(fetcher.http, "post", lambda *a, **kw: response(next(replies)))
    path = "/api/strategies/compare-prices"
    failed = client.post(path).json()
    assert not failed["ok"] and "private" not in str(failed)
    success = client.post(path).json()
    assert success["ok"] and success["entry"] == .78 and success["items"][0]["best"] == ["C5"]
