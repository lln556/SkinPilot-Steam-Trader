import hashlib
import threading
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from app.operation_mode import require_business
from app.services.buff_auth import get_buff_auth_lock
from buff import (
    BuffBuyer,
    BuffWriteResultUnknown,
    PAY_METHOD_WECHAT,
)
from buff.buyer import preview_is_uncommitted, preview_matches_request
from buff.order_identity import matches_channel
from buff.payment_capability import PaymentCapability, PaymentReason, assess_payment, configured_channel


logger = logging.getLogger(__name__)
buff_timeout = 15
BUFF_ACCOUNT_ID = "default"


def count_lowest_price_orders(orders: List[dict]) -> Tuple[float, int]:
    if not orders:
        return 0.0, 0
    lowest = float(orders[0].get("price", 0))
    if lowest <= 0:
        return 0.0, 0
    count = 0
    for order in orders:
        try:
            price = float(order.get("price", 0))
        except (ValueError, TypeError):
            continue
        if abs(price - lowest) < 1e-6:
            count += 1
        elif price < lowest:
            lowest = price
            count = 1
    return lowest, count


def first_order_at_price(orders: List[dict], price: float) -> Optional[dict]:
    for order in orders:
        try:
            order_price = float(order.get("price", 0))
        except (ValueError, TypeError):
            continue
        if abs(order_price - price) < 1e-6:
            return order
    return None


class BuffBindingChanged(ValueError):
    """The current BUFF session no longer owns a verified checkout."""


