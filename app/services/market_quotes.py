"""Optional CS2 price lookups. No user-supplied URLs or checkout operations."""
import base64
import json
import logging
import os
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from utils import http_client as http


@dataclass(frozen=True)
class Quote:
    price: int  # CNY fen
    count: int
    source: str


def fen(value):
    try:
        price = Decimal(str(value))
        if not price.is_finite() or not 0 < price <= 100_000_000:
            return None
        cents = price * 100
        return int(cents) if cents == int(cents) else None
    except (InvalidOperation, ValueError):
        return None


def quote(price, count, source):
    cents = fen(price)
    units = str(count)
    if cents and units.isascii() and units.isdigit() and len(units) <= 10 and int(units):
        return Quote(cents, int(count), source)
    return None


def _post(url, body, **kwargs):
    with http.Client(trust_env=False, follow_redirects=False, timeout=6) as client:
        response = client.post(url, json=body, **kwargs)
        response.raise_for_status()
        result = response.json()
    if not isinstance(result, dict):
        raise ValueError
    return result


_C5_URL = "https://openapi.c5game.com/merchant/product/price/batch"


def _hide_c5_key(record):
    # HTTPX includes the full URL in INFO logs. C5 requires the key in the query.
    return _C5_URL not in record.getMessage()


logging.getLogger("httpx").addFilter(_hide_c5_key)


def _c5(names):
    result = _post(_C5_URL,
                   {"appId": "730", "marketHashNames": names},
                   params={"app-key": os.environ["C5_APP_KEY"]})
    data = result.get("data")
    if result.get("success") is not True or not isinstance(data, dict):
        raise ValueError
    return {name: quote(row.get("price"), row.get("count"), "C5")
            for name, row in data.items()
            if isinstance(row, dict) and row.get("marketHashName") == name}


def _eco(names):
    key = serialization.load_pem_private_key(Path(os.environ["ECO_PRIVATE_KEY_FILE"]).read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError
    body = {"GameID": "730", "HashName": names, "PartnerId": os.environ["ECO_PARTNER_ID"],
            "Timestamp": str(int(time.time()))}
    packed = json.dumps(names, ensure_ascii=False, separators=(",", ":"))
    message = f"GameID=730&HashName={packed}&PartnerId={body['PartnerId']}&Timestamp={body['Timestamp']}"
    signature = key.sign(message.encode(), padding.PKCS1v15(), hashes.SHA256())
    body["Sign"] = base64.b64encode(signature).decode()
    result = _post("https://openapi.ecosteam.cn/Api/Market/BatchSearchSellingPrice", body)
    data = result.get("ResultData")
    if str(result.get("ResultCode")) != "0" or not isinstance(data, list):
        raise ValueError
    return {row["HashName"]: quote(row.get("MinPrice"), row.get("SellCount"), "ECO")
            for row in data if isinstance(row, dict) and isinstance(row.get("HashName"), str)}


def official_quotes(names):
    """Only replace SteamDT quotes after a complete successful lookup."""
    result = {}
    states = {}
    for platform, lookup, keys in (
        ("C5", _c5, ("C5_APP_KEY",)),
        ("ECO", _eco, ("ECO_PARTNER_ID", "ECO_PRIVATE_KEY_FILE")),
    ):
        if not all(os.getenv(k) for k in keys):
            states[platform] = "unconfigured"
            continue
        prices = {}
        try:
            for start in range(0, len(names), 100):
                prices.update(lookup(names[start:start + 100]))
        except (httpx.HTTPError, ValueError, OSError, TypeError, UnsupportedAlgorithm):
            states[platform] = "failed"
            continue
        states[platform] = "official"
        result[platform] = prices
    return states, result
