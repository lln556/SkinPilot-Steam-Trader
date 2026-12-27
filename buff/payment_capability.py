"""Local evidence for a single BUFF payment, not proof of a charge. No I/O."""

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from .order_identity import matches_charge


AUTOPAY_DISABLED = "该支付方式未开启自动付款，本次不创建订单"
AUTOPAY_UNVERIFIED = "未能确认该渠道的自动扣款资格，本次不创建订单"
_UNAVAILABLE = "BUFF 购买预检显示当前支付方式不可用"
_AUTH_ERROR = "该支付方式需要额外授权或授权状态不明，本次不创建订单"
_FEE_ERROR = "预检包含未计入预算的手续费，本次不创建订单"


def configured_channel(method) -> int | None:
    """A misspelling must not choose a different payment instrument."""
    return {"alipay": 49, "wechat": 6}.get(method.strip().lower()) if isinstance(method, str) else None


class PaymentReason(str, Enum):
    ELIGIBLE = "eligible"
    PREVIEW_INVALID = "preview_invalid"
    PREVIEW_MISMATCH = "preview_mismatch"
    PREVIEW_REJECTED = "preview_rejected"
    PAY_METHOD_INVALID = "pay_method_invalid"
    PAY_METHODS_INVALID = "pay_methods_invalid"
    CHANNEL_UNSUPPORTED = "channel_unsupported"
    CHANNEL_INVALID = "channel_invalid"
    CHANNEL_DUPLICATE = "channel_duplicate"
    FREE_PAY_ONLY = "free_pay_only"
    FREE_PASSWORD_MISSING = "free_password_missing"
    FREE_PASSWORD_DISABLED = "free_password_disabled"
    FREE_PASSWORD_INVALID = "free_password_invalid"
    EXTRA_AUTHORIZATION = "extra_authorization"
    AUTHORIZATION_INVALID = "authorization_invalid"
    FEE_MISSING = "fee_missing"
    FEE_INVALID = "fee_invalid"
    FEE_NONZERO = "fee_nonzero"
    NOT_CLICKABLE = "not_clickable"
    BUTTON_INVALID = "button_invalid"
    CHANNEL_ERROR = "channel_error"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    AVAILABILITY_INVALID = "availability_invalid"


_Flag = bool | Literal["missing", "invalid"]
_UNQUOTED = object()


@dataclass(frozen=True)
class PaymentCapability:
    reason: PaymentReason
    error: str = field(repr=False)
    free_pay: _Flag | None = None
    free_password: _Flag | None = None
    # A local hint for one more read, not authorization and never part of public().
    can_check_another_listing: bool = field(default=False, repr=False)

    @property
    def preflight_message(self) -> str:
        # A channel's free-form button text must not impersonate an AUTOPAY_* notice.
        if self.reason in (PaymentReason.NOT_CLICKABLE, PaymentReason.BUTTON_INVALID):
            return _UNAVAILABLE
        if self.reason == PaymentReason.PREVIEW_REJECTED:
            return "BUFF 购买预检未通过"
        return self.error

    def public(self) -> dict[str, str | bool]:
        """Only closed categories; never include messages, identifiers or raw preview data."""
        result: dict[str, str | bool] = {
            "reason": self.reason.value,
            "eligible": self.reason is PaymentReason.ELIGIBLE,
        }
        if self.free_password is not None and self.free_pay is not None:
            result.update(free_pay=self.free_pay, free_password=self.free_password)
        return result


def _flag(channel: dict, name: str) -> _Flag:
    if name not in channel:
        return "missing"
    value = channel[name]
    if type(value) is bool:
        return value
    if name == "free_password" and type(value) is str and value in ("true", "false"):
        return value == "true"
    return "invalid"


def _fee_problem(channel: dict, key: str = "pay_fee_rate") -> PaymentReason | None:
    if key not in channel:
        return PaymentReason.FEE_MISSING
    fee = channel[key]
    if type(fee) is int:
        if fee == 0:
            return None
        return PaymentReason.FEE_NONZERO if fee > 0 else PaymentReason.FEE_INVALID
    # No truthiness, Decimal extensions, signs, whitespace or exponent notation.
    if type(fee) not in (str, float) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", str(fee)):
        return PaymentReason.FEE_INVALID
    if not re.fullmatch(r"0(?:\.0+)?", str(fee)):
        return PaymentReason.FEE_NONZERO
    return None


def _availability_problem(channel: dict) -> PaymentReason | None:
    clickable = channel.get("btn_clickable")
    if clickable is not True:
        return PaymentReason.NOT_CLICKABLE if clickable is False else PaymentReason.BUTTON_INVALID
    if channel.get("error") not in (None, ""):
        return PaymentReason.CHANNEL_ERROR
    if channel.get("enough") is False:
        return PaymentReason.INSUFFICIENT_FUNDS
    if channel.get("enough", True) is not True:
        return PaymentReason.AVAILABILITY_INVALID
    return None


