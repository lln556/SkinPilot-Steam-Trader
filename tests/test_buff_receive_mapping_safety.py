from unittest.mock import Mock

import httpx

from app import accounts, database, receive_flow
from app.services import receipt_reconciliation as receipt
from tests.test_steam_receipt_evidence import ACCOUNT, make_token


ITEM_NAME = "Danger Zone Case"


def test_accept_timeout_is_unknown_and_non_idempotent_post_is_not_retried(
    monkeypatch,
):
    calls = []

    class ProxyManager:
        def get_proxies_for_request(self, **_kwargs):
            return {}

    def timeout_once(*_args, **_kwargs):
        calls.append(True)
        raise httpx.ReadTimeout("response lost")

    monkeypatch.setattr(
        "utils.proxy_manager.get_proxy_manager",
        lambda: ProxyManager(),
    )
    monkeypatch.setattr(receive_flow.http, "post", timeout_once)

    result = receive_flow.accept_steam_trade_offer(
        "offer-1",
        {"sessionid": "session"},
    )

    assert result is None
    assert calls == [True]


def test_exact_goods_id_match_beats_older_same_name_fallback():
    pending = [
        {
            "_db_id": 1,
            "goods_id": 999,
            "name": ITEM_NAME,
            "at": 1.0,
        },
        {
            "_db_id": 2,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 2.0,
        },
    ]
    incoming = {
        "goods_id": 42,
        "market_hash_name": ITEM_NAME,
    }

    matched = receive_flow._match_purchase_for_item(incoming, pending, set())

    assert matched is not None
    assert matched["_db_id"] == 2


def test_ambiguous_name_only_match_is_rejected():
    pending = [
        {"_db_id": 1, "name": ITEM_NAME, "at": 1.0},
        {"_db_id": 2, "name": ITEM_NAME, "at": 2.0},
    ]
    incoming = {"market_hash_name": ITEM_NAME}

    assert (
        receive_flow._match_purchase_for_item(incoming, pending, set()) is None
    )


def _verified_orders(monkeypatch, purchases, task):
    """The old/new IDs in Steam trade evidence are positive decimal strings.

    Supply the buyer and the paid bill for each seller asset. Neither order
    nor recipient allocation can be inferred from the number of new copies.
    """
    from sqlmodel import create_engine
    monkeypatch.setattr(database, "_engine", create_engine("sqlite://"))
    database.init_db()
    credentials = {"steam_id": ACCOUNT,
                   "cookies": f"sessionid=session; steamLoginSecure={ACCOUNT}%7C%7C{make_token()}"}
    monkeypatch.setattr(accounts, "get_current_account", lambda: {"id": "a", "steam_id": ACCOUNT})
    monkeypatch.setattr("app.config_loader.get_steam_credentials", lambda: dict(credentials))
    buyer = Mock(verified_steam_id=ACCOUNT)
    buyer.verify_session.return_value = True
    orders, assets, mappings = [], [], []
    for row, item in zip(purchases, task["items"], strict=True):
        old_id = item["assetid"]
        oid = "bill-" + old_id
        row.update(account_id=ACCOUNT, buff_order_id=oid, price=2.10)
        asset = dict(assetid=old_id, appid=730, classid="class", contextid="2", amount=1)
        assets.append(asset)
        orders.append(dict(id=oid, goods_id=row["goods_id"], price="2.10", game="csgo",
                           buyer_steamid=ACCOUNT, buyer_pay_time=90, created_at=80,
                           state="RECEIVING", _market_hash_name=ITEM_NAME,
                           tradeofferid=task["tradeofferid"], asset_info=asset))
        mappings.append(dict(steam_id=ACCOUNT, trade_id="300", time_init=110, old_assetid=old_id,
                             assetid=str(int(old_id) + 100), appid=730, classid="class",
                             contextid="2", amount=1))
    buyer.get_purchase_history_orders.side_effect = [orders, [dict(o, state="SUCCESS") for o in orders]]
    steam = {"tradeofferid": task["tradeofferid"], "is_our_offer": False, "trade_offer_state": 2,
             "items_to_receive": assets}
    response = Mock(status_code=200)
    response.json.return_value = {"response": {"offer": steam}}
    monkeypatch.setattr(receive_flow.http, "get", Mock(return_value=response))
    monkeypatch.setattr(receipt, "_load_case_evidence", lambda *_: {"mappings": mappings})
    return {"get_buff_client": lambda: buyer, "get_steam_credentials": lambda: dict(credentials)}


