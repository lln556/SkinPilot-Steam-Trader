import base64
import html
import json
import re
import time
from typing import Optional
from app.operation_mode import require_business
from utils import http_client as http
from bs4 import BeautifulSoup
from steam.session import parse_cookies
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
def _build_cookies(cookies_raw: str) -> dict:
    """从完整 cookie 字符串构建 cookies dict，并确保必要字段存在。"""
    cookies = parse_cookies(cookies_raw)
    cookies.setdefault("birthtime", "283993201")
    cookies.setdefault("wants_mature_content", "1")
    return cookies
def get_friend_list(cookies_raw: str, my_steamid: str) -> list:
    url = f"https://steamcommunity.com/profiles/{my_steamid}/friends/"
    cookies = _build_cookies(cookies_raw)
    from utils.proxy_manager import get_proxy_manager, mask_proxy_url
    from app.state import log as _log
    pm = get_proxy_manager()
    last_exc = None
    resp = None
    for attempt in range(2):
        try:
            proxies = pm.get_proxies_for_request(failed=(attempt > 0))
            _log(
                f"[gift_engine] get_friend_list attempt={attempt} proxy={'使用: ' + mask_proxy_url(proxies.get('http')) if proxies else '本机'}",
                "debug", category="proxy"
            )
            resp = http.get(
                url, params={"ajax": "1"}, cookies=cookies,
                headers=_HEADERS, proxies=proxies, timeout=15
            )
            resp.raise_for_status()
            break
        except Exception as e:
            last_exc = e
            _log(
                f"[gift_engine] get_friend_list attempt={attempt} "
                f"异常类型={type(e).__name__} 详情={e}",
                "debug", category="proxy"
            )
            if attempt == 0:
                continue
            raise RuntimeError(f"拉取好友列表失败: {last_exc}") from last_exc
    if resp is None:
        raise RuntimeError(f"拉取好友列表失败: {last_exc}")
    soup = BeautifulSoup(resp.text, "html.parser")
    friends = []
    seen = set()
    for block in soup.find_all(attrs={"data-steamid": True}):
        fid = block.get("data-steamid")
        if not fid or fid == my_steamid or fid in seen:
            continue
        seen.add(fid)
        name_tag = block.find(class_="friend_block_content")
        name = " ".join(name_tag.get_text(strip=True).split()) if name_tag else fid
        avatar_tag = block.find("img")
        avatar = avatar_tag["src"] if avatar_tag else ""
        friends.append({"steamid": fid, "name": name, "avatar": avatar})
    return friends
_CURRENCY_MAP = {
    1:  ("USD", "$"),
    2:  ("GBP", "£"),
    3:  ("EUR", "€"),
    5:  ("RUB", "₽"),
    6:  ("PLN", "zł"),
    7:  ("BRL", "R$"),
    8:  ("JPY", "¥"),
    9:  ("NOK", "kr"),
    10: ("IDR", "Rp"),
    11: ("MYR", "RM"),
    12: ("PHP", "₱"),
    13: ("SGD", "S$"),
    14: ("THB", "฿"),
    15: ("VND", "₫"),
    16: ("KRW", "₩"),
    17: ("TRY", "₺"),
    18: ("UAH", "₴"),
    19: ("MXN", "Mex$"),
    20: ("CAD", "C$"),
    21: ("AUD", "A$"),
    22: ("NZD", "NZ$"),
    23: ("CNY", "¥"),    
    24: ("INR", "₹"),
    25: ("CLP", "CLP$"),
    26: ("PEN", "S/."),
    27: ("COP", "COL$"),
    28: ("ZAR", "R"),
    29: ("HKD", "HK$"),
    30: ("TWD", "NT$"),
    31: ("SAR", "SR"),
    32: ("AED", "AED"),
    34: ("ARS", "ARS$"),
    35: ("ILS", "₪"),
    37: ("KZT", "₸"),
    38: ("KWD", "KD"),
    39: ("QAR", "QR"),
}
_NO_DIVIDE_CURRENCIES = {8, 16, 15}

