"""BrsApi.ir instrument datasets: membership snapshots, adjusted candles and daily investor flows."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

from database.repository import Repository
from providers.brsapi import endpoints as ep
from providers.brsapi.client import BrsApiClient, BrsApiError, BrsApiQuotaExceeded
from providers.brsapi import parser


def _coverage_is_fresh(repo: Repository, ins: str, endpoint: str, refresh_days: int) -> bool:
    coverage = repo.get_coverage(ins, endpoint).get((endpoint, "all"))
    if not coverage or coverage.get("status") not in ("ok", "empty"):
        return False
    try:
        updated = datetime.strptime(coverage["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - updated < timedelta(days=refresh_days)


def _save_failure(repo: Repository, ins: str, endpoint: str, exc: Exception) -> None:
    status = "quota_exhausted" if isinstance(exc, BrsApiQuotaExceeded) else "failed"
    repo.set_coverage(ins, endpoint, "all", status, 0, str(exc)[:300])


def collect_brsapi_instrument(client: BrsApiClient | None, repo: Repository, company: dict, issue) -> dict:
    """Collect all optional BRSAPI observations for one instrument without blocking TSETMC."""
    ins, symbol = company["ins_code"], company["symbol"]
    if client is None:
        return {"status": "disabled", "symbol": 0, "adjusted_prices": 0, "investor_flows": 0}

    summary = {"status": "partial", "symbol": 0, "adjusted_prices": 0, "investor_flows": 0}
    requests = (
        ("symbol", *ep.symbol(symbol), client.cfg.brsapi_symbol_refresh_days),
        ("adjusted_prices", *ep.candlestick(symbol, 3), client.cfg.brsapi_series_refresh_days),
        ("investor_flows", *ep.history(symbol, 1), client.cfg.brsapi_series_refresh_days),
    )
    for key, path, params, refresh_days in requests:
        endpoint = "brsapi_" + key
        fresh = _coverage_is_fresh(repo, ins, endpoint, refresh_days)
        # Old schema-v5 rows may have been accumulated by row-wise upserts
        # without a download identity. Do not trust that mixed legacy series
        # as a complete snapshot: force one clean type-3 response after v6.
        if key == "adjusted_prices" and not repo.get_active_adjusted_price_batch(ins):
            fresh = False
        if fresh:
            if key == "symbol":
                summary["symbol"] = 1
            elif key == "adjusted_prices":
                summary["adjusted_prices"] = len(repo.get_adjusted_prices(ins))
            elif key == "investor_flows":
                summary["investor_flows"] = len(repo.get_investor_flows(ins))
            continue
        if repo.get_brsapi_request_usage() >= client.cfg.brsapi_daily_request_limit:
            summary["status"] = "quota_exhausted"
            summary["daily_requests_used"] = repo.get_brsapi_request_usage()
            break
        try:
            response = client.get_json(path, params, endpoint=endpoint, symbol=symbol, ins_code=ins)
            if not response.found:
                repo.set_coverage(ins, endpoint, "all", "not_found", 0, "HTTP 404")
                issue("warning", endpoint + "_not_found", "BRSAPI returned HTTP 404")
                continue

            if key == "symbol":
                row = parser.single_symbol(response.data)
                # The lookup is by the exact l18 symbol. Refuse a mismatched result.
                if row["symbol"] != symbol:
                    raise parser.BrsApiParseError(
                        f"Symbol.php returned {row['symbol']!r} for requested {symbol!r}"
                    )
                observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                if row.get("sector_code") or row.get("subsector_code"):
                    repo.append_classification_observation(ins, {
                        "observed_at": observed_at,
                        "observed_date": row.get("observed_date"),
                        "effective_from": None,
                        "effective_to": None,
                        "sector_code": row.get("sector_code"),
                        "sector_name": row.get("sector_name"),
                        "subsector_code": row.get("subsector_code"),
                        "subsector_name": row.get("subsector_name"),
                        "membership_basis": "brsapi_observed_snapshot",
                        "quality_status": "snapshot_only_effective_date_unknown",
                        "provider": "brsapi",
                        "source_endpoint": "Symbol.php",
                        "source_url": response.safe_url,
                        "raw": row.get("raw"),
                    })
                summary["symbol"] = 1
                repo.set_coverage(ins, endpoint, "all", "ok", 1, "symbol and sector metadata parsed")

            elif key == "adjusted_prices":
                rows = parser.adjusted_candles(response.data)
                batch = repo.replace_adjusted_price_snapshot(ins, rows, response.safe_url)
                count = int(batch["row_count"])
                summary["adjusted_prices"] = count
                summary["adjusted_price_batch_id"] = batch.get("batch_id")
                summary["adjusted_price_history_revision_detected"] = batch.get("history_revision_detected", False)
                status = "ok" if count else "empty"
                detail = (
                    "type=3 vendor-adjusted response stored as one atomic active snapshot; "
                    "component semantics (cash dividends/capital actions) and full-history completeness "
                    "are not independently verified; CODAL DPS is not added again"
                )
                if batch.get("batch_id"):
                    detail += (
                        f"; batch={batch['batch_id']}; overlap_changed="
                        f"{batch['overlap_changed_rows']}/{batch['overlap_compared_rows']}"
                    )
                repo.set_coverage(ins, endpoint, "all", status, count, detail[:300])

            elif key == "investor_flows":
                rows = parser.investor_flows(response.data)
                count = repo.upsert_investor_flows(ins, rows, response.safe_url)
                summary["investor_flows"] = count
                status = "ok" if count else "empty"
                repo.set_coverage(ins, endpoint, "all", status, count,
                                  "type=1 daily individual/legal buy/sell counts, volumes and values")

        except BrsApiQuotaExceeded as exc:
            _save_failure(repo, ins, endpoint, exc)
            summary["status"] = "quota_exhausted"
            issue("info", "brsapi_daily_quota_exhausted", str(exc))
            # Reserve the remaining daily quota for other instruments on the next run.
            break
        except (BrsApiError, parser.BrsApiParseError, ValueError) as exc:
            _save_failure(repo, ins, endpoint, exc)
            summary["status"] = "partial"
            issue("warning", endpoint + "_failed", str(exc))
            continue

    if summary["status"] != "quota_exhausted" and all(
        repo.get_coverage(ins, "brsapi_" + name).get(("brsapi_" + name, "all"), {}).get("status") in ("ok", "empty")
        for name in ("symbol", "adjusted_prices", "investor_flows")
    ):
        summary["status"] = "complete"
    summary["daily_requests_used"] = client.repo.get_brsapi_request_usage()
    summary["daily_request_limit"] = client.cfg.brsapi_daily_request_limit
    return summary


def collect_brsapi_index_snapshots(client: BrsApiClient | None, repo: Repository, issue) -> dict:
    """Collect current BRSAPI index snapshots; these are NOT a historical index series."""
    if client is None:
        return {"status": "disabled", "rows": 0}
    total = 0
    for kind in (1, 2, 3):
        path, params = ep.indices(kind)
        try:
            response = client.get_json(path, params, endpoint=f"brsapi_index_type_{kind}")
            if not response.found:
                continue
            rows = parser.index_snapshots(response.data, kind)
            total += repo.upsert_brsapi_index_snapshots(rows, response.safe_url)
        except (BrsApiError, parser.BrsApiParseError, ValueError) as exc:
            issue("info", f"brsapi_index_type_{kind}_failed", str(exc))
    return {"status": "ok" if total else "partial", "rows": total,
            "daily_requests_used": repo.get_brsapi_request_usage()}