def _inventory_item(assetid):
    return {"assetid": assetid, "market_hash_name": ITEM_NAME,
            "appid": 730, "contextid": "2", "classid": "class"}


def test_partial_inventory_visibility_never_persists_seller_assetid(
    monkeypatch,
):
    purchases = [
        {
            "_db_id": 1,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 1.0,
            "pending_receipt": True,
        },
        {
            "_db_id": 2,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 2.0,
            "pending_receipt": True,
        },
    ]
    task = {
        "tradeofferid": "501",
        "created_at": 100,
        "items": [
            {
                "assetid": "101",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            },
            {
                "assetid": "102",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            },
        ],
    }
    accepted = {"value": False}

    def get_purchases():
        return [dict(row) for row in purchases]

    def update_purchase_by_id(db_id, data):
        row = next(row for row in purchases if row["_db_id"] == db_id)
        row.update(data)
        return True

    def accept_offer(*_args, **_kwargs):
        accepted["value"] = True
        return True

    def scan_inventory():
        if not accepted["value"]:
            return True, [], ""
        # Steam inventory propagation is incomplete: only one of the two
        # received assets is visible so far.
        return (
            True,
            [
                _inventory_item("201")
            ],
            "",
        )

    monkeypatch.setattr(
        receive_flow,
        "fetch_buff_steam_trade",
        lambda _client: (True, [task], ""),
    )
    monkeypatch.setattr(receive_flow, "accept_steam_trade_offer", accept_offer)
    monkeypatch.setattr(
        receive_flow,
        "jittered_sleep",
        lambda *_args, **_kwargs: None,
    )

    receive_flow.try_receive_once(
        get_purchases=get_purchases,
        update_purchase=lambda *_args, **_kwargs: False,
        **_verified_orders(monkeypatch, purchases, task),
        scan_inventory=scan_inventory,
        update_purchase_by_id=update_purchase_by_id,
    )

    assigned = [row for row in purchases if row.get("assetid")]
    still_pending = [
        row
        for row in purchases
        if row.get("pending_receipt") and not row.get("assetid")
    ]

    assert [row["assetid"] for row in assigned] == ["201"]
    assert [row["_db_id"] for row in still_pending] == [2]
    assert not {
        "101",
        "102",
    }.intersection(row.get("assetid") for row in purchases)


def test_inventory_poll_waits_for_all_new_assets_and_excludes_old_same_name(
    monkeypatch,
):
    purchases = [
        {
            "_db_id": 1,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 1.0,
            "pending_receipt": True,
        },
        {
            "_db_id": 2,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 2.0,
            "pending_receipt": True,
        },
    ]
    task = {
        "tradeofferid": "501",
        "created_at": 100,
        "items": [
            {
                "assetid": "101",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            },
            {
                "assetid": "102",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            },
        ],
    }
    accepted = {"value": False}
    post_scans = {"value": 0}

    def get_purchases():
        return [dict(row) for row in purchases]

    def update_purchase_by_id(db_id, data):
        row = next(row for row in purchases if row["_db_id"] == db_id)
        row.update(data)
        return True

    def accept_offer(*_args, **_kwargs):
        accepted["value"] = True
        return True

    def scan_inventory():
        existing = _inventory_item("personal-existing-same-name")
        if not accepted["value"]:
            return True, [existing], ""
        post_scans["value"] += 1
        visible = [existing, _inventory_item("201")]
        if post_scans["value"] >= 2:
            visible.append(_inventory_item("202"))
        return True, visible, ""

    monkeypatch.setattr(
        receive_flow,
        "fetch_buff_steam_trade",
        lambda _client: (True, [task], ""),
    )
    monkeypatch.setattr(receive_flow, "accept_steam_trade_offer", accept_offer)
    monkeypatch.setattr(
        receive_flow,
        "jittered_sleep",
        lambda *_args, **_kwargs: None,
    )

    received = receive_flow.try_receive_once(
        get_purchases=get_purchases,
        update_purchase=lambda *_args, **_kwargs: False,
        **_verified_orders(monkeypatch, purchases, task),
        scan_inventory=scan_inventory,
        update_purchase_by_id=update_purchase_by_id,
    )

    assert received == 2
    assert post_scans["value"] == 2
    assert [row["assetid"] for row in purchases] == [
        "201",
        "202",
    ]