class BuffClient:
    """Generation-aware BUFF facade.

    One authentication lock covers each logical operation so browser login,
    keepalive and checkout cannot mutate the same account session concurrently.
    Non-idempotent writes intentionally have no generic retry decorator.
    """

    supports_batch_buy = False
    batch_pay_methods = ("wechat", "alipay")

    def __init__(
        self,
        cookies: str,
        pay_method: str = "alipay",
        timeout_sec: int = buff_timeout,
        *,
        user_agent: Optional[str] = None,
        credential_generation: int = 0,
        credentials_provider: Optional[Callable[[], dict]] = None,
        credentials_update_callback: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._pay_method = pay_method.strip().lower() if isinstance(pay_method, str) else ""
        self._pay_method_id = configured_channel(self._pay_method)
        self._timeout = timeout_sec
        self._credentials_provider = credentials_provider
        self._credentials_update_callback = credentials_update_callback
        self._credential_generation = self._as_generation(credential_generation)
        self._cookies = cookies or ""
        self._user_agent = (user_agent or "").strip() or None
        self._steam_id = ""
        self._client_lock = threading.RLock()
        self._auth_lock = get_buff_auth_lock()
        self._buyer = self._new_buyer(self._cookies, self._user_agent)

    @property
    def single_pay_method(self):
        return self._pay_method_id

    @staticmethod
    def _as_generation(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _new_buyer(self, cookies: str, user_agent: Optional[str]) -> BuffBuyer:
        return BuffBuyer(
            cookies,
            pay_method=self._pay_method_id,
            user_agent=user_agent,
            account_id=BUFF_ACCOUNT_ID,
            request_timeout=self._timeout,
            steam_id=self._steam_id,
        )

    def _ensure_current_buyer(self) -> BuffBuyer:
        if self._credentials_provider is None:
            return self._buyer
        credentials = self._credentials_provider() or {}
        generation = self._as_generation(credentials.get("generation"))
        cookies = str(credentials.get("cookies") or "")
        user_agent = str(credentials.get("user_agent") or "").strip() or None
        if (
            generation == self._credential_generation
            and cookies == self._cookies
            and user_agent == self._user_agent
        ):
            return self._buyer

        old_buyer = self._buyer
        # An external credential replacement is not a verified cookie rotation.
        self._steam_id = ""
        self._buyer = self._new_buyer(cookies, user_agent)
        self._cookies = cookies
        self._user_agent = user_agent
        self._credential_generation = generation
        close = getattr(old_buyer, "close", None)
        if callable(close):
            close()
        return self._buyer

    def _persist_rotated_cookies(self, buyer: BuffBuyer) -> None:
        if self._credentials_update_callback is None:
            return
        latest = buyer.export_cookie_string()
        if not latest or latest == self._cookies:
            return
        self._credentials_update_callback(latest, buyer.user_agent)
        self._cookies = latest
        self._user_agent = buyer.user_agent
        if self._credentials_provider is not None:
            current = self._credentials_provider() or {}
            self._credential_generation = self._as_generation(
                current.get("generation")
            )

    def get_credential_identity(self) -> Dict[str, Any]:
        """Return a non-secret identity for checkout continuity checks."""

        require_business()
        with self._auth_lock:
            with self._client_lock:
                if self._credentials_provider is not None:
                    credentials = self._credentials_provider() or {}
                    generation = self._as_generation(credentials.get("generation"))
                    cookies = str(credentials.get("cookies") or "")
                    user_agent = (
                        str(credentials.get("user_agent") or "").strip() or None
                    )
                else:
                    generation = self._credential_generation
                    cookies = self._cookies
                    user_agent = self._user_agent
                digest = hashlib.sha256(
                    f"{cookies}\0{user_agent or ''}".encode(
                        "utf-8", errors="replace"
                    )
                ).hexdigest()
                return {
                    "credential_generation": generation,
                    "credential_fingerprint": digest,
                }

    def _run(self, operation: Callable[[BuffBuyer], Any]) -> Any:
        require_business()
        with self._auth_lock:
            with self._client_lock:
                buyer = self._ensure_current_buyer()
                try:
                    return operation(buyer)
                finally:
                    try:
                        self._persist_rotated_cookies(buyer)
                    except Exception as exc:
                        # Cookie persistence is important but must never replace
                        # a rate-limit/risk/write-unknown exception from BUFF.
                        logger.exception("持久化 BUFF 轮换 Cookie 失败: %s", exc)

    def close(self) -> None:
        with self._client_lock:
            close = getattr(self._buyer, "close", None)
            if callable(close):
                close()

    def get_sell_orders(self, goods_id: int, game: str = "csgo") -> Optional[list]:
        return self._run(lambda buyer: buyer.get_sell_orders(goods_id, game))

    def verify_session(self, game: str = "csgo") -> bool:
        def operation(buyer: BuffBuyer) -> bool:
            self._steam_id = ""
            verified = bool(buyer.verify_session(game))
            self._steam_id = buyer.steam_id if verified else ""
            return verified

        return bool(self._run(operation))

    @property
    def verified_steam_id(self) -> str:
        require_business()
        with self._auth_lock, self._client_lock:
            buyer = self._ensure_current_buyer()
            return self._steam_id if self._steam_id == buyer.steam_id else ""

    def get_steam_trades(self) -> Optional[list]:
        return self._run(lambda buyer: buyer.get_steam_trades())

    def _run_bound(self, steam_id: str, operation: Callable[[BuffBuyer], Any]) -> Any:
        def checked(buyer: BuffBuyer):
            # _run may have reloaded the credentials since the caller checked.
            if not steam_id or self._steam_id != steam_id or buyer.steam_id != steam_id:
                raise BuffBindingChanged("BUFF 绑定未核实或已变更，暂停履约")
            return operation(buyer)

        return self._run(checked)

    def get_order_payment(self, game: str, order_id: str, goods_id: int, price: str) -> dict:
        try:
            return self._run_bound(self._steam_id, lambda buyer: buyer.get_order_payment(
                game, order_id, goods_id, price,
            ))
        except BuffBindingChanged:
            return {"paid": False, "order_id": order_id, "state": "UNKNOWN", "identity_conflict": True}

    def get_goods_steam_price_cny(
        self, search_name: str, game: str = "csgo"
    ) -> Optional[float]:
        return self._run(
            lambda buyer: buyer.get_goods_steam_price_cny(search_name, game)
        )

    def ask_seller_to_send(
        self, bill_order_id_or_ids: Union[str, List[str]], game: str = "csgo"
    ) -> bool:
        return self._run_bound(
            self._steam_id, lambda buyer: buyer.ask_seller_to_send(bill_order_id_or_ids, game),
        )

    def create_order(
        self,
        game: str,
        goods_id: int,
        sell_order_id: str,
        price: str,
        *,
        on_created: Optional[Callable[[str], None]] = None,
        preview: Optional[dict] = None,
        can_create: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        def operation(buyer: BuffBuyer) -> Dict[str, Any]:
            if not matches_channel({"pay_method": getattr(buyer, "pay_method", None)}, self.single_pay_method):
                return {"success": False, "created": False, "code": "BUY_CANCELLED",
                        "msg": "当前支付渠道与原请求不符，未创建订单"}
            return buyer.create_order(
                game,
                goods_id,
                sell_order_id,
                price,
                on_created=on_created,
                preview=preview,
                **({"can_create": can_create} if can_create is not None else {}),
            )

        return self._run(operation)

    def get_purchase_history_orders(self, game: str, order_ids: list) -> list:
        return self._run(lambda buyer: buyer.get_purchase_history_orders(game, order_ids))

    def get_last_offer_error(self, order_id: str) -> str:
        return self._run(lambda buyer: str(
            getattr(buyer, "last_offer_errors", {}).get(str(order_id)) or ""))

    def send_buyer_offer(
        self, game: str, order_id: str, goods_id: int, price: str,
        steam_cookies: str, steam_id: str, market_hash_name: str,
        sell_order_id: str = "", pay_method: Optional[int] = None,
    ) -> dict:
        return self._run_bound(steam_id, lambda buyer: buyer.send_buyer_offer(
            game, order_id, goods_id, price, steam_cookies, steam_id, market_hash_name, sell_order_id, pay_method,
        ))

    def prepare_single_buy(
        self,
        game: str,
        goods_id: int,
        sell_order_id: str,
        price: str,
        *,
        can_preview: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Complete BUFF's read-only preview before a checkout intent is written."""

        def rejected(
            capability: PaymentCapability, code: str = "PAY_METHOD_UNAVAILABLE",
        ) -> Dict[str, Any]:
            return {
                "success": False,
                "created": False,
                "code": code,
                "msg": capability.preflight_message,
                "payment_capability": capability.public(),
            }

        def operation(buyer: BuffBuyer) -> Dict[str, Any]:
            options = {"can_preview": can_preview} if can_preview is not None else {}
            preview = buyer.preview_buy(game, goods_id, sell_order_id, price, **options)
            if not isinstance(preview, dict):
                return rejected(PaymentCapability(
                    PaymentReason.PREVIEW_INVALID, "BUFF 购买预检返回格式异常",
                ), "PREVIEW_INVALID")
            if preview.get("code") != "OK":
                return rejected(PaymentCapability(
                    PaymentReason.PREVIEW_REJECTED,
                    "BUFF 购买预检未通过",
                ), "REJECTED" if preview.get("code") == "REJECTED" else "PREVIEW_REJECTED")

            data = preview.get("data")
            capability = assess_payment(data, getattr(buyer, "pay_method", None), price=price)
            if capability.reason is PaymentReason.PREVIEW_INVALID:
                return rejected(capability, "PREVIEW_INVALID")
            if capability.error and not capability.can_check_another_listing:
                return rejected(capability)

            if (not preview_is_uncommitted(preview)
                    or not matches_channel({"pay_method": buyer.pay_method}, self.single_pay_method)
                    or not preview_matches_request(data, game, goods_id, sell_order_id, getattr(buyer, "steam_id", None))):
                return rejected(PaymentCapability(
                    PaymentReason.PREVIEW_MISMATCH, "预检与原购买请求不符，本次不创建订单",
                ))

            if capability.error:
                # Never copy a retry hint from the wire or interpret untrusted text.
                result = rejected(capability)
                if all(part.get(k) in (None, "") for part in (preview, data) for k in ("msg", "message")):
                    result["can_check_another_listing"] = True
                return result

            # A buyer-specific veto may narrow, never grant, eligibility. Both
            # checks are local to this exact preview; do not request another.
            error = buyer._preview_payment_error(data)
            if error:
                return rejected(PaymentCapability(PaymentReason.PREVIEW_REJECTED, error))
            return {"success": True, "created": False, "preview": preview}

        return self._run(operation)

    def try_batch_buy(
        self,
        goods_id: int,
        game: str,
        orders: List[dict],
        unit_price: float,
        num: int,
        *,
        on_created: Optional[Callable[[str], None]] = None,
        can_create: Optional[Callable[[], bool]] = None,
    ) -> Optional[Dict[str, Any]]:
        def operation(buyer: BuffBuyer) -> Dict[str, Any]:
            preview = buyer.prepare_batch_buy(goods_id, game, orders, unit_price, num)
            if not preview.get("success"):
                return preview
            if can_create is not None and not can_create():
                return {"success": False, "created": False, "code": "BATCH_CANCELLED",
                        "msg": "批量预检后任务已停止或购买时间窗已关闭，未创建批次"}
            batch_id = buyer.batch_buy_create(goods_id, unit_price, num, game)
            if on_created is not None:
                try:
                    on_created(batch_id)
                except Exception as exc:
                    error = BuffWriteResultUnknown(
                        "BUFF 批次已创建，但批次号未能写入本地对账门禁", method="POST",
                    )
                    error.batch_id = batch_id
                    raise error from exc
            pay_type = "wechat" if buyer.pay_method == PAY_METHOD_WECHAT else "alipay"
            return {"success": True, "created": True, "batch_id": batch_id,
                    "pay_type": pay_type, "total_price": preview["total_price"]}

        return self._run(operation)

    def batch_buy_find_and_finalize(
        self,
        goods_id: int,
        game: str,
        max_price: float,
        num: int,
        batch_id: str,
        *,
        on_match: Optional[
            Callable[[Dict[str, Any], List[Dict[str, Any]]], None]
        ] = None,
    ) -> List[Dict[str, Any]]:
        def operation(buyer: BuffBuyer) -> List[Dict[str, Any]]:
            matched: List[Dict[str, Any]] = []
            seen_sell_order_ids = set()
            seen_bill_order_ids = set()
            try:
                orders = buyer.batch_buy_orders_for_finalize(goods_id, game, max_price, num, batch_id)
            except Exception as exc:
                setattr(exc, "partial_results", list(matched))
                setattr(exc, "batch_id", str(batch_id))
                raise
            if not orders:
                return []
            for order in orders:
                if len(matched) >= num:
                    break
                sell_order_id = str(order.get("id") or "").strip()
                if (
                    not sell_order_id
                    or sell_order_id == "0"
                    or sell_order_id in seen_sell_order_ids
                ):
                    continue
                try:
                    price = float(order.get("price", 0))
                except (ValueError, TypeError):
                    continue
                if price <= max_price:
                    seen_sell_order_ids.add(sell_order_id)
                    try:
                        bill_order_id = buyer.batch_buy_finalize(
                            game,
                            goods_id,
                            sell_order_id,
                            str(order.get("price", "")),
                            batch_id,
                        )
                    except Exception as exc:
                        # Preserve every already-created bill for immediate
                        # persistence by the pipeline before it halts.
                        setattr(exc, "partial_results", list(matched))
                        setattr(exc, "batch_id", str(batch_id))
                        raise
                    if bill_order_id:
                        normalized_bill_id = str(bill_order_id).strip()
                        if (
                            not normalized_bill_id
                            or normalized_bill_id == "0"
                            or normalized_bill_id in seen_bill_order_ids
                        ):
                            error = BuffWriteResultUnknown(
                                "BUFF 批量核销返回了空值或重复订单号，无法确认完整件数",
                                method="POST",
                            )
                            error.partial_results = list(matched)
                            error.batch_id = str(batch_id)
                            raise error
                        seen_bill_order_ids.add(normalized_bill_id)
                        match = {
                            "id": sell_order_id,
                            "price": price,
                            "bill_order_id": normalized_bill_id,
                        }
                        matched.append(match)
                        if on_match is not None:
                            try:
                                # Persist the newly-created external id before
                                # attempting another non-idempotent finalize.
                                on_match(dict(match), list(matched))
                            except Exception as exc:
                                setattr(exc, "partial_results", list(matched))
                                setattr(exc, "batch_id", str(batch_id))
                                raise
                    else:
                        # A definitive non-OK response may be safe for this
                        # sell order, but continuing through more POSTs in the
                        # same paid batch is not.  Return the known partial set
                        # and require reconciliation.
                        break
            return matched

        return self._run(operation)


def create_buff_client_from_config(credentials: dict, config: dict) -> BuffClient:
    from app.config_loader import get_buff_credentials, update_buff_creds

    credentials = credentials or {}
    buff_cfg = config.get("buff", {})

    def persist_rotated_cookies(cookies: str, user_agent: str) -> None:
        # Preserve the authentication source; only the server-issued CookieJar
        # and the UA bound to it are refreshed here.
        update_buff_creds(cookies, user_agent=user_agent)

    return BuffClient(
        str(credentials.get("cookies") or ""),
        pay_method=buff_cfg.get("pay_method", "alipay"),
        timeout_sec=buff_timeout,
        user_agent=str(credentials.get("user_agent") or "").strip() or None,
        credential_generation=credentials.get("generation", 0),
        credentials_provider=get_buff_credentials,
        credentials_update_callback=persist_rotated_cookies,
    )