_COUNTRY_CODE_KEYS = (
    "country_code",
    "country",
    "store_country_code",
    "wallet_country",
    "user_country",
)


def _normalize_country_code(value) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip().upper()
    return value if re.fullmatch(r"[A-Z]{2}", value) else ""


def _find_country_code(value) -> str:
    if isinstance(value, dict):
        for key in _COUNTRY_CODE_KEYS:
            code = _normalize_country_code(value.get(key))
            if code:
                return code
        for item in value.values():
            code = _find_country_code(item)
            if code:
                return code
    elif isinstance(value, list):
        for item in value:
            code = _find_country_code(item)
            if code:
                return code
    return ""


def _extract_store_user_config(page_text: str) -> dict:
    for pattern in (
        r'data-store_user_config="([^"]+)"',
        r"data-store_user_config='([^']+)'",
    ):
        cfg = re.search(pattern, page_text or "")
        if not cfg:
            continue
        try:
            data = json.loads(html.unescape(cfg.group(1)))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _extract_country_code(page_text: str, config_data: dict = None) -> str:
    code = _find_country_code(config_data or {})
    if code:
        return code

    for source in (page_text or "", html.unescape(page_text or "")):
        for key in _COUNTRY_CODE_KEYS:
            match = re.search(rf'"{re.escape(key)}"\s*:\s*"([A-Za-z]{{2}})"', source)
            if match:
                code = _normalize_country_code(match.group(1))
                if code:
                    return code
    return ""


def get_base_auth_status(cookies_raw: str, *, require_country: bool = False):
    url = f"https://store.steampowered.com/cart/?_t={int(time.time() * 1000)}"
    cookies = _build_cookies(cookies_raw)
    from utils.proxy_manager import get_proxy_manager, mask_proxy_url
    pm = get_proxy_manager()
    try:
        proxies = pm.get_proxies_for_request()
        resp = http.get(url, cookies=cookies, headers=_HEADERS, proxies=proxies, timeout=15)
        page_text = resp.text or ""
        jwt_token = ""
        config_data = _extract_store_user_config(page_text)
        if config_data:
            jwt_token = config_data.get("webapi_token", "")
        country_code = _extract_country_code(page_text, config_data)
        if require_country and not country_code:
            raise RuntimeError("无法从 Steam 商店页面解析账号地区")
        if not country_code:
            country_code = "CN"
        return jwt_token, country_code, config_data
    except Exception as e:
        raise RuntimeError(f"获取底层鉴权失败: {e}") from e
