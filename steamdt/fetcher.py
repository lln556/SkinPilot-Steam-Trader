import json
import random
import time
from typing import List, Optional
import httpx
from utils import http_client as http

from .models import SteamDTQueryParams, SteamDTRow
from .parser import parse_response

API_URL = "https://www.steamdt.com/api/user/ranking/v1/hanging-knife"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/116.0.5845.97 Safari/537.36"
)


class SteamDTFetchError(RuntimeError):
    """SteamDT did not provide a valid ranking."""


def _make_timestamp() -> str:
    raw = str(int(time.time() * 1000))
    truncated = raw[:12]
    digit_sum = sum(int(d) for d in truncated)
    check_digit = digit_sum % 10
    return truncated + str(check_digit)


def fetch_steamdt_data(
    params: Optional[SteamDTQueryParams] = None,
    *,
    timeout: float = 12,
    attempts: int = 3,
    retry_delay: float = 0.8,
    jitter: float = 0.4,
    target_platform: str = "BUFF",
    source_platforms: Optional[List[str]] = None,
    verbose: bool = False,
) -> List[SteamDTRow]:
    p = params or SteamDTQueryParams()
    result = fetch_ranking(p, timeout=timeout, attempts=attempts, retry_delay=retry_delay,
                           jitter=jitter, verbose=verbose)
    sources = list(source_platforms) if source_platforms is not None else list(p.platform_list)
    return parse_response(result, target_platform=target_platform, source_platforms=sources)


def fetch_ranking(
    params: Optional[SteamDTQueryParams] = None,
    *,
    timeout: float = 12,
    attempts: int = 3,
    retry_delay: float = 0.8,
    jitter: float = 0.4,
    verbose: bool = False,
) -> dict:
    """Return a validated ranking before projecting it onto a single buyer."""
    p = params or SteamDTQueryParams()
    failure = "未执行请求"
    for attempt in range(1, attempts + 1):
        timestamp = _make_timestamp()
        payload = {**p.to_payload(), "timestamp": timestamp}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Language": p.language,
            "X-App-Version": "1.0.0",
            "X-Currency": p.currency,
            "X-Device": "1",
            "Origin": "https://www.steamdt.com",
            "Referer": "https://www.steamdt.com/hanging",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": DEFAULT_USER_AGENT,
            "Access-Token": "undefined",
        }
        error_code = None
        try:
            resp = http.post(f"{API_URL}?timestamp={timestamp}", content=body,
                             headers=headers, timeout=timeout)
            resp.raise_for_status()
            result = resp.json()
        except httpx.HTTPStatusError as e:
            failure = f"HTTP {e.response.status_code}"
        except (httpx.HTTPError, TimeoutError, OSError) as e:
            failure = f"网络请求失败 ({type(e).__name__})"
        except ValueError:
            failure = "响应不是有效 JSON"
        else:
            if not isinstance(result, dict):
                failure = "响应格式异常"
            elif result.get("success") in (True, 1):
                if isinstance(result.get("data"), list):
                    return result
                failure = "响应缺少行情列表"
            else:
                code = result.get("errorCode")
                error_code = code if isinstance(code, int) else None
                failure = f"接口错误 (errorCode={error_code})"

        if attempt == attempts or error_code not in {None, 100, 108}:
            break

        sleep_sec = (retry_delay * attempt) + random.uniform(0, jitter)
        if verbose:
            print(f"  attempt {attempt} errorCode={error_code}, retrying in {sleep_sec:.1f}s...")
        time.sleep(sleep_sec)

    raise SteamDTFetchError(failure)
