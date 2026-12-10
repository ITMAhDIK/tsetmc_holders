"""BrsApi.ir HTTP client; API keys are never persisted in URLs or cache keys."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlencode

import httpx

from database.repository import Repository

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class BrsApiError(Exception):
    """Request error that deliberately excludes the API key."""


class BrsApiQuotaExceeded(BrsApiError):
    """The configured daily request budget has been reached."""


@dataclass(frozen=True)
class BrsApiResult:
    data: object | None
    safe_url: str
    status: int
    from_cache: bool = False
    retries: int = 0

    @property
    def found(self) -> bool:
        return self.data is not None


class BrsApiClient:
    def __init__(
        self,
        cfg,
        repo: Repository,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
    ):
        api_key = getattr(cfg, "brsapi_api_key", None)
        if not api_key or not str(api_key).strip():
            raise ValueError("BRSAPI_API_KEY is required")
        self.cfg, self.repo = cfg, repo
        self._api_key = str(api_key).strip()
        self._key_fingerprint = hashlib.sha256(self._api_key.encode("utf-8")).hexdigest()[:12]
        self._sleep, self._mono, self._rng = sleep, monotonic, rng
        self._next_ok = 0.0
        kwargs = {
            "headers": {
                "User-Agent": BROWSER_UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
            },
            "timeout": cfg.timeout_s,
            "follow_redirects": True,
        }
        if transport is not None:
            kwargs["transport"] = transport
        elif cfg.proxy:
            kwargs["proxy"] = cfg.proxy
        self._http = httpx.Client(**kwargs)
        self.network_requests = 0

    def close(self) -> None:
        self._http.close()

    @staticmethod
    def _safe_url(path: str, params: dict) -> str:
        from providers.brsapi.endpoints import BASE_URL
        visible = dict(params)
        visible["key"] = "[REDACTED]"
        return BASE_URL + path + "?" + urlencode(visible, doseq=True)

    def _cache_key(self, path: str, params: dict) -> str:
        payload = json.dumps(
            {"path": path, "params": params, "key_fingerprint": self._key_fingerprint},
            ensure_ascii=False, sort_keys=True, default=str,
        )
        return "brsapi:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _throttle(self) -> None:
        wait = self._next_ok - self._mono()
        if wait > 0:
            self._sleep(wait)
        self._next_ok = self._mono() + self.cfg.min_interval_s * (0.8 + 0.4 * self._rng())

    def _cache_fresh(self, fetched_at: str) -> bool:
        age = (
            dt.datetime.now(dt.timezone.utc)
            - dt.datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        ).total_seconds()
        return age <= self.cfg.cache_ttl_s

    def get_json(
        self,
        path: str,
        params: dict,
        *,
        endpoint: str,
        symbol: str | None = None,
        ins_code: str | None = None,
        cache: str = "ttl",
    ) -> BrsApiResult:
        from providers.brsapi.endpoints import BASE_URL
        if cache not in ("ttl", "none"):
            raise ValueError("BrsApi cache policy must be ttl or none")
        safe_url = self._safe_url(path, params)
        cache_key = self._cache_key(path, params)
        if cache != "none" and not self.cfg.force_refresh:
            hit = self.repo.cache_get(cache_key)
            if hit and self._cache_fresh(hit[2]):
                try:
                    data = json.loads(hit[1])
                except ValueError:
                    self.repo.cache_delete(cache_key)
                else:
                    self.repo.log_fetch(
                        symbol=symbol, ins_code=ins_code, endpoint=endpoint, url=safe_url,
                        outcome="cache", http_status=hit[0], nbytes=len(hit[1]), from_cache=True,
                    )
                    return BrsApiResult(data, safe_url, hit[0], True)

        actual_params = dict(params)
        actual_params["key"] = self._api_key
        actual_url = BASE_URL + path + "?" + urlencode(actual_params, doseq=True)
        last_error, last_status = "unknown error", None
        for attempt in range(self.cfg.max_retries + 1):
            if not self.repo.reserve_brsapi_request(self.cfg.brsapi_daily_request_limit):
                raise BrsApiQuotaExceeded(
                    f"daily request budget exhausted ({self.cfg.brsapi_daily_request_limit}); "
                    f"endpoint={endpoint}; url={safe_url}"
                )
            self._throttle()
            self.network_requests += 1
            try:
                response = self._http.get(actual_url)
            except httpx.HTTPError as exc:
                last_error, last_status = type(exc).__name__, None
            else:
                last_status = response.status_code
                if response.status_code == 404:
                    self.repo.log_fetch(
                        symbol=symbol, ins_code=ins_code, endpoint=endpoint, url=safe_url,
                        outcome="not_found", http_status=404, retry_count=attempt,
                    )
                    return BrsApiResult(None, safe_url, 404, False, attempt)
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError:
                        last_error = "HTTP 200 response was not valid JSON"
                    else:
                        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                        if cache != "none":
                            self.repo.cache_put(cache_key, 200, raw)
                        self.repo.log_fetch(
                            symbol=symbol, ins_code=ins_code, endpoint=endpoint, url=safe_url,
                            outcome="ok", http_status=200, nbytes=len(raw.encode("utf-8")),
                            retry_count=attempt,
                        )
                        return BrsApiResult(data, safe_url, 200, False, attempt)
                elif response.status_code in RETRY_STATUS:
                    last_error = f"HTTP {response.status_code}"
                    retry_after = response.headers.get("Retry-After")
                    try:
                        retry_seconds = float(retry_after) if retry_after else 0.0
                    except ValueError:
                        retry_seconds = 0.0
                else:
                    last_error = f"HTTP {response.status_code} (not retryable)"
                    self.repo.log_fetch(
                        symbol=symbol, ins_code=ins_code, endpoint=endpoint, url=safe_url,
                        outcome="error", http_status=response.status_code,
                        retry_count=attempt, error=last_error,
                    )
                    raise BrsApiError(f"{endpoint}: {last_error}; url={safe_url}")
            if attempt < self.cfg.max_retries:
                delay = min(self.cfg.backoff_max_s, self.cfg.backoff_base_s * (2 ** attempt))
                delay = max(delay, locals().get("retry_seconds", 0.0))
                self._sleep(delay * (0.5 + 0.5 * self._rng()))

        self.repo.log_fetch(
            symbol=symbol, ins_code=ins_code, endpoint=endpoint, url=safe_url,
            outcome="error", http_status=last_status,
            retry_count=self.cfg.max_retries, error=last_error,
        )
        raise BrsApiError(f"{endpoint}: giving up ({last_error}); url={safe_url}")
