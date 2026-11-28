"""HTTP client: session reuse, throttling, retry + exponential backoff, caching, fetch log."""
from __future__ import annotations

import datetime as dt
import json
import random
import time
import threading
from dataclasses import dataclass
from typing import Callable

import httpx

from config import Config
from database.repository import Repository
from providers.tsetmc.models import HttpError
from utils.logging_setup import get_logger

RETRY_STATUS = {403, 408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


@dataclass
class FetchResult:
    url: str
    status: int
    body: str | None       # None => HTTP 404 (resource does not exist)
    from_cache: bool
    retries: int = 0

    @property
    def found(self) -> bool:
        return self.body is not None


class TsetmcClient:
    """Cache policies: 'forever' (immutable history), 'ttl' (volatile), 'none'."""

    def __init__(self, cfg: Config, repo: Repository, *, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 rng: Callable[[], float] = random.random):
        self.cfg, self.repo = cfg, repo
        self._sleep, self._mono, self._rng = sleep, monotonic, rng
        self._next_ok = 0.0
        self._throttle_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self.log = get_logger()
        kwargs: dict = dict(
            headers={"User-Agent": cfg.user_agent, "Accept": "application/json, text/plain, */*",
                     "Accept-Language": "fa,en;q=0.8"},
            timeout=cfg.timeout_s, follow_redirects=True)
        if transport is not None:
            kwargs["transport"] = transport
        elif cfg.proxy:
            kwargs["proxy"] = cfg.proxy
        self._http = httpx.Client(**kwargs)   # one pooled session for the whole run
        self.network_requests = 0
        self._thread_requests = threading.local()

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ helpers
    def _throttle(self) -> None:
        # Reserve request slots atomically across the bounded symbol workers.
        with self._throttle_lock:
            wait = self._next_ok - self._mono()
            if wait > 0:
                self._sleep(wait)
            gap = self.cfg.min_interval_s * (0.8 + 0.4 * self._rng())
            self._next_ok = self._mono() + gap

    def _backoff(self, attempt: int, retry_after: float | None) -> None:
        delay = min(self.cfg.backoff_max_s, self.cfg.backoff_base_s * (2 ** attempt))
        delay *= 0.5 + 0.5 * self._rng()
        if retry_after is not None:
            delay = max(delay, min(retry_after, self.cfg.backoff_max_s))
        self._sleep(delay)

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        v = resp.headers.get("Retry-After")
        try:
            return float(v) if v is not None else None
        except ValueError:
            return None

    def _cache_fresh(self, fetched_at: str, policy: str) -> bool:
        if policy == "forever":
            return True
        age = (dt.datetime.now(dt.timezone.utc) -
               dt.datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)).total_seconds()
        return age <= self.cfg.cache_ttl_s

    def thread_network_requests(self) -> int:
        """Network request count for the calling worker thread only."""
        return getattr(self._thread_requests, "count", 0)

    # --------------------------------------------------------------------- main
    def get(self, url: str, *, endpoint: str, expect: str = "json", cache: str = "ttl",
            symbol: str | None = None, ins_code: str | None = None,
            shareholder_ref: str | None = None, request_date: str | None = None,
            max_500_retries: int | None = None) -> FetchResult:
        ctx = dict(symbol=symbol, ins_code=ins_code, shareholder_ref=shareholder_ref,
                   endpoint=endpoint, url=url, request_date=request_date)

        if cache != "none" and not self.cfg.force_refresh:
            hit = self.repo.cache_get(url)
            if hit and self._cache_fresh(hit[2], cache):
                self.repo.log_fetch(**ctx, outcome="cache", http_status=hit[0], nbytes=len(hit[1]), from_cache=True)
                return FetchResult(url, hit[0], hit[1], True)

        last_error = "unknown error"
        last_status: int | None = None
        for attempt in range(self.cfg.max_retries + 1):
            self._throttle()
            with self._counter_lock:
                self.network_requests += 1
            self._thread_requests.count = getattr(self._thread_requests, "count", 0) + 1
            retry_after = None
            effective_max = self.cfg.max_retries
            try:
                resp = self._http.get(url)
            except httpx.HTTPError as e:
                last_error, last_status = f"{type(e).__name__}: {e}", None
            else:
                last_status = resp.status_code
                if resp.status_code == 200:
                    text = resp.text
                    if expect == "json":
                        try:
                            json.loads(text)
                        except ValueError:
                            last_error = "HTTP 200 but body is not JSON (blocked page?)"
                        else:
                            return self._ok(ctx, url, resp.status_code, text, cache, attempt)
                    else:
                        if text.strip():
                            return self._ok(ctx, url, resp.status_code, text, cache, attempt)
                        last_error = "HTTP 200 but empty body"
                elif resp.status_code == 404:
                    self.repo.log_fetch(**ctx, outcome="not_found", http_status=404, retry_count=attempt)
                    self.log.warning("404 %s", url)
                    return FetchResult(url, 404, None, False, attempt)
                elif resp.status_code in RETRY_STATUS:
                    last_error = f"HTTP {resp.status_code}"
                    retry_after = self._retry_after(resp)
                    if resp.status_code == 500 and max_500_retries is not None:
                        effective_max = max_500_retries
                else:
                    msg = f"HTTP {resp.status_code} (not retryable)"
                    self.repo.log_fetch(**ctx, outcome="error", http_status=resp.status_code,
                                        retry_count=attempt, error=msg)
                    raise HttpError(url, resp.status_code, msg, attempt)
            if attempt < effective_max:
                self.log.warning("retry %d/%d for %s: %s", attempt + 1, effective_max, url, last_error)
                self._backoff(attempt, retry_after)
            else:
                # Stage 41: without this break, the loop ran to
                # max_retries even when effective_max was smaller.
                # That silently defeated the bounded History-500 retry
                # (max_500_retries=1): with the production defaults
                # (max_retries=5) a 500 date cost 6 requests, not 2,
                # and the existing tests never caught it because they
                # all set max_retries == max_500_retries == 1.  For
                # every other status effective_max == max_retries, so
                # this break fires exactly where the loop would have
                # ended anyway and changes nothing for those paths.
                break

        # `attempt` is the number of retries actually performed (the
        # final attempt index), not cfg.max_retries: for a bounded
        # 500 path the two differ, and reporting cfg.max_retries here
        # used to overstate the retries in fetch_log and HttpError.
        self.repo.log_fetch(**ctx, outcome="error", http_status=last_status,
                            retry_count=attempt, error=last_error)
        raise HttpError(url, last_status, f"giving up: {last_error}", attempt)

    def _ok(self, ctx: dict, url: str, status: int, text: str, cache: str, attempt: int) -> FetchResult:
        if cache != "none":
            self.repo.cache_put(url, status, text)
        self.repo.log_fetch(**ctx, outcome="ok", http_status=status, nbytes=len(text.encode()), retry_count=attempt)
        return FetchResult(url, status, text, False, attempt)
