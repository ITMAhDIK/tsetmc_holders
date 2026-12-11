#!/usr/bin/env python3
"""Refresh BRSAPI Candlestick type=3 snapshots for selected sector members only.

This utility deliberately does not run the normal per-symbol pipeline. It makes
one type-3 request per selected instrument, bypasses the HTTP cache, and stores
each successful non-empty response through the atomic snapshot writer.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from collectors.brsapi import _save_failure
from config import Config
from database.repository import Repository
from database.sqlite import connect, connect_readonly
from providers.brsapi import endpoints as ep, parser
from providers.brsapi.client import BrsApiClient, BrsApiError, BrsApiQuotaExceeded


def select_instruments(conn, sector_codes: list[str], explicit_ids: list[str]) -> list[dict]:
    selected = set(str(x) for x in explicit_ids)
    if sector_codes:
        args = []
        queries = []
        marks = ",".join("?" for _ in sector_codes)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_classification_history'").fetchone():
            queries.append(
                "SELECT h.ins_code FROM instrument_classification_history h "
                "JOIN equity_universe e ON e.ins_code=h.ins_code "
                f"WHERE h.sector_code IN ({marks}) AND e.decision='eligible' "
                "AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE')"
            )
            args.extend(sector_codes)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_classifications'").fetchone():
            queries.append(
                "SELECT c.ins_code FROM instrument_classifications c "
                "JOIN equity_universe e ON e.ins_code=c.ins_code "
                f"WHERE c.c_sec_val IN ({marks}) AND e.decision='eligible' "
                "AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE')"
            )
            args.extend(sector_codes)
        if not queries:
            raise ValueError("sector selection requires classification history or current classifications")
        selected.update(str(r[0]) for r in conn.execute(" UNION ".join(queries), args))
    if not selected:
        raise ValueError("provide --sector-code or --ins-code")
    ids = sorted(selected)
    found = []
    for offset in range(0, len(ids), 400):
        chunk = ids[offset:offset + 400]
        marks = ",".join("?" for _ in chunk)
        found.extend(dict(r) for r in conn.execute(
            f"""SELECT e.ins_code,COALESCE(e.symbol,c.symbol) AS symbol,e.market
                FROM equity_universe e LEFT JOIN companies c ON c.ins_code=e.ins_code
                WHERE e.ins_code IN ({marks}) AND e.decision='eligible'
                  AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE')
                ORDER BY e.ins_code""", chunk))
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="TSETMC holders SQLite database")
    ap.add_argument("--sector-code", action="append", default=[], help="sector code (repeatable)")
    ap.add_argument("--ins-code", action="append", default=[], help="explicit ins_code (repeatable)")
    ap.add_argument("--limit", type=int, default=None, help="optional cap on number of selected instruments")
    ap.add_argument("--force", action="store_true",
                    help="re-download even when a clean v6 type-3 batch is already stored")
    ap.add_argument("--dry-run", action="store_true", help="list selected instruments without migration, writes, or network")
    args = ap.parse_args(argv)

    if not (args.sector_code or args.ins_code):
        ap.error("provide at least one --sector-code or --ins-code")
    db = Path(args.db).expanduser().resolve()
    if not db.is_file():
        print(f"ERROR: database not found: {db}", file=sys.stderr)
        return 2

    if args.dry_run:
        conn = connect_readonly(db)
        try:
            rows = select_instruments(conn, args.sector_code, args.ins_code)
        finally:
            conn.close()
        if args.limit is not None:
            rows = rows[:max(0, args.limit)]
        print(json.dumps({"dry_run": True, "selected_count": len(rows), "instruments": rows},
                         ensure_ascii=False, indent=2))
        return 0

    cfg = Config(db_path=db)
    if not cfg.brsapi_api_key:
        print("ERROR: set BRSAPI_API_KEY before refreshing type-3 candles", file=sys.stderr)
        return 2
    conn = connect(db)  # applies the additive schema migration / backup policy
    repo = Repository(conn)
    try:
        rows = select_instruments(conn, args.sector_code, args.ins_code)
        if args.limit is not None:
            rows = rows[:max(0, args.limit)]
        client = BrsApiClient(cfg, repo)
        results = []
        try:
            for row in rows:
                ins, symbol = str(row["ins_code"]), str(row["symbol"] or "")
                if not symbol:
                    results.append({"ins_code": ins, "status": "skipped", "reason": "missing symbol"})
                    continue
                endpoint = "brsapi_adjusted_prices"
                if not args.force:
                    existing = repo.conn.execute(
                        """SELECT d.download_id,d.row_count,d.first_date,d.last_date
                           FROM instrument_adjusted_price_downloads d
                           JOIN instrument_adjusted_prices p ON p.download_id=d.download_id
                           WHERE d.ins_code=? AND d.provider='brsapi_candlestick_type_3'
                           GROUP BY d.download_id,d.row_count,d.first_date,d.last_date
                           LIMIT 1""", (ins,)
                    ).fetchone()
                    if existing:
                        results.append({
                            "ins_code": ins, "symbol": symbol, "status": "skipped_clean_snapshot",
                            "rows": int(existing["row_count"]), "download_id": existing["download_id"],
                            "first_date": existing["first_date"], "last_date": existing["last_date"],
                        })
                        continue
                if repo.get_brsapi_request_usage() >= cfg.brsapi_daily_request_limit:
                    results.append({"ins_code": ins, "symbol": symbol, "status": "quota_exhausted"})
                    break
                try:
                    path, params = ep.candlestick(symbol, 3)
                    response = client.get_json(
                        path, params, endpoint=endpoint, symbol=symbol, ins_code=ins, cache="none"
                    )
                    if not response.found:
                        repo.set_coverage(ins, endpoint, "all", "not_found", 0, "HTTP 404")
                        results.append({"ins_code": ins, "symbol": symbol, "status": "not_found", "rows": 0})
                        continue
                    candles = parser.adjusted_candles(response.data)
                    if not candles:
                        # Empty/invalid provider history must not delete an existing good series.
                        repo.set_coverage(ins, endpoint, "all", "empty", 0,
                                          "empty type-3 response; existing adjusted snapshot preserved")
                        results.append({"ins_code": ins, "symbol": symbol, "status": "empty_preserved", "rows": 0})
                        continue
                    count = repo.upsert_adjusted_prices(ins, candles, response.safe_url)
                    batch = repo.conn.execute(
                        """SELECT d.download_id,d.retrieved_at,d.first_date,d.last_date,d.content_sha256
                           FROM instrument_adjusted_price_downloads d
                           JOIN instrument_adjusted_prices p ON p.download_id=d.download_id
                           WHERE d.ins_code=? AND d.provider='brsapi_candlestick_type_3'
                           GROUP BY d.download_id,d.retrieved_at,d.first_date,d.last_date,d.content_sha256
                           LIMIT 1""", (ins,)
                    ).fetchone()
                    repo.set_coverage(ins, endpoint, "all", "ok", count,
                                      f"type=3 atomic snapshot; download_id={batch['download_id']}")
                    results.append({
                        "ins_code": ins, "symbol": symbol, "status": "ok", "rows": count,
                        "download_id": batch["download_id"], "retrieved_at": batch["retrieved_at"],
                        "first_date": batch["first_date"], "last_date": batch["last_date"],
                        "content_sha256": batch["content_sha256"],
                    })
                except BrsApiQuotaExceeded as exc:
                    _save_failure(repo, ins, endpoint, exc)
                    results.append({"ins_code": ins, "symbol": symbol, "status": "quota_exhausted"})
                    break
                except (BrsApiError, parser.BrsApiParseError, ValueError, KeyError) as exc:
                    _save_failure(repo, ins, endpoint, exc)
                    results.append({"ins_code": ins, "symbol": symbol, "status": "failed",
                                    "error": str(exc)[:300]})
        finally:
            client.close()
        output = {
            "selected_count": len(rows),
            "processed_count": len(results),
            "success_count": sum(x["status"] == "ok" for x in results),
            "daily_requests_used": repo.get_brsapi_request_usage(),
            "daily_request_limit": cfg.brsapi_daily_request_limit,
            "results": results,
        }
        output["clean_snapshot_count"] = sum(
            item["status"] in ("ok", "skipped_clean_snapshot") for item in results
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output["clean_snapshot_count"] == len(rows) else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
