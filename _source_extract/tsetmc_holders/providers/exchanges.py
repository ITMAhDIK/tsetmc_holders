"""HTTP transport for the public IME and Iran Energy Exchange APIs."""
from __future__ import annotations

import email.utils
import json
import random
import time
from datetime import datetime, timezone
from typing import Any

import httpx


IME_BASE = "https://www.ime.co.ir/SubSystems/IME/Services/Home/imedata.asmx"
ENERGY_BASE = "https://webapi.iee.ir/api"


class ExchangeHTTPError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.url = url


class ExchangePayloadError(ExchangeHTTPError):
    pass


class ExchangeHTTPClient:
    """Small retrying transport with injectable httpx transport for deterministic tests."""

    def __init__(self, *, transport=None, timeout: float = 45.0, max_retries: int = 3,
                 backoff_base: float = 0.5, sleep=time.sleep, random_fn=random.random,
                 user_agent: str = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36")):
        if timeout <= 0 or max_retries < 0 or backoff_base < 0:
            raise ValueError("invalid exchange HTTP client timeout/retry configuration")
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.sleep = sleep
        self.random_fn = random_fn
        self.client = httpx.Client(
            timeout=timeout, follow_redirects=True, transport=transport,
            headers={"User-Agent": user_agent, "Accept": "application/json, text/plain, */*"},
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _request(self, method: str, url: str, *, params=None, json_body=None, headers=None) -> Any:
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.client.request(method, url, params=params, json=json_body, headers=headers)
                if response.status_code in (429, 502, 503, 504):
                    retry_after = self._retry_after(response.headers.get("Retry-After"))
                    if attempt < self.max_retries:
                        delay = retry_after if retry_after is not None else (
                            self.backoff_base * (2 ** attempt) * (0.75 + 0.5 * self.random_fn()))
                        self.sleep(min(max(delay, 0.0), 60.0))
                        continue
                response.raise_for_status()
                try:
                    return response.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    raise ExchangePayloadError(
                        f"non-JSON response from exchange endpoint: {exc}",
                        status_code=response.status_code, url=str(response.url),
                    ) from exc
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                self.sleep(min(self.backoff_base * (2 ** attempt) * (0.75 + 0.5 * self.random_fn()), 60.0))
            except httpx.HTTPStatusError as exc:
                raise ExchangeHTTPError(
                    f"exchange HTTP {exc.response.status_code} for {exc.request.url}",
                    status_code=exc.response.status_code, url=str(exc.request.url),
                ) from exc
        raise ExchangeHTTPError(f"exchange request failed after retries: {last_error}", url=url) from last_error

    @staticmethod
    def _retry_after(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                target = email.utils.parsedate_to_datetime(value)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return None

    def post_ime(self, method: str, payload: dict) -> list[dict]:
        url = f"{IME_BASE}/{method}"
        result = self._request("POST", url, json_body=payload,
                               headers={"Content-Type": "application/json; charset=utf-8"})
        if not isinstance(result, dict) or "d" not in result:
            raise ExchangePayloadError("IME response is missing the expected 'd' wrapper", url=url)
        raw = result["d"]
        if isinstance(raw, str):
            try:
                rows = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ExchangePayloadError(f"IME 'd' field is not valid JSON: {exc}", url=url) from exc
        else:
            rows = raw
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ExchangePayloadError("IME 'd' wrapper must contain a JSON array of objects", url=url)
        return rows

    def get_energy_page(self, endpoint: str, *, page_number: int, page_size: int,
                        from_date: str | None = None, to_date: str | None = None) -> dict:
        if not endpoint or endpoint.startswith("/") or ".." in endpoint.split("/"):
            raise ValueError("invalid Energy Exchange endpoint")
        params = {"Lang": "fa", "PageNumber": page_number, "PageSize": page_size}
        if from_date is not None:
            params["FromDate"] = from_date
        if to_date is not None:
            params["ToDate"] = to_date
        url = f"{ENERGY_BASE}/{endpoint}"
        result = self._request("GET", url, params=params)
        if not isinstance(result, dict):
            raise ExchangePayloadError("Energy Exchange response must be a JSON object", url=url)
        if result.get("isFailed") is True or result.get("isSuccess") is False:
            errors = result.get("errors") or result.get("message") or "provider reported failure"
            raise ExchangePayloadError(f"Energy Exchange API failed: {errors}", url=url)
        rows = result.get("results")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ExchangePayloadError("Energy Exchange response has no valid results array", url=url)
        return result