def test_failed_pre_accept_inventory_snapshot_leaves_offer_unaccepted(
    monkeypatch,
):
    purchases = [
        {
            "_db_id": 1,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 1.0,
            "pending_receipt": True,
        }
    ]
    task = {
        "tradeofferid": "501",
        "created_at": 100,
        "items": [
            {
                "assetid": "100",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            }
        ],
    }
    accepted = []

    monkeypatch.setattr(
        receive_flow,
        "fetch_buff_steam_trade",
        lambda _client: (True, [task], ""),
    )
    monkeypatch.setattr(
        receive_flow,
        "accept_steam_trade_offer",
        lambda *_args, **_kwargs: accepted.append(True) or True,
    )

    scan = Mock(return_value=(False, [], "inventory unavailable"))
    received = receive_flow.try_receive_once(
        get_purchases=lambda: [dict(row) for row in purchases],
        update_purchase=lambda *_args, **_kwargs: False,
        **_verified_orders(monkeypatch, purchases, task),
        scan_inventory=scan,
        update_purchase_by_id=lambda *_args, **_kwargs: True,
    )

    assert received == 0
    assert accepted == []
    scan.assert_called_once()
    assert purchases[0]["pending_receipt"] is True
    assert not purchases[0].get("assetid")


def test_unmatched_offer_is_never_accepted_or_scanned(monkeypatch):
    purchases = [
        {
            "_db_id": 1,
            "goods_id": 999,
            "name": ITEM_NAME,
            "at": 1.0,
            "pending_receipt": True,
        }
    ]
    task = {
        "tradeofferid": "502",
        "created_at": 100,
        "items": [
            {
                "assetid": "100",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            }
        ],
    }
    accepted = []
    scans = []

    monkeypatch.setattr(
        receive_flow,
        "fetch_buff_steam_trade",
        lambda _client: (True, [task], ""),
    )
    monkeypatch.setattr(
        receive_flow,
        "accept_steam_trade_offer",
        lambda *_args, **_kwargs: accepted.append(True) or True,
    )

    received = receive_flow.try_receive_once(
        get_purchases=lambda: [dict(row) for row in purchases],
        update_purchase=lambda *_args, **_kwargs: False,
        **_verified_orders(monkeypatch, purchases, task),
        scan_inventory=lambda: scans.append(True) or (True, [], ""),
        update_purchase_by_id=lambda *_args, **_kwargs: True,
    )

    assert received == 0
    assert accepted == []
    assert scans == []


def test_unknown_accept_result_is_reconciled_from_inventory(monkeypatch):
    purchases = [
        {
            "_db_id": 1,
            "goods_id": 42,
            "name": ITEM_NAME,
            "at": 1.0,
            "pending_receipt": True,
        }
    ]
    task = {
        "tradeofferid": "503",
        "created_at": 100,
        "items": [
            {
                "assetid": "100",
                "goods_id": 42,
                "market_hash_name": ITEM_NAME,
            }
        ],
    }
    accepted = {"attempted": False}

    def get_purchases():
        return [dict(row) for row in purchases]

    def update_purchase_by_id(db_id, data):
        row = next(row for row in purchases if row["_db_id"] == db_id)
        row.update(data)
        return True

    def accept_unknown(*_args, **_kwargs):
        accepted["attempted"] = True
        return None

    def scan_inventory():
        if not accepted["attempted"]:
            return True, [], ""
        return (
            True,
            [
                _inventory_item("200")
            ],
            "",
        )

    monkeypatch.setattr(
        receive_flow,
        "fetch_buff_steam_trade",
        lambda _client: (True, [task], ""),
    )
    monkeypatch.setattr(
        receive_flow,
        "accept_steam_trade_offer",
        accept_unknown,
    )
    monkeypatch.setattr(
        receive_flow,
        "jittered_sleep",
        lambda *_args, **_kwargs: None,
    )

    received = receive_flow.try_receive_once(
        get_purchases=get_purchases,
        update_purchase=lambda *_args, **_kwargs: False,
        **_verified_orders(monkeypatch, purchases, task),
        scan_inventory=scan_inventory,
        update_purchase_by_id=update_purchase_by_id,
    )

    assert received == 1
    assert purchases[0]["assetid"] == "200"
    assert purchases[0]["pending_receipt"] is False