_SSR_DATA_RE = re.compile(
    r'<script\b[^>]*\bid=["\']valve-ssr-data["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def _extract_market_ssr_wallet(page_text: str) -> Optional[dict]:
    match = _SSR_DATA_RE.search(page_text or "")
    if not match:
        return None
    try:
        ssr = json.loads(match.group(1))
    except Exception:
        return None
    if not isinstance(ssr, dict):
        return None
    user_cfg = ssr.get("UserConfig")
    if isinstance(user_cfg, dict) and user_cfg.get("logged_in") is False:
        return None
    render_ctx = ssr.get("renderContext")
    if not isinstance(render_ctx, dict):
        return None
    query_data_raw = render_ctx.get("queryData")
    if isinstance(query_data_raw, str):
        try:
            query_data = json.loads(query_data_raw)
        except Exception:
            return None
    elif isinstance(query_data_raw, dict):
        query_data = query_data_raw
    else:
        return None
    queries = query_data.get("queries")
    if not isinstance(queries, list):
        return None
    for entry in queries:
        if not isinstance(entry, dict):
            continue
        qkey = entry.get("queryKey")
        if not (isinstance(qkey, list) and qkey and qkey[0] == "CurrentUserWalletDetails"):
            continue
        state = entry.get("state")
        data = state.get("data") if isinstance(state, dict) else None
        if not isinstance(data, dict):
            continue
        if data.get("has_wallet") is False:
            return None
        if data.get("has_wallet") is True or ("currency_code" in data and "balance" in data):
            return {
                "wallet_balance": int(data.get("balance") or 0),
                "wallet_delayed_balance": int(data.get("delayed_balance") or 0),
                "wallet_currency": int(data.get("currency_code") or 0),
                "wallet_country": data.get("wallet_country_code") or data.get("user_country_code") or "",
            }
    return None


def _build_wallet_result(balance_raw: int, delayed_raw: int, currency_id: int, wallet_country: str) -> dict:
    currency_info = _CURRENCY_MAP.get(currency_id)
    if not currency_info:
        raise RuntimeError(f"未知 Steam 钱包币种 ID: {currency_id}")
    total_raw = balance_raw + delayed_raw
    code, symbol = currency_info
    display = (
        f"{symbol}{total_raw:,}"
        if currency_id in _NO_DIVIDE_CURRENCIES
        else f"{symbol}{total_raw / 100.0:.2f}"
    )
    normalized_country = _normalize_country_code(wallet_country)
    return {
        "balance_raw": total_raw,
        "balance_display": display,
        "currency_code": code,
        "currency_symbol": symbol,
        "currency_id": currency_id,
        "wallet_country": normalized_country,
        "country_code": normalized_country,
    }


def get_wallet_balance(cookies_raw: str) -> dict:
    cookies = _build_cookies(cookies_raw)
    from utils.proxy_manager import get_proxy_manager, mask_proxy_url
    pm = get_proxy_manager()
    proxies = pm.get_proxies_for_request()
    unknown_currency_id = None
    failures = []
    try:
        resp = http.get(
            "https://steamcommunity.com/market/",
            cookies=cookies,
            headers={**_HEADERS, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            proxies=proxies,
            timeout=15,
        )
        if resp.status_code != 200:
            failures.append(f"市场页 HTTP {resp.status_code}")
        wallet = None
        if resp.status_code == 200:
            m = re.search(r'g_rgWalletInfo\s*=\s*(\{[^;]+\})', resp.text)
            if m:
                parsed = json.loads(m.group(1))
                if parsed.get("success") == 1 or "wallet_balance" in parsed:
                    wallet = parsed
            if wallet is None:
                wallet = _extract_market_ssr_wallet(resp.text)
        if wallet is not None:
            currency_id = int(wallet.get("wallet_currency", 0))
            if currency_id > 0 and currency_id not in _CURRENCY_MAP:
                unknown_currency_id = currency_id
            return _build_wallet_result(
                int(wallet.get("wallet_balance", 0)),
                int(wallet.get("wallet_delayed_balance", 0)),
                currency_id,
                wallet.get("wallet_country") or "",
            )
        if resp.status_code == 200:
            failures.append("市场页未返回有效的钱包数据")
    except Exception as exc:
        failures.append(f"市场页读取失败（{type(exc).__name__}）")
    try:
        jwt_token, _, _ = get_base_auth_status(cookies_raw)
        if jwt_token:
            api_url = (
                "https://api.steampowered.com/IWalletService/GetWalletDetails/v1"
                f"?access_token={jwt_token}"
            )
            resp = http.get(api_url, headers=_HEADERS, proxies=proxies, timeout=15)
            if resp.status_code == 200:
                data = resp.json().get("response", {})
                currency_id = int(data.get("currency", 0))
                if currency_id > 0:
                    if currency_id not in _CURRENCY_MAP:
                        unknown_currency_id = currency_id
                    return _build_wallet_result(
                        int(data.get("balance", 0)),
                        int(data.get("delayed_balance", 0)),
                        currency_id,
                        data.get("country")
                        or data.get("wallet_country")
                        or data.get("country_code")
                        or "",
                    )
                failures.append("备用钱包接口未返回有效币种")
            else:
                failures.append(f"备用钱包接口 HTTP {resp.status_code}")
        else:
            failures.append("商店页未返回钱包鉴权令牌")
    except Exception as exc:
        failures.append(f"备用钱包查询失败（{type(exc).__name__}）")
    if unknown_currency_id is not None:
        raise RuntimeError(f"未知 Steam 钱包币种 ID: {unknown_currency_id}")
    raise RuntimeError("无法实时确认 Steam 钱包结算币种：" + "；".join(failures))
def extract_appid_from_url(url: str) -> str:
    m = re.search(r'/app/(\d+)', url)
    return m.group(1) if m else ""
def get_all_available_editions(app_id: str, cookies_raw: str) -> list:
    url = f"https://store.steampowered.com/app/{app_id}/"
    headers = {**_HEADERS, "Accept-Language": "en-US,en;q=0.9"}
    cookies = _build_cookies(cookies_raw)
    cookies["Steam_Language"] = "english"
    from utils.proxy_manager import get_proxy_manager, mask_proxy_url
    pm = get_proxy_manager()
    try:
        proxies = pm.get_proxies_for_request()
        resp = http.get(url, headers=headers, cookies=cookies, proxies=proxies, timeout=15)
        soup = BeautifulSoup(resp.text, "html.parser")
        editions = []
        seen_ids = set()
        for block in soup.find_all("div", class_=re.compile(r"game_area_purchase_(game|bundle)")):
            item_id = block.find("input", {"name": "subid"})
            item_type = "subid"
            if not item_id:
                item_id = block.find("input", {"name": "bundleid"})
                item_type = "bundleid"
            if not item_id:
                continue
            item_id = item_id.get("value")
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            name = f"Unknown ({item_type}: {item_id})"
            heading = block.find(["h1", "h2"])
            if heading:
                name = heading.get_text(separator=" ", strip=True)
            else:
                nd = block.find("div", class_=re.compile(r"game_area_purchase_name"))
                if nd:
                    name = nd.get_text(separator=" ", strip=True)
            name = re.sub(r'(?i)BUNDLE\s*\(\?\)', '', name).strip()
            if name.lower().startswith("buy "):
                name = name[4:].strip()
            price = ""
            original_price = ""
            discount_pct = ""
            final_tag = block.find(class_=re.compile(r"discount_final_price"))
            if final_tag:
                price = final_tag.get_text(strip=True)
            orig_tag = block.find(class_=re.compile(r"discount_original_price"))
            if orig_tag:
                original_price = orig_tag.get_text(strip=True)
            pct_tag = block.find(class_=re.compile(r"discount_pct"))
            if pct_tag:
                discount_pct = pct_tag.get_text(strip=True)
            if not price:
                normal_tag = block.find(class_=re.compile(r"game_purchase_price"))
                if normal_tag:
                    price = normal_tag.get_text(strip=True)
            if not price:
                free_tag = block.find(string=re.compile(r'(?i)(free|免费|Play for Free)'))
                if free_tag:
                    price = "免费"
            editions.append({
                "name": name,
                "id": item_id,
                "type": item_type,
                "price": price,
                "original_price": original_price,
                "discount_pct": discount_pct,
            })
        title_tag = soup.find("div", class_="apphub_AppName") or soup.find("span", itemprop="name")
        game_title = title_tag.get_text(strip=True) if title_tag else f"AppID {app_id}"
        og_image = ""
        og = soup.find("meta", property="og:image")
        if og:
            og_image = og.get("content", "")
        return editions, game_title, og_image
    except Exception as e:
        raise RuntimeError(f"获取商品版本失败: {e}") from e
def _encode_varint(n):
    res = bytearray()
    while n > 127:
        res.append((n & 127) | 128)
        n >>= 7
    res.append(n)
    return res
def _build_addcart_payload(item_id: int, item_type: str) -> str:
    if item_type == "subid":
        item_msg = bytearray([0x08]) + _encode_varint(item_id)
        tail_b64 = "GlIKFnN0b3JlLnN0ZWFtcG93ZXJlZC5jb20SB2RlZmF1bHQaB2RlZmF1bHQiACoWbWFpbi1jbHVzdGVyLXRvcHNlbGxlcjABOgJJTkgAUgBYAWAA"
    else:
        item_msg = bytearray([0x10]) + _encode_varint(item_id) + bytearray([0x5A, 0x02, 0x08, 0x01])
        tail_b64 = "GjoKFnN0b3JlLnN0ZWFtcG93ZXJlZC5jb20SC2FwcGxpY2F0aW9uGgNhcHAiACoAMAA6AklOSABSAFgB"
    payload = bytearray([0x0A, 0x02, 0x49, 0x4E]) + bytearray([0x12]) + _encode_varint(len(item_msg)) + item_msg + base64.b64decode(tail_b64)
    return base64.b64encode(payload).decode('utf-8')
def _build_modify_payload(line_item_id: int, friend_steamid64: str, country_code: str) -> str:
    account_id = int(friend_steamid64) - 76561197960265728
    payload = bytearray([0x08]) + _encode_varint(line_item_id)
    cc_bytes = country_code.encode('utf-8')
    payload += bytearray([0x12]) + _encode_varint(len(cc_bytes)) + cc_bytes
    friend_msg = bytearray([0x08]) + _encode_varint(account_id)
    payload += bytearray([0x52]) + _encode_varint(len(friend_msg)) + friend_msg
    payload += bytearray([0x5A, 0x04, 0x08, 0x01, 0x10, 0x00])
    return base64.b64encode(payload).decode('utf-8')


def _grpc_request(jwt_token: str, endpoint: str, payload_b64: str) -> bool:
    require_business()
    url = f"https://api.steampowered.com/IAccountCartService/{endpoint}?access_token={jwt_token}"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Origin": "https://store.steampowered.com",
        "Referer": "https://store.steampowered.com/",
    }
    from utils.proxy_manager import get_proxy_manager
    resp = http.post(url, headers=headers, proxies=get_proxy_manager().get_proxies_for_request(),
                     files={"input_protobuf_encoded": (None, payload_b64)}, timeout=15, follow_redirects=False)
    if resp.status_code != 200 or not resp.headers.get("X-Eresult"):
        raise RuntimeError("购物车写入结果待核")
    return resp.headers["X-Eresult"] == "1"


def _get_cart_items(jwt_token: str) -> list:
    from utils.proxy_manager import get_proxy_manager
    url = f"https://api.steampowered.com/IAccountCartService/GetCart/v1?access_token={jwt_token}"
    resp = http.get(url, headers={"User-Agent": "Mozilla/5.0", "Origin": "https://store.steampowered.com"},
                    proxies=get_proxy_manager().get_proxies_for_request(), timeout=15, follow_redirects=False)
    if resp.status_code != 200:
        raise RuntimeError("无法读取购物车")
    data = resp.json()
    cart = data.get("response", data).get("cart")
    if not isinstance(cart, dict) or not isinstance(cart.get("line_items", []), list):
        raise RuntimeError("无法核实购物车内容")
    return cart.get("line_items", [])


def _steamid64_to_accountid(steamid64: str) -> int:
    """将 SteamID64 转换为 AccountID（用于结账礼物参数）。"""
    try:
        return int(steamid64) - 76561197960265728
    except (ValueError, TypeError):
        return 0
def run_gift_flow(cookies_raw: str, friend_steamid: str, item_id: str, item_type: str, *, on_initialized=None):
    require_business()

    def step(n, msg, *, done=False, ok=True):
        return {"step": n, "total": 5, "msg": msg, "ok": ok, "done": done}

    yield step(0, "核实 Steam 登录和商店地区")
    try:
        token, country, _ = get_base_auth_status(cookies_raw, require_country=True)
        recipient = _steamid64_to_accountid(friend_steamid)
        if not token or not country or not 0 < recipient <= 0xffffffff:
            raise ValueError
        yield step(1, "检查购物车")
        existing = _get_cart_items(token)
    except Exception:
        yield step(1, "无法核实账号、地区或购物车，未提交赠礼", done=True, ok=False)
        return
    if existing:
        yield step(1, "购物车已有商品，请先自行处理。未清空购物车或扣款", done=True, ok=False)
        return
    product_key = {"subid": "packageid", "bundleid": "bundleid"}[item_type]

    def read_item():
        items = _get_cart_items(token)
        if len(items) != 1 or str(items[0].get(product_key)) != item_id:
            return None
        return items[0]

    yield step(2, "添加所选版本")
    if not _grpc_request(token, "AddItemsToCart/v1", _build_addcart_payload(int(item_id), item_type)):
        yield step(2, "Steam 拒绝了加购请求，未结账", done=True, ok=False)
        return
    yield step(3, "核实购物车商品")
    added = read_item()
    if not added or not str(added.get("line_item_id", "")).isdigit():
        yield step(3, "购物车商品与选择不一致，未结账", done=True, ok=False)
        return
    line_id = int(added["line_item_id"])
    yield step(4, "核实受赠人")
    if not _grpc_request(token, "ModifyLineItem/v1", _build_modify_payload(line_id, friend_steamid, country)):
        yield step(4, "Steam 拒绝了赠礼设置，未结账", done=True, ok=False)
        return
    item = read_item()
    if (not item or str(item.get("line_item_id")) != str(line_id)
            or str((item.get("gift_info") or {}).get("accountid_giftee")) != str(recipient)):
        yield step(4, "购物车商品或受赠人不匹配，未结账", done=True, ok=False)
        return
    yield step(5, "正在提交钱包交易，请勿重复操作")
    _do_checkout(cookies_raw, country, giftee_account_id=recipient, on_initialized=on_initialized)
    yield step(5, "Steam 已确认赠礼交易", done=True)


def _do_checkout(cookies_raw: str, country_code: str, giftee_account_id: int, *, on_initialized=None) -> bool:
    require_business()
    cookies = _build_cookies(cookies_raw)
    session_id = cookies.get("sessionid", "")
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Origin": "https://checkout.steampowered.com",
        "Referer": "https://checkout.steampowered.com/checkout/?accountcart=1",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }
    is_gift = giftee_account_id != 0
    init_payload = {
        "gidShoppingCart": "-1", "gidReplayOfTransID": "-1", "bUseAccountCart": "1",
        "PaymentMethod": "steamaccount", "abortPendingTransactions": "0", "bHasCardInfo": "0",
        "Country": country_code,
        "bIsGift": "1" if is_gift else "0",
        "GifteeAccountID": str(giftee_account_id) if is_gift else "0",
        "bSaveBillingAddress": "1", "bUseRemainingSteamAccount": "1", "bPreAuthOnly": "0",
        "sessionid": session_id,
    }
    from utils.proxy_manager import get_proxy_manager
    proxies = get_proxy_manager().get_proxies_for_request()

    def submit(action, data):
        try:
            response = http.post(f"https://checkout.steampowered.com/checkout/{action}/",
                                 data=data, headers=headers, cookies=cookies, proxies=proxies,
                                 timeout=20, follow_redirects=False)
            result = response.json()
            if response.status_code != 200 or type(result.get("success")) is not int or result["success"] != 1:
                raise ValueError
            return result
        except Exception as exc:
            raise RuntimeError("钱包交易结果待核，不会重试") from exc

    transaction = submit("inittransaction", init_payload).get("transid")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(transaction)):
        raise RuntimeError("Steam 未返回有效交易号，原交易待核")
    if on_initialized:
        on_initialized(str(transaction))
    submit("finalizetransaction", {
        "transid": transaction, "CardCVV2": "",
        "browserInfo": '{"language":"zh-CN","javaEnabled":"false","colorDepth":24,"screenHeight":1440,"screenWidth":2560}',
    })
    return True