def _matches_preview_charge(data: dict, channel: dict, price) -> bool:
    # No discount contract: each supplied price is an independent veto, never
    # a replacement quote. Reuse the strict price/total/fee parser for each.
    checks = [data, channel]
    for part in (data, channel):
        for key in ("original_price", "discounted_price", "real_price_without_discount"):
            if key in part:
                checks.append({"price": part[key]})

    if price is _UNQUOTED:
        # The legacy local veto has no quote; only check internal consistency.
        # An explicitly supplied null is never this legacy call.
        price = next((row[key] for row in checks for key in ("price", "price_with_pay_fee")
                      if key in row), _UNQUOTED)
        if price is _UNQUOTED:
            return all(_fee_problem(row, "pay_channel_fee") is None
                       for row in (data, channel) if "pay_channel_fee" in row)
    return all(matches_charge(row, price, require_price=False) for row in checks)


def _payment_terms_problem(preview_data, selected, price):
    for key in ("sub_pay", "ejzb_auth"):
        flag = selected.get(key, False)
        if flag is True:
            return (PaymentReason.EXTRA_AUTHORIZATION, _AUTH_ERROR)
        if flag is not False:
            return (PaymentReason.AUTHORIZATION_INVALID, _AUTH_ERROR)
    problem = _fee_problem(selected)
    if problem:
        return (problem, _FEE_ERROR)
    if not _matches_preview_charge(preview_data, selected, price):
        return (PaymentReason.FEE_INVALID, "预检金额或手续费与原报价不符，本次不创建订单")
    return None


def assess_payment(preview_data: dict, pay_method, *, price=_UNQUOTED) -> PaymentCapability:
    """Assess only the requested single-item channel, never a fallback or default."""
    if not isinstance(preview_data, dict):
        return PaymentCapability(PaymentReason.PREVIEW_INVALID, "BUFF 购买预检返回格式异常")
    methods = preview_data.get("pay_methods")
    if not isinstance(methods, list):
        return PaymentCapability(PaymentReason.PAY_METHODS_INVALID, "BUFF 购买预检未返回支付方式")
    # Only single-item Alipay and WeChat, not history or batch aliases.
    if type(pay_method) not in (int, str) or pay_method not in (49, "49", 6, "6"):
        return PaymentCapability(PaymentReason.PAY_METHOD_INVALID, "BUFF 购买预检不支持当前支付方式")

    requested = (int(pay_method), str(pay_method))
    selected = None
    for item in methods:
        value = item.get("value") if isinstance(item, dict) else None
        # Dropping a malformed row could hide a conflicting second 49 (49.0, "049", ...).
        if not ((type(value) is int and value > 0)
                or (type(value) is str and re.fullmatch(r"[1-9][0-9]*", value))):
            return PaymentCapability(PaymentReason.CHANNEL_INVALID, "BUFF 购买预检返回支付渠道格式异常")
        if value not in requested:
            continue
        if selected is not None:
            return PaymentCapability(PaymentReason.CHANNEL_DUPLICATE, "BUFF 购买预检返回重复支付渠道，本次不创建订单")
        selected = item
    if selected is None:
        return PaymentCapability(PaymentReason.CHANNEL_UNSUPPORTED, f"BUFF 购买预检不支持当前支付方式 {pay_method}")

    permission = _flag(selected, "free_password")
    free_pay = _flag(selected, "free_pay")

    terms_problem = _payment_terms_problem(preview_data, selected, price)

    def decision(reason: PaymentReason, error: str) -> PaymentCapability:
        # Missing permission can never authorize this sale. It need not block a
        # separate read if the *only* availability issue is a disabled button.
        another = (reason is PaymentReason.NOT_CLICKABLE and price is not _UNQUOTED
                   and not terms_problem and selected.get("enough") is True
                   and all(selected.get(k) in (None, "") for k in ("error", "btn_text", "msg", "message")))
        return PaymentCapability(reason, error, free_pay, permission, can_check_another_listing=another)

    unavailable = _availability_problem(selected)
    # free_pay changes only the diagnostic for missing evidence, never permission.
    if permission is False:
        return decision(PaymentReason.FREE_PASSWORD_DISABLED, AUTOPAY_DISABLED)
    if permission == "missing":
        if unavailable:
            return decision(unavailable, _UNAVAILABLE)
        reason = PaymentReason.FREE_PAY_ONLY if free_pay is True else PaymentReason.FREE_PASSWORD_MISSING
        return decision(reason, AUTOPAY_UNVERIFIED)
    if permission is not True:
        return decision(PaymentReason.FREE_PASSWORD_INVALID, AUTOPAY_UNVERIFIED)
    if terms_problem:
        return decision(*terms_problem)
    if unavailable:
        # Preserve button text only for the legacy, unpriced, authorized check.
        if price is _UNQUOTED and unavailable is PaymentReason.NOT_CLICKABLE:
            message = selected.get("error") or selected.get("btn_text")
            if type(message) is str and message:
                return decision(unavailable, message)
        return decision(unavailable, _UNAVAILABLE)
    return decision(PaymentReason.ELIGIBLE, "")
