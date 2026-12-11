"""All SQL lives here.  Callers deal in plain dicts / dataclasses."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import zlib
from contextlib import nullcontext
from decimal import Decimal
from typing import Any, Iterable

from providers.tsetmc.models import DailyPrice, InstrumentRef
from utils.dates import to_jalali_str
from utils.numbers import db_num
from utils.text import classify_shareholder, normalize_fa


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _min(a: str | None, b: str | None) -> str | None:
    return b if a is None else a if b is None else min(a, b)


def _max(a: str | None, b: str | None) -> str | None:
    return b if a is None else a if b is None else max(a, b)


def _json_default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    return repr(o)


# Bulk writes are committed in chunks, not in one transaction (2026-11-11,
# "database is locked" fix).  A single transaction that inserts thousands
# of rows (a big symbol's holdings: ~36,000) holds the SQLite write lock
# for minutes on a large database, and any other process writing in the
# meantime -- another download, or the http-cache write of a snapshot
# response -- waits out the 30 s busy timeout and fails with
# "database is locked" (seen 2026-11-08: a worker's cache_put died while
# its sibling built a big symbol).  Committing every 500 rows keeps each
# lock hold to seconds, so a waiting writer always gets in.  The cost is
# atomicity: a failed batch now leaves earlier chunks committed instead of
# rolling back the whole batch.  That is safe here because every bulk
# write is idempotent (INSERT OR REPLACE on the primary key, or a
# DELETE-then-rebuild that the pipeline recomputes from scratch), so
# re-running the stage completes the missing rows; and no workbook is
# exported until the build stage completes, so a partial table never
# reaches an output file.
WRITE_CHUNK_ROWS = 500


def _chunks(rows: list, size: int | None = None):
    """Yield successive slices of ``rows`` (one empty slice when empty).

    ``size`` defaults to WRITE_CHUNK_ROWS at call time (not at definition
    time) so tests can shrink it via monkeypatch.
    """
    if size is None:
        size = WRITE_CHUNK_ROWS
    if not rows:
        yield []
        return
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


class Repository:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------ cache + log
    def cache_get(self, url: str) -> tuple[int, str, str] | None:
        r = self.conn.execute(
            "SELECT http_status, body, fetched_at FROM http_cache WHERE url=?", (url,)
        ).fetchone()
        if not r:
            return None
        return r["http_status"], zlib.decompress(r["body"]).decode("utf-8"), r["fetched_at"]

    def cache_put(self, url: str, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO http_cache(url,http_status,body,fetched_at,sha256) VALUES (?,?,?,?,?)",
                (url, status, zlib.compress(raw, 6), utcnow(), hashlib.sha256(raw).hexdigest()),
            )

    def cache_delete(self, url: str) -> None:
        """Invalidate one HTTP response cache entry without touching source records.

        Used when a non-empty HTTP 200 response cannot be parsed. The generic
        HTTP client caches by URL before format-specific parsing, so callers
        must be able to evict a malformed response and let the next run retry.
        """
        with self.conn:
            self.conn.execute("DELETE FROM http_cache WHERE url=?", (url,))

    def log_fetch(self, *, symbol=None, ins_code=None, shareholder_ref=None, endpoint=None,
                  url=None, request_date=None, outcome: str, http_status=None, nbytes=None,
                  retry_count=0, from_cache=False, error=None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO fetch_log(ts,symbol,ins_code,shareholder_ref,endpoint,url,request_date,
                   outcome,http_status,bytes,retry_count,from_cache,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (utcnow(), symbol, ins_code, shareholder_ref, endpoint, url, request_date,
                 outcome, http_status, nbytes, retry_count, int(from_cache), error))

    def get_fetch_errors(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM fetch_log WHERE ins_code=? AND outcome IN ('error','not_found') ORDER BY id",
            (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- companies
    def upsert_company(self, ref: InstrumentRef, symbol_norm: str, source_url: str) -> None:
        # BUG-005: a zero total is a placeholder, not a real share count
        # (GetInstrumentIdentity.zTitad is always 0.0 in the recorded samples,
        # and parse_instrument_info / parse_instrument_history already map
        # zero to None).  The old COALESCE only guarded NULL, so a raw 0
        # carried by parse_identity / parse_search overwrote a previously
        # valid positive total.  Only a positive value is a usable total
        # for shares outstanding, so any non-positive incoming value is
        # normalised to None here: the existing COALESCE then keeps the
        # stored value on conflict, and a new company stores "absent"
        # (NULL) rather than a misleading 0.  Positive totals are passed
        # through unchanged, as before.
        total = ref.total_shares if ref.total_shares and ref.total_shares > 0 else None
        with self.conn:
            self.conn.execute(
                """INSERT INTO companies(ins_code,symbol,symbol_normalized,name,cisin,total_shares_current,source_url,retrieved_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code) DO UPDATE SET symbol=excluded.symbol, symbol_normalized=excluded.symbol_normalized,
                     name=COALESCE(excluded.name,name), cisin=COALESCE(excluded.cisin,cisin),
                     total_shares_current=COALESCE(excluded.total_shares_current,total_shares_current),
                     source_url=excluded.source_url, retrieved_at=excluded.retrieved_at""",
                (ref.ins_code, ref.symbol or "", symbol_norm, ref.name, ref.cisin,
                 total, source_url, utcnow()))

    # columns update_company may touch (names are interpolated into SQL, so keep this a whitelist)
    COMPANY_UPDATABLE = frozenset({"price_depth_note", "cisin", "instrument_kind",
                                   "total_shares_current", "total_shares_source", "total_shares_date",
                                   "fund_reg_no", "initiation_date"})

    def update_company(self, ins_code: str, **fields: Any) -> bool:
        """Set selected columns on an EXISTING company row; every other column is left untouched.
        Returns False if no row has this ins_code (nothing is inserted)."""
        if not fields:
            raise ValueError("update_company: no fields given")
        bad = set(fields) - self.COMPANY_UPDATABLE
        if bad:
            raise ValueError(f"update_company: column(s) not updatable: {sorted(bad)}")
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.conn:
            cur = self.conn.execute(f"UPDATE companies SET {sets} WHERE ins_code=?",
                                    (*fields.values(), ins_code))
        return cur.rowcount > 0

    def get_company(self, ins_code: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM companies WHERE ins_code=?", (ins_code,)).fetchone()
        return dict(r) if r else None

    def get_share_counts(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM company_share_counts WHERE ins_code=? ORDER BY date", (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def upsert_share_counts(self, ins_code: str, rows: list[dict]) -> None:
        """BUG-012A: historical-series upsert, not a replacement.

        Dated share counts are historical facts keyed by (ins_code, date): a
        date's total is observed, corrected (same key, new values), or
        confirmed missing (a row with total_shares=None) -- it is never
        legitimately deleted by a later run.  Each supplied row is therefore
        written with INSERT OR REPLACE on its primary key, and dates absent
        from ``rows`` are left untouched.  An empty input is a no-op.  The
        caller (``collectors/total_shares.py``) decides which dates are
        eligible to be written; this method must not be given a degraded
        input and expected to protect dates the caller already discarded.
        Committed in chunks of WRITE_CHUNK_ROWS (2026-11-11, "database is
        locked" fix): each chunk is its own transaction, so a failed batch
        leaves earlier chunks committed; re-running the stage completes
        the rest (INSERT OR REPLACE is idempotent).
        """
        for chunk in _chunks(rows):
            with self.conn:
                for r in chunk:
                    self.conn.execute(
                        """INSERT OR REPLACE INTO company_share_counts(ins_code,date,total_shares,
                           previous_total_shares,total_shares_change,basis,data_available,effective_date,
                           source,source_url,retrieved_at,note)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ins_code, r["date"], db_num(r.get("total_shares")),
                         db_num(r.get("previous_total_shares")), db_num(r.get("total_shares_change")),
                         r.get("basis"), int(bool(r.get("data_available"))), r.get("effective_date"),
                         r.get("source"), r.get("source_url"), r.get("retrieved_at"), r.get("note")))

    def get_company_daily(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM company_daily WHERE ins_code=? ORDER BY date", (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def replace_company_daily(self, ins_code: str, rows: list[dict]) -> None:
        # BUG-012D: company-daily rows are one per calendar date union
        # holdings date (services/company_history.py::build_company_daily),
        # so an empty rebuild with stored rows means the calendar and
        # holdings inputs vanished, not that the company legitimately has
        # no daily data -- a legitimate empty result only occurs on a
        # first run, when nothing is stored yet.  Refuse the destructive
        # replace in that case instead of silently clearing history.
        # Unavailable share counts do NOT trigger this guard: the builder
        # already produces honest rows with total_company_shares=None and
        # data_completeness=holders_only_total_shares_unavailable for them.
        if not rows and self.get_company_daily(ins_code):
            raise ValueError(
                f"refusing to replace populated company_daily for {ins_code} with an empty rebuild: "
                f"calendar and holdings inputs are empty or unavailable, which is not evidence of no daily data")
        # Chunked commits (2026-11-11, "database is locked" fix).  The
        # DELETE runs in the first chunk's transaction, so a failure in
        # chunk 0 rolls the DELETE back too; a failure in a later chunk
        # leaves the DELETE + earlier chunks committed, and the next
        # build re-runs the stage and rebuilds the table fully.
        for i, chunk in enumerate(_chunks(rows)):
            with self.conn:
                if i == 0:
                    self.conn.execute("DELETE FROM company_daily WHERE ins_code=?", (ins_code,))
                for r in chunk:
                    self.conn.execute(
                        """INSERT OR REPLACE INTO company_daily(ins_code,symbol,date,total_company_shares,
                           previous_total_company_shares,total_shares_change,total_shares_basis,
                           disclosed_shareholder_count,total_shareholder_count,total_shareholder_count_note,
                           disclosed_shares_sum,disclosed_ownership_percent_sum,corporate_action,
                           corporate_action_date,data_completeness,source)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ins_code, r["symbol"], r["date"], r.get("total_company_shares"),
                         r.get("previous_total_company_shares"), r.get("total_shares_change"),
                         r.get("total_shares_basis"), r.get("disclosed_shareholder_count"),
                         r.get("total_shareholder_count"), r.get("total_shareholder_count_note"),
                         r.get("disclosed_shares_sum"), db_num(r.get("disclosed_ownership_percent_sum")),
                         r.get("corporate_action"), r.get("corporate_action_date"),
                         r.get("data_completeness"), r.get("source")))

    def find_companies_by_symbol(self, symbol_norm: str) -> list[dict]:
        """All companies whose normalized symbol matches, in ins_code order.

        ``symbol_normalized`` is only a non-unique index (the table's primary
        key is ``ins_code``), so a lookup by normalized symbol can legitimately
        return several distinct companies.  Callers must never treat the first
        row as the answer; use this list, or ``find_company_by_symbol``.
        The ordering is deterministic for error messages only -- it is never
        a selection rule.
        """
        rows = self.conn.execute(
            "SELECT * FROM companies WHERE symbol_normalized=? ORDER BY ins_code", (symbol_norm,)).fetchall()
        return [dict(r) for r in rows]

    def find_company_by_symbol(self, symbol_norm: str) -> dict | None:
        """The company for a normalized symbol, or None if there is none.

        Raises ``AmbiguousSymbol`` (defined in ``collectors.companies``) when
        several distinct companies match, instead of returning an arbitrary
        first row.  The import is deferred to avoid a module cycle:
        ``collectors.companies`` imports this module.  By the time this
        method runs, both modules are fully loaded, so the deferred import
        returns the same exception class every caller sees.
        """
        from collectors.companies import AmbiguousSymbol

        rows = self.find_companies_by_symbol(symbol_norm)
        codes = {r["ins_code"] for r in rows}
        if len(codes) > 1:
            raise AmbiguousSymbol(
                f"{symbol_norm!r} matches several companies: "
                f"{[(r['symbol'], r['name'], r['ins_code']) for r in rows]} - pass the insCode instead")
        return rows[0] if rows else None

    # ------------------------------------------------------------ trading days
    def replace_trading_days(self, ins_code: str, prices: Iterable[DailyPrice], source_url: str) -> int:
        rows = [(ins_code, p.date.isoformat(), to_jalali_str(p.date), int(p.is_trading_day),
                 db_num(p.p_closing), db_num(p.p_last), db_num(p.p_first), db_num(p.p_min),
                 db_num(p.p_max), db_num(p.p_yesterday), db_num(p.trades), db_num(p.volume), db_num(p.value),
                 source_url, utcnow(), 1) for p in prices]
        # Chunked commits (2026-11-11, "database is locked" fix); the
        # DELETE runs in the first chunk's transaction (see
        # replace_company_daily).
        for i, chunk in enumerate(_chunks(rows)):
            with self.conn:
                if i == 0:
                    self.conn.execute("DELETE FROM trading_days WHERE ins_code=?", (ins_code,))
                if chunk:
                    self.conn.executemany(
                        "INSERT OR REPLACE INTO trading_days VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", chunk)
        return len(rows)

    def upsert_trading_days(self, ins_code: str, prices: Iterable[DailyPrice], source_url: str) -> int:
        """BUG-013: scoped upsert for workbook imports, not a replacement.

        Each supplied row is written with INSERT OR REPLACE on its primary
        key (ins_code, date); dates absent from ``prices`` are left
        untouched, and an empty input is a no-op.  A workbook import
        cannot prove that its date set is the complete history -- the
        import contract takes prices exactly as an earlier run recorded
        them, from the workbook's holdings rows, with no completeness
        flag -- so it must never delete trading days outside the
        workbook's range.  ``replace_trading_days`` keeps its existing
        full-replacement semantics for the price-collection path, where
        the Stage 23 gate validates the list before the write; only the
        workbook import may use this scoped method.  Committed in chunks
        of WRITE_CHUNK_ROWS (2026-11-11, "database is locked" fix): each
        chunk is its own transaction, so a failed batch leaves earlier
        chunks committed; re-running the import completes the rest.
        """
        rows = [(ins_code, p.date.isoformat(), to_jalali_str(p.date), int(p.is_trading_day),
                 db_num(p.p_closing), db_num(p.p_last), db_num(p.p_first), db_num(p.p_min),
                 db_num(p.p_max), db_num(p.p_yesterday), db_num(p.trades), db_num(p.volume), db_num(p.value),
                 source_url, utcnow(), 1) for p in prices]
        for chunk in _chunks(rows):
            with self.conn:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO trading_days VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", chunk)
        return len(rows)

    def get_trading_days(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM trading_days WHERE ins_code=? ORDER BY date", (ins_code,)).fetchall()
        return [dict(r) for r in rows]




    def rebuild_instrument_analytics(self, ins_code: str, *, benchmark_rows: list[dict] | None = None,
                                     horizons=(21,63,126,252)) -> dict:
        """Rebuild instrument raw/adjusted returns and benchmark-relative strength from local sources."""
        from services.instrument_analytics import build_instrument_returns, build_relative_strength

        prices = self.get_trading_days(ins_code)
        adjusted = self.get_adjusted_prices(ins_code)
        returns = build_instrument_returns(prices, adjusted)
        self.replace_instrument_returns(ins_code, returns)

        benchmark_id, benchmark_type = None, None
        if benchmark_rows is None:
            universe = self.get_universe_row(ins_code) or {}
            market = universe.get("market")
            benchmark_code = {
                "TSE": "32097828799138957",
                "IFB": "43685683301327984",
                "IFB_BASE": "43685683301327984",
            }.get(market)
            if benchmark_code:
                benchmark_id, benchmark_type = benchmark_code, market
                benchmark_rows = []
                previous = None
                for index_row in self.get_market_index_history(benchmark_code):
                    close = Decimal(str(index_row["index_close"])) if index_row.get("index_close") is not None else None
                    daily_return = (
                        close / previous - Decimal(1)
                        if close is not None and close > 0 and previous is not None and previous > 0 else None
                    )
                    if daily_return is not None:
                        benchmark_rows.append({"date": index_row["date"], "daily_return": daily_return})
                    previous = close if close is not None and close > 0 else None
        else:
            benchmark_id, benchmark_type = "custom_benchmark", "custom"

        rs_rows = []
        if benchmark_rows:
            rs_rows = build_relative_strength(
                returns, benchmark_rows, horizons=horizons,
                benchmark_id=benchmark_id or "market",
                benchmark_type=benchmark_type or "market",
                return_basis="raw_price_vs_official_index",
            )
            self.replace_instrument_relative_strength(ins_code, rs_rows)
        else:
            with self.conn:
                self.conn.execute(
                    """DELETE FROM instrument_relative_strength_daily
                       WHERE ins_code=? AND methodology_version=?""",
                    (ins_code, "instrument-analytics-v1"))

        return {
            "price_return_rows": len(returns),
            "adjusted_return_rows": sum(1 for row in returns if row.get("total_return") is not None),
            "relative_strength_rows": len(rs_rows),
            "benchmark_id": benchmark_id,
            "benchmark_available": bool(benchmark_rows),
            "adjusted_price_rows": len(adjusted),
        }

    def rank_instrument_relative_strength(self, methodology_version: str = "instrument-analytics-v1") -> int:
        rows = [dict(row) for row in self.conn.execute(
            """SELECT ins_code,date,benchmark_id,horizon_sessions,relative_strength
               FROM instrument_relative_strength_daily
               WHERE methodology_version=? AND relative_strength IS NOT NULL""",
            (methodology_version,))]
        grouped = {}
        for row in rows:
            key = (row["date"], row["benchmark_id"], row["horizon_sessions"])
            grouped.setdefault(key, []).append(row)
        updates = []
        for members in grouped.values():
            ordered = sorted(members, key=lambda x: Decimal(str(x["relative_strength"])), reverse=True)
            for rank, row in enumerate(ordered, 1):
                updates.append((rank, row["ins_code"], row["date"], row["benchmark_id"],
                                row["horizon_sessions"], methodology_version))
        with self.conn:
            self.conn.executemany(
                """UPDATE instrument_relative_strength_daily SET relative_strength_rank=?
                   WHERE ins_code=? AND date=? AND benchmark_id=? AND horizon_sessions=? AND methodology_version=?""",
                updates)
        return len(updates)

    def rebuild_group_rotation(self, methodology_version: str = "instrument-analytics-v1") -> dict:
        from services.instrument_analytics import build_group_rotation

        companies = self.conn.execute("SELECT ins_code FROM companies ORDER BY ins_code").fetchall()
        membership, return_map, flow_map, cap_map, rs_rows = {}, {}, {}, {}, []
        eligible_count = 0
        for company in companies:
            ins = company["ins_code"]
            universe = self.get_universe_row(ins) or {}
            if universe and (universe.get("decision") != "eligible" or universe.get("kind") != "ordinary_equity"):
                continue
            eligible_count += 1
            history = self.get_classification_history(ins)
            prices = self.get_trading_days(ins)
            returns = self.get_instrument_returns(ins, methodology_version)
            flows = self.get_investor_flows(ins)
            rs_rows.extend(
                row for row in self.get_instrument_relative_strength(ins)
                if row.get("methodology_version") == methodology_version
            )
            for row in returns:
                return_map[(ins, row["date"])] = row
            for row in flows:
                flow_map[(ins, row["date"])] = row

            for item in history:
                member = {
                    "sector_code": item.get("sector_code"), "sector_name": item.get("sector_name"),
                    "subsector_code": item.get("subsector_code"), "subsector_name": item.get("subsector_name"),
                }
                if item.get("membership_basis") in ("source_effective_date", "backfilled_verified"):
                    first, last = item.get("effective_from"), item.get("effective_to")
                    membership_days = [
                        row["date"] for row in prices
                        if first and row["date"] >= first and (not last or row["date"] <= last)
                    ]
                else:
                    # A current classification observation applies only on its observed day.
                    observed_day = (item.get("observed_at") or "")[:10]
                    membership_days = [observed_day] if observed_day else []
                for day in membership_days:
                    membership[(ins, day)] = member

            trading = [row for row in prices if row.get("is_trading_day")]
            shares_by_day = {row["date"]: row for row in self.get_share_counts(ins)}
            for n in range(1, len(trading)):
                today, previous = trading[n], trading[n - 1]
                share_row = shares_by_day.get(previous["date"])
                previous_close = previous.get("p_closing")
                if (share_row and share_row.get("data_available") and share_row.get("total_shares")
                        and previous_close):
                    cap_map[(ins, today["date"])] = (
                        Decimal(str(share_row["total_shares"])) * Decimal(str(previous_close))
                    )

        rows = build_group_rotation(
            rs_rows, membership, return_map, flow_map, cap_map,
            methodology_version=methodology_version,
        )
        self.replace_group_rotation(rows)
        return {
            "instruments_considered": eligible_count,
            "membership_observations": len(membership),
            "relative_strength_rows": len(rs_rows),
            "rotation_rows": len(rows),
            "groups": len({(row["group_level"], row["group_code"]) for row in rows}),
        }

    # ------------------------------------------------ instrument analytics datasets (schema v4)
    def append_classification_observation(self, ins_code: str, row: dict) -> None:
        """Append a dated observation; never infer membership effective dates."""
        with self.conn:
            self.conn.execute(
                """INSERT OR IGNORE INTO instrument_classification_history(
                   ins_code,observed_at,observed_date,effective_from,effective_to,sector_code,sector_name,
                   subsector_code,subsector_name,membership_basis,quality_status,provider,
                   source_endpoint,source_url,raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ins_code,row.get("observed_at") or utcnow(),row.get("observed_date"),
                 row.get("effective_from"),row.get("effective_to"),row.get("sector_code"),row.get("sector_name"),
                 row.get("subsector_code"),row.get("subsector_name"),row.get("membership_basis","first_observed"),
                 row.get("quality_status","observed"),row.get("provider","tsetmc"),row["source_endpoint"],
                 row["source_url"],json.dumps(row.get("raw"),ensure_ascii=False,default=_json_default)))

    def get_classification_history(self, ins_code: str) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_classification_history'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM instrument_classification_history WHERE ins_code=? ORDER BY observed_at", (ins_code,))]

    def get_latest_classification_membership(self, ins_code: str) -> dict | None:
        row = self.conn.execute(
            """SELECT * FROM instrument_classification_history
               WHERE ins_code=? ORDER BY observed_at DESC LIMIT 1""", (ins_code,)).fetchone()
        return dict(row) if row else None

    def replace_instrument_returns(self, ins_code: str, rows: list[dict]) -> int:
        versions = {row["methodology_version"] for row in rows} or {"instrument-analytics-v1"}
        with self.conn:
            for version in versions:
                self.conn.execute(
                    "DELETE FROM instrument_return_daily WHERE ins_code=? AND methodology_version=?",
                    (ins_code,version))
            for row in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO instrument_return_daily(
                       ins_code,date,methodology_version,price_close,previous_price_close,price_return,
                       price_return_index,adjusted_close,cash_dividend_per_share,dividend_event_count,
                       corporate_action_factor,total_return,total_return_index,total_return_source,
                       quality_status,quality_notes,calculated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code,row["date"],row["methodology_version"],db_num(row.get("price_close")),
                     db_num(row.get("previous_price_close")),db_num(row.get("price_return")),
                     db_num(row.get("price_return_index")),db_num(row.get("adjusted_close")),
                     db_num(row.get("cash_dividend_per_share")),row.get("dividend_event_count",0),
                     db_num(row.get("corporate_action_factor")),db_num(row.get("total_return")),
                     db_num(row.get("total_return_index")),row.get("total_return_source"),
                     row["quality_status"],row.get("quality_notes"),utcnow()))
        return len(rows)

    def get_instrument_returns(self, ins_code: str, methodology_version: str | None = None) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_return_daily'").fetchone():
            return []
        if methodology_version:
            rows = self.conn.execute(
                """SELECT * FROM instrument_return_daily WHERE ins_code=? AND methodology_version=? ORDER BY date""",
                (ins_code,methodology_version)).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT * FROM instrument_return_daily WHERE ins_code=? ORDER BY date,methodology_version""",
                (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def replace_instrument_relative_strength(self, ins_code: str, rows: list[dict]) -> int:
        with self.conn:
            if rows:
                scopes = {(row["methodology_version"],row["benchmark_id"],row["horizon_sessions"]) for row in rows}
                for version,benchmark,horizon in scopes:
                    self.conn.execute(
                        """DELETE FROM instrument_relative_strength_daily
                           WHERE ins_code=? AND methodology_version=? AND benchmark_id=? AND horizon_sessions=?""",
                        (ins_code,version,benchmark,horizon))
            for row in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO instrument_relative_strength_daily(
                       ins_code,date,benchmark_id,benchmark_type,horizon_sessions,methodology_version,
                       instrument_cumulative_return,benchmark_cumulative_return,relative_strength,
                       relative_strength_rank,observations_count,quality_status,quality_notes,return_basis,calculated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code,row["date"],row["benchmark_id"],row["benchmark_type"],row["horizon_sessions"],
                     row["methodology_version"],db_num(row.get("instrument_cumulative_return")),
                     db_num(row.get("benchmark_cumulative_return")),db_num(row.get("relative_strength")),
                     row.get("relative_strength_rank"),row.get("observations_count",0),row["quality_status"],
                     row.get("quality_notes"),row.get("return_basis"),utcnow()))
        return len(rows)

    def get_instrument_relative_strength(self, ins_code: str) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_relative_strength_daily'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            """SELECT * FROM instrument_relative_strength_daily WHERE ins_code=? ORDER BY date,benchmark_id,horizon_sessions""",
            (ins_code,))]

    def replace_group_rotation(self, rows: list[dict]) -> int:
        versions = {row["methodology_version"] for row in rows} or {"instrument-analytics-v1"}
        with self.conn:
            for version in versions:
                self.conn.execute("DELETE FROM group_rotation_daily WHERE methodology_version=?", (version,))
            for row in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO group_rotation_daily(
                       group_level,group_code,date,horizon_sessions,benchmark_id,methodology_version,group_name,
                       relative_strength,rank,rank_change,constituents_expected,constituents_with_data,
                       coverage_ratio,group_total_return,cap_weighted_return,net_individual_flow_value,
                       net_legal_flow_value,flow_coverage_ratio,advance_count,decline_count,flat_count,
                       rotation_state,quality_status,quality_notes,calculated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["group_level"],row["group_code"],row["date"],row["horizon_sessions"],row["benchmark_id"],
                     row["methodology_version"],row.get("group_name"),db_num(row.get("relative_strength")),
                     row.get("rank"),row.get("rank_change"),row.get("constituents_expected"),
                     row.get("constituents_with_data"),db_num(row.get("coverage_ratio")),
                     db_num(row.get("group_total_return")),db_num(row.get("cap_weighted_return")),
                     db_num(row.get("net_individual_flow_value")),db_num(row.get("net_legal_flow_value")),
                     db_num(row.get("flow_coverage_ratio")),row.get("advance_count"),row.get("decline_count"),
                     row.get("flat_count"),row.get("rotation_state"),row["quality_status"],
                     row.get("quality_notes"),utcnow()))
        return len(rows)

    def get_group_rotation(self, *, date: str | None = None, horizon_sessions: int | None = None) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_rotation_daily'").fetchone():
            return []
        sql = "SELECT * FROM group_rotation_daily WHERE 1=1"
        args = []
        if date is not None:
            sql += " AND date=?"; args.append(date)
        if horizon_sessions is not None:
            sql += " AND horizon_sessions=?"; args.append(horizon_sessions)
        sql += " ORDER BY date,benchmark_id,horizon_sessions,rank"
        return [dict(r) for r in self.conn.execute(sql,args)]

    def reserve_brsapi_request(self, daily_limit: int) -> bool:
        """Atomically reserve one outbound BrsApi request in today's UTC quota."""
        day = dt.datetime.now(dt.timezone.utc).date().isoformat()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO brsapi_request_usage(request_date,request_count,updated_at) VALUES (?,0,?)",
                (day, utcnow()))
            row = self.conn.execute(
                "SELECT request_count FROM brsapi_request_usage WHERE request_date=?", (day,)).fetchone()
            if row["request_count"] >= daily_limit:
                return False
            self.conn.execute(
                "UPDATE brsapi_request_usage SET request_count=request_count+1,updated_at=? WHERE request_date=?",
                (utcnow(), day))
        return True

    def get_brsapi_request_usage(self, day: str | None = None) -> int:
        day = day or dt.datetime.now(dt.timezone.utc).date().isoformat()
        row = self.conn.execute(
            "SELECT request_count FROM brsapi_request_usage WHERE request_date=?", (day,)).fetchone()
        return int(row["request_count"]) if row else 0

    def upsert_adjusted_prices(self, ins_code: str, rows: list[dict], source_url: str,
                               provider: str = "brsapi_candlestick_type_3") -> int:
        from itertools import islice
        total = 0
        iterator = iter(rows)
        while True:
            chunk = list(islice(iterator, 500))
            if not chunk:
                break
            with self.conn:
                self.conn.executemany(
                    """INSERT INTO instrument_adjusted_prices(
                       ins_code,date,open,high,low,close,volume,provider,source_endpoint,
                       source_url,raw_json,retrieved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(ins_code,date,provider) DO UPDATE SET
                       open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,
                       volume=excluded.volume,source_url=excluded.source_url,raw_json=excluded.raw_json,
                       retrieved_at=excluded.retrieved_at""",
                    [(ins_code,row["date"],db_num(row.get("open")),db_num(row.get("high")),
                      db_num(row.get("low")),db_num(row["close"]),row.get("volume"),provider,
                      "Candlestick.php?type=3",source_url,
                      json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow())
                     for row in chunk])
            total += len(chunk)
        return total

    def replace_adjusted_price_snapshot(self, ins_code: str, rows: list[dict], source_url: str,
                                        provider: str = "brsapi_candlestick_type_3") -> dict:
        """Atomically replace one instrument/provider's active type-3 series.

        The provider response is treated as one indivisible snapshot. Old rows
        are never left alongside new rows in the active read model. Batch
        metadata records overlap revisions so callers can detect whether a
        later download changed already-observed historical candles.
        """
        import hashlib
        from decimal import Decimal, InvalidOperation

        if not rows:
            return {"row_count": 0, "batch_id": None, "status": "empty"}

        ordered = sorted(rows, key=lambda row: str(row["date"]))
        dates = [str(row["date"]) for row in ordered]
        if len(dates) != len(set(dates)):
            raise ValueError("adjusted-price snapshot contains duplicate dates")
        for row in ordered:
            try:
                close = Decimal(str(row["close"]))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"invalid adjusted close on {row.get('date')}") from exc
            if not close.is_finite() or close <= 0:
                raise ValueError(f"non-positive or non-finite adjusted close on {row.get('date')}")

        # Canonical numeric text makes the content hash independent of dict
        # insertion order and stable across equivalent Decimal representations.
        canonical = []
        for row in ordered:
            canonical.append({
                "date": str(row["date"]),
                "open": str(row.get("open")) if row.get("open") is not None else None,
                "high": str(row.get("high")) if row.get("high") is not None else None,
                "low": str(row.get("low")) if row.get("low") is not None else None,
                "close": str(row["close"]),
                "volume": row.get("volume"),
            })
        canonical_text = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        content_sha = hashlib.sha256(canonical_text.encode("utf-8")).hexdigest()
        retrieved_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        batch_id = hashlib.sha256(
            f"{ins_code}|{provider}|{retrieved_at}|{content_sha}".encode("utf-8")
        ).hexdigest()

        previous_state = self.conn.execute(
            """SELECT active_batch_id FROM instrument_adjusted_price_batch_state
               WHERE ins_code=? AND provider=?""", (ins_code, provider)
        ).fetchone()
        previous_batch_id = str(previous_state["active_batch_id"]) if previous_state else None
        previous_rows = {
            str(row["date"]): Decimal(str(row["close"]))
            for row in self.conn.execute(
                """SELECT date,close FROM instrument_adjusted_prices
                   WHERE ins_code=? AND provider=?""", (ins_code, provider)
            )
        }
        new_closes = {str(row["date"]): Decimal(str(row["close"])) for row in ordered}
        overlap = set(previous_rows).intersection(new_closes)
        changed = sum(1 for day in overlap if previous_rows[day] != new_closes[day])

        # The full active-series replacement, batch metadata and active pointer
        # commit together. A failed insert leaves the previous active series intact.
        with self.conn:
            self.conn.execute(
                """INSERT INTO instrument_adjusted_price_batches(
                   batch_id,ins_code,provider,source_endpoint,source_url,retrieved_at,
                   first_date,last_date,row_count,content_sha256,previous_batch_id,
                   overlap_compared_rows,overlap_changed_rows,history_revision_detected,
                   semantics_status,snapshot_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (batch_id,ins_code,provider,"Candlestick.php?type=3",source_url,retrieved_at,
                 dates[0],dates[-1],len(ordered),content_sha,previous_batch_id,len(overlap),
                 changed,int(changed > 0),"vendor_type3_components_unverified",
                 "single_response_snapshot_history_completeness_unverified"),
            )
            self.conn.execute(
                "DELETE FROM instrument_adjusted_prices WHERE ins_code=? AND provider=?",
                (ins_code,provider),
            )
            self.conn.executemany(
                """INSERT INTO instrument_adjusted_prices(
                   ins_code,date,open,high,low,close,volume,provider,source_endpoint,
                   source_url,raw_json,retrieved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [(ins_code,row["date"],db_num(row.get("open")),db_num(row.get("high")),
                  db_num(row.get("low")),db_num(row["close"]),row.get("volume"),provider,
                  "Candlestick.php?type=3",source_url,
                  json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),retrieved_at)
                 for row in ordered],
            )
            self.conn.execute(
                """INSERT INTO instrument_adjusted_price_batch_state(ins_code,provider,active_batch_id,updated_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(ins_code,provider) DO UPDATE SET
                   active_batch_id=excluded.active_batch_id,updated_at=excluded.updated_at""",
                (ins_code,provider,batch_id,retrieved_at),
            )
        return {
            "row_count": len(ordered), "batch_id": batch_id, "retrieved_at": retrieved_at,
            "first_date": dates[0], "last_date": dates[-1],
            "content_sha256": content_sha, "previous_batch_id": previous_batch_id,
            "overlap_compared_rows": len(overlap), "overlap_changed_rows": changed,
            "history_revision_detected": bool(changed),
            "semantics_status": "vendor_type3_components_unverified",
        }

    def get_active_adjusted_price_batch(self, ins_code: str,
                                        provider: str = "brsapi_candlestick_type_3") -> dict | None:
        if not self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_adjusted_price_batch_state'"
        ).fetchone():
            return None
        row = self.conn.execute(
            """SELECT b.* FROM instrument_adjusted_price_batch_state s
               JOIN instrument_adjusted_price_batches b ON b.batch_id=s.active_batch_id
               WHERE s.ins_code=? AND s.provider=?""", (ins_code,provider)
        ).fetchone()
        return dict(row) if row else None

    def get_adjusted_prices(self, ins_code: str, provider: str = "brsapi_candlestick_type_3") -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_adjusted_prices'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            """SELECT * FROM instrument_adjusted_prices WHERE ins_code=? AND provider=? ORDER BY date""",
            (ins_code,provider))]

    def upsert_investor_flows(self, ins_code: str, rows: list[dict], source_url: str,
                              provider: str = "brsapi_history_type_1") -> int:
        if not rows:
            return 0
        with self.conn:
            self.conn.executemany(
                """INSERT INTO instrument_investor_flow_daily(
                   ins_code,date,buy_count_individual,buy_count_legal,sell_count_individual,sell_count_legal,
                   buy_volume_individual,buy_volume_legal,sell_volume_individual,sell_volume_legal,
                   buy_value_individual,buy_value_legal,sell_value_individual,sell_value_legal,
                   net_individual_flow_value,net_legal_flow_value,net_individual_flow_volume,net_legal_flow_volume,
                   provider,source_endpoint,source_url,raw_json,retrieved_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code,date,provider) DO UPDATE SET
                   buy_count_individual=excluded.buy_count_individual,buy_count_legal=excluded.buy_count_legal,
                   sell_count_individual=excluded.sell_count_individual,sell_count_legal=excluded.sell_count_legal,
                   buy_volume_individual=excluded.buy_volume_individual,buy_volume_legal=excluded.buy_volume_legal,
                   sell_volume_individual=excluded.sell_volume_individual,sell_volume_legal=excluded.sell_volume_legal,
                   buy_value_individual=excluded.buy_value_individual,buy_value_legal=excluded.buy_value_legal,
                   sell_value_individual=excluded.sell_value_individual,sell_value_legal=excluded.sell_value_legal,
                   net_individual_flow_value=excluded.net_individual_flow_value,
                   net_legal_flow_value=excluded.net_legal_flow_value,
                   net_individual_flow_volume=excluded.net_individual_flow_volume,
                   net_legal_flow_volume=excluded.net_legal_flow_volume,
                   source_url=excluded.source_url,raw_json=excluded.raw_json,retrieved_at=excluded.retrieved_at""",
                [(ins_code,row["date"],row.get("Buy_CountI"),row.get("Buy_CountN"),
                  row.get("Sell_CountI"),row.get("Sell_CountN"),row.get("Buy_I_Volume"),
                  row.get("Buy_N_Volume"),row.get("Sell_I_Volume"),row.get("Sell_N_Volume"),
                  db_num(row.get("Buy_I_Value")),db_num(row.get("Buy_N_Value")),
                  db_num(row.get("Sell_I_Value")),db_num(row.get("Sell_N_Value")),
                  db_num(row.get("net_individual_flow_value")),db_num(row.get("net_legal_flow_value")),
                  row.get("net_individual_flow_volume"),row.get("net_legal_flow_volume"),provider,
                  "History.php?type=1",source_url,
                  json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow())
                 for row in rows])
        return len(rows)

    def get_investor_flows(self, ins_code: str, provider: str = "brsapi_history_type_1") -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_investor_flow_daily'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            """SELECT * FROM instrument_investor_flow_daily WHERE ins_code=? AND provider=? ORDER BY date""",
            (ins_code,provider))]

    def upsert_market_index(self, index_code: str, market: str, name: str,
                            index_kind: str = "official_market_index", provider: str = "tsetmc") -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO market_indices(index_code,market,index_name,index_kind,provider,active,source_url,retrieved_at)
                   VALUES (?,?,?,?,?,1,NULL,?) ON CONFLICT(index_code) DO UPDATE SET
                   market=excluded.market,index_name=excluded.index_name,index_kind=excluded.index_kind,
                   provider=excluded.provider,active=1,retrieved_at=excluded.retrieved_at""",
                (index_code,market,name,index_kind,provider,utcnow()))

    def upsert_market_index_history(self, index_code: str, rows: list[dict], source_url: str,
                                    provider: str = "tsetmc_index_getindexb2history") -> int:
        if not rows:
            return 0
        with self.conn:
            self.conn.executemany(
                """INSERT INTO market_index_daily(index_code,date,index_close,index_low,index_high,provider,
                   source_endpoint,source_url,raw_json,retrieved_at,quality_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?, 'observed')
                   ON CONFLICT(index_code,date,provider) DO UPDATE SET
                   index_close=excluded.index_close,index_low=excluded.index_low,index_high=excluded.index_high,
                   source_url=excluded.source_url,raw_json=excluded.raw_json,retrieved_at=excluded.retrieved_at""",
                [(index_code,row["date"],db_num(row["index_close"]),db_num(row.get("index_low")),
                  db_num(row.get("index_high")),provider,"Index/GetIndexB2History",source_url,
                  json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow()) for row in rows])
        return len(rows)

    def get_market_index_history(self, index_code: str) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_index_daily'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM market_index_daily WHERE index_code=? ORDER BY date", (index_code,))]

    def get_market_index_history_for_market(self, market: str) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_index_daily'").fetchone():
            return []
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_indices'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            """SELECT d.* FROM market_index_daily d JOIN market_indices i ON i.index_code=d.index_code
               WHERE i.market=? AND i.active=1 ORDER BY d.date""", (market,))]

    def upsert_brsapi_index_snapshots(self, rows: list[dict], source_url: str) -> int:
        if not rows:
            return 0
        with self.conn:
            for row in rows:
                observed_at = utcnow()
                self.conn.execute(
                    """INSERT OR REPLACE INTO brsapi_index_snapshots(
                       index_type,index_name,observed_at,observed_date,observed_time,state,index_value,
                       index_change,index_change_percent,index_equal_weight,index_equal_weight_change,
                       market_value,market_value_main,market_value_base,trades_count,volume,value,
                       source_url,raw_json,retrieved_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["index_type"],row.get("name") or f"type_{row['index_type']}",observed_at,row.get("date"),
                     row.get("time"),row.get("state"),db_num(row.get("index_value")),db_num(row.get("index_change")),
                     db_num(row.get("index_change_percent")),db_num(row.get("index_equal_weight")),
                     db_num(row.get("index_equal_weight_change")),db_num(row.get("market_value")),
                     db_num(row.get("market_value_main")),db_num(row.get("market_value_base")),
                     row.get("trades_count"),row.get("volume"),db_num(row.get("value")),source_url,
                     json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow()))
        return len(rows)

    # ------------------------------------------------ sector-index source datasets
    def upsert_instrument_classification(self, ins_code: str, row: dict) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO instrument_classifications(ins_code,c_sec_val,l_sec_val,c_so_sec_val,l_so_sec_val,
                   source_endpoint,source_url,raw_json,retrieved_at) VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code) DO UPDATE SET c_sec_val=excluded.c_sec_val,l_sec_val=excluded.l_sec_val,
                   c_so_sec_val=excluded.c_so_sec_val,l_so_sec_val=excluded.l_so_sec_val,
                   source_endpoint=excluded.source_endpoint,source_url=excluded.source_url,
                   raw_json=excluded.raw_json,retrieved_at=excluded.retrieved_at""",
                (ins_code,row.get("c_sec_val"),row.get("l_sec_val"),row.get("c_so_sec_val"),row.get("l_so_sec_val"),
                 row["source_endpoint"],row["source_url"],json.dumps(row.get("raw"),ensure_ascii=False,default=_json_default),utcnow()))

    def get_instrument_classification(self, ins_code: str) -> dict | None:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='instrument_classifications'").fetchone():
            return None
        r = self.conn.execute("SELECT * FROM instrument_classifications WHERE ins_code=?",(ins_code,)).fetchone()
        return dict(r) if r else None

    def upsert_price_adjustments(self, ins_code: str, rows: list[dict], source_url: str) -> int:
        if not rows: return 0
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """INSERT INTO price_adjustment_observations(ins_code,date,p_closing_adjusted,
                       p_closing_not_adjusted,corporate_type_code,source_url,raw_json,retrieved_at)
                       VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(ins_code,date) DO UPDATE SET
                       p_closing_adjusted=excluded.p_closing_adjusted,p_closing_not_adjusted=excluded.p_closing_not_adjusted,
                       corporate_type_code=excluded.corporate_type_code,source_url=excluded.source_url,
                       raw_json=excluded.raw_json,retrieved_at=excluded.retrieved_at""",
                    (ins_code,row["date"],db_num(row.get("p_closing_adjusted")),db_num(row.get("p_closing_not_adjusted")),
                     str(row.get("corporate_type_code")) if row.get("corporate_type_code") is not None else None,
                     source_url,json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow()))
        return len(rows)

    def get_price_adjustments(self, ins_code: str) -> list[dict]:
        # Prefer the new raw-observation table, but retain older price-adjustment
        # records already stored in corporate_actions before schema v3.
        rows = []
        has_raw = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_adjustment_observations'").fetchone()
        if has_raw:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM price_adjustment_observations WHERE ins_code=? ORDER BY date", (ins_code,))]
        seen = {r["date"] for r in rows}
        legacy = self.conn.execute(
            """SELECT date, ratio, detail, source_url, source_endpoint, retrieved_at, verification_status
               FROM corporate_actions WHERE ins_code=? AND action_type='price_adjustment' ORDER BY date""",
            (ins_code,)).fetchall()
        for r in legacy:
            if r["date"] in seen:
                continue
            rows.append({
                "ins_code": ins_code, "date": r["date"], "p_closing_adjusted": None,
                "p_closing_not_adjusted": None, "corporate_type_code": None,
                "source_url": r["source_url"], "raw_json": None,
                "retrieved_at": r["retrieved_at"], "legacy_ratio": r["ratio"],
                "legacy_detail": r["detail"], "source_endpoint": r["source_endpoint"],
                "verification_status": r["verification_status"],
            })
            seen.add(r["date"])
        return sorted(rows, key=lambda r: r["date"])

    def upsert_dividend_notices(self, ins_code: str, rows: list[dict]) -> int:
        if not rows: return 0
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """INSERT INTO dividend_notices(ins_code,source_notice_id,title,announcement_date,
                       assembly_date,ex_date,payment_date,dps,source_url,approval_status,verification_status,
                       revision_of,raw_json,retrieved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(ins_code,source_notice_id) DO UPDATE SET title=excluded.title,
                       announcement_date=COALESCE(excluded.announcement_date,dividend_notices.announcement_date),
                       assembly_date=COALESCE(excluded.assembly_date,dividend_notices.assembly_date),
                       ex_date=COALESCE(excluded.ex_date,dividend_notices.ex_date),
                       payment_date=COALESCE(excluded.payment_date,dividend_notices.payment_date),
                       dps=COALESCE(excluded.dps,dividend_notices.dps),
                       approval_status=CASE WHEN excluded.approval_status<>'unverified' THEN excluded.approval_status ELSE dividend_notices.approval_status END,
                       verification_status=CASE WHEN excluded.verification_status<>'notice_discovered' THEN excluded.verification_status ELSE dividend_notices.verification_status END,
                       revision_of=COALESCE(excluded.revision_of,dividend_notices.revision_of),
                       source_url=excluded.source_url,raw_json=excluded.raw_json,retrieved_at=excluded.retrieved_at""",
                    (ins_code,row["source_notice_id"],row["title"],row.get("announcement_date"),row.get("assembly_date"),
                     row.get("ex_date"),row.get("payment_date"),db_num(row.get("dps")),row["source_url"],
                     row.get("approval_status","unverified"),row.get("verification_status","notice_discovered"),
                     row.get("revision_of"),json.dumps(row.get("raw",{}),ensure_ascii=False,default=_json_default),utcnow()))
        return len(rows)

    def get_dividend_notices(self, ins_code: str) -> list[dict]:
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dividend_notices'").fetchone():
            return []
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM dividend_notices WHERE ins_code=? ORDER BY announcement_date,source_notice_id",(ins_code,))]

    # -------------------------------------------------------- corporate actions
    def replace_corporate_actions(self, ins_code: str, actions: list[dict]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM corporate_actions WHERE ins_code=?", (ins_code,))
            for a in actions:
                self.conn.execute(
                    """INSERT OR REPLACE INTO corporate_actions(ins_code,date,jalali_date,action_type,old_total_shares,
                       new_total_shares,ratio,detail,source_endpoint,source_url,retrieved_at,
                       event_date,effective_date,share_change_amount,source,verification_status,notes)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code, a["date"], to_jalali_str(dt.date.fromisoformat(a["date"])), a["action_type"],
                     a.get("old_total_shares"), a.get("new_total_shares"), db_num(a.get("ratio")),
                     a.get("detail"), a["source_endpoint"], a.get("source_url"), utcnow(),
                     a.get("event_date"), a.get("effective_date"), db_num(a.get("share_change_amount")),
                     a.get("source"), a.get("verification_status"), a.get("notes")))

    def upsert_corporate_actions(self, ins_code: str, actions: list[dict]) -> None:
        """BUG-012C: category-scoped upsert, not a whole-table replacement.

        Each supplied row is written with INSERT OR REPLACE on its primary
        key (ins_code, date, action_type, source_endpoint); rows absent
        from ``actions`` are left untouched, and an empty input is a no-op.
        This is what makes category isolation possible: a caller writes
        only the categories it successfully collected (feed, derived, price
        adjustments, or inferred), and previously stored records from other
        categories -- or from a failed category in the same run -- survive.
        The caller decides which categories are eligible; this method must
        not be given a degraded input and expected to protect records the
        caller already discarded.  The whole batch stays in one
        ``with self.conn:`` transaction, so a failed insert rolls back
        every row.  ``replace_corporate_actions`` is retained only for the
        existing idempotency test and for an explicit full rebuild; no
        production collector or import path may use it for a partial result.
        """
        with self.conn:
            for a in actions:
                self.conn.execute(
                    """INSERT OR REPLACE INTO corporate_actions(ins_code,date,jalali_date,action_type,old_total_shares,
                       new_total_shares,ratio,detail,source_endpoint,source_url,retrieved_at,
                       event_date,effective_date,share_change_amount,source,verification_status,notes)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code, a["date"], to_jalali_str(dt.date.fromisoformat(a["date"])), a["action_type"],
                     a.get("old_total_shares"), a.get("new_total_shares"), db_num(a.get("ratio")),
                     a.get("detail"), a["source_endpoint"], a.get("source_url"), utcnow(),
                     a.get("event_date"), a.get("effective_date"), db_num(a.get("share_change_amount")),
                     a.get("source"), a.get("verification_status"), a.get("notes")))

    def get_corporate_actions(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM corporate_actions WHERE ins_code=? ORDER BY date, action_type", (ins_code,))]

    # ------------------------------------------------------------- identities
    def upsert_shareholder(self, scheme: str, sid: int, name: str | None,
                           seen_date: str | None, commit: bool = True) -> tuple[bool, str | None]:
        """Insert/update the master row.  Returns (is_new, previous_normalised_name_if_changed)."""
        norm = normalize_fa(name)
        typ, basis = classify_shareholder(name)
        cur = self.conn.execute(
            "SELECT * FROM shareholders WHERE id_scheme=? AND shareholder_id=?", (scheme, sid)).fetchone()
        changed_from = None
        with (self.conn if commit else nullcontext()):
            if cur is None:
                self.conn.execute(
                    "INSERT INTO shareholders VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (scheme, sid, name, norm or None, typ, basis, seen_date, seen_date, None, None))
                is_new = True
            else:
                is_new = False
                first, last = _min(cur["first_seen_date"], seen_date), _max(cur["last_seen_date"], seen_date)
                new_name, new_norm, new_typ, new_basis = cur["name"], cur["name_normalized"], cur["shareholder_type"], cur["shareholder_type_source"]
                if name and (cur["name"] is None or (seen_date or "") >= (cur["last_seen_date"] or "")):
                    if cur["name_normalized"] and cur["name_normalized"] != norm:
                        changed_from = cur["name_normalized"]
                    new_name, new_norm, new_typ, new_basis = name, norm, typ, basis
                self.conn.execute(
                    """UPDATE shareholders SET name=?,name_normalized=?,shareholder_type=?,shareholder_type_source=?,
                       first_seen_date=?,last_seen_date=? WHERE id_scheme=? AND shareholder_id=?""",
                    (new_name, new_norm, new_typ, new_basis, first, last, scheme, sid))
            if name:
                n = self.conn.execute(
                    "SELECT * FROM shareholder_names WHERE id_scheme=? AND shareholder_id=? AND name=?",
                    (scheme, sid, name)).fetchone()
                if n is None:
                    self.conn.execute("INSERT INTO shareholder_names VALUES (?,?,?,?,?,?)",
                                      (scheme, sid, name, norm, seen_date, seen_date))
                else:
                    self.conn.execute(
                        "UPDATE shareholder_names SET first_seen_date=?, last_seen_date=? WHERE id_scheme=? AND shareholder_id=? AND name=?",
                        (_min(n["first_seen_date"], seen_date), _max(n["last_seen_date"], seen_date), scheme, sid, name))
        return is_new, changed_from

    def touch_seen(self, ins_code: str, scheme: str, sid: int, first: str | None, last: str | None,
                   commit: bool = True) -> None:
        with (self.conn if commit else nullcontext()):
            r = self.conn.execute("SELECT first_seen_date,last_seen_date FROM shareholders WHERE id_scheme=? AND shareholder_id=?",
                                  (scheme, sid)).fetchone()
            if r is not None:
                self.conn.execute(
                    "UPDATE shareholders SET first_seen_date=?, last_seen_date=? WHERE id_scheme=? AND shareholder_id=?",
                    (_min(r["first_seen_date"], first), _max(r["last_seen_date"], last), scheme, sid))
            c = self.conn.execute(
                "SELECT first_seen_date,last_seen_date FROM shareholder_company WHERE ins_code=? AND id_scheme=? AND shareholder_id=?",
                (ins_code, scheme, sid)).fetchone()
            if c is None:
                self.conn.execute("INSERT INTO shareholder_company VALUES (?,?,?,?,?)", (ins_code, scheme, sid, first, last))
            else:
                self.conn.execute(
                    "UPDATE shareholder_company SET first_seen_date=?, last_seen_date=? WHERE ins_code=? AND id_scheme=? AND shareholder_id=?",
                    (_min(c["first_seen_date"], first), _max(c["last_seen_date"], last), ins_code, scheme, sid))

    def get_shareholder(self, scheme: str, sid: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM shareholders WHERE id_scheme=? AND shareholder_id=?", (scheme, sid)).fetchone()
        return dict(r) if r else None

    def get_shareholder_names(self, scheme: str, sid: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM shareholder_names WHERE id_scheme=? AND shareholder_id=? ORDER BY first_seen_date", (scheme, sid))]

    def add_link(self, ins_code: str, a: tuple[str, int], b: tuple[str, int], basis: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO shareholder_id_links VALUES (?,?,?,?,?,?,?)",
                              (ins_code, a[0], a[1], b[0], b[1], basis, utcnow()))

    def get_links(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM shareholder_id_links WHERE ins_code=?", (ins_code,))]

    def replace_xref(self, ins_code: str, rows: list[dict]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM shareholder_id_xref WHERE ins_code=?", (ins_code,))
            for r in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO shareholder_id_xref(ins_code,source_scheme,source_id,canonical_scheme,
                       canonical_id,status,evidence_count,evidence,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (ins_code, r["source_scheme"], r["source_id"], r["canonical_scheme"], r["canonical_id"],
                     r["status"], r.get("evidence_count", 0), r.get("evidence"), utcnow()))

    def get_xref(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM shareholder_id_xref WHERE ins_code=? ORDER BY source_scheme, source_id", (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def add_link_candidate(self, ins_code: str, a: tuple[str, int], b: tuple[str, int], evidence: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO identity_link_candidates VALUES (?,?,?,?,?,?,'unconfirmed',?)",
                              (ins_code, a[0], a[1], b[0], b[1], evidence, utcnow()))

    def get_link_candidates(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM identity_link_candidates WHERE ins_code=?", (ins_code,))]

    def get_company_shareholders(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT sc.ins_code, c.symbol, s.id_scheme, s.shareholder_id, s.name, s.shareholder_type,
                      s.raw_source_ids, s.identity_status, sc.first_seen_date, sc.last_seen_date
           FROM shareholder_company sc
           JOIN shareholders s ON s.id_scheme=sc.id_scheme AND s.shareholder_id=sc.shareholder_id
           JOIN companies c ON c.ins_code=sc.ins_code
           WHERE sc.ins_code=? ORDER BY s.id_scheme, s.shareholder_id""", (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- holdings
    HOLDING_COLS = (
        "ins_code symbol id_scheme shareholder_id date jalali_date shares price price_field market_value "
        "ownership_percent ownership_percent_calc ownership_diff total_company_shares total_shares_basis "
        "previous_date previous_shares shares_change shares_change_percent gap_trading_days change_type "
        "corporate_action corporate_action_date corporate_action_ratio source_change_code source_change_amount "
        "anomaly_flags data_available note source source_endpoint source_url retrieved_at "
        "raw_source_id raw_id_scheme identity_status change_calculation_status entry_status "
        "valuation_status price_date is_exchange_day prev_close_price prev_close_date previous_total_company_shares").split()

    def replace_holdings(self, ins_code: str, rows: list[dict]) -> int:
        cols = self.HOLDING_COLS
        sql = f"INSERT INTO shareholder_holdings({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        # BUG-012D: holdings rows are derived from ALL stored observations,
        # and a holder who genuinely exits still produces a departure row
        # (shares=None, via compute_removed_markers), never zero rows.  An
        # empty rebuild with stored holdings therefore means the
        # observation input vanished or was entirely invalid, not that all
        # holders exited -- zero output rows is not evidence of zero
        # holders.  Refuse the destructive replace in that case.  A
        # legitimate empty result only occurs on a first run, when nothing
        # is stored yet, and is allowed.  Holder-set containment is
        # deliberately NOT checked here: identity merges legitimately
        # change canonical keys, so a stored holder key disappearing from
        # a new build is not by itself proof of loss.
        if not rows and self.get_holdings(ins_code):
            raise ValueError(
                f"refusing to replace populated holdings for {ins_code} with an empty rebuild: "
                f"no valid observations produced rows, which is not evidence that all holders exited")
        # Committed in chunks of WRITE_CHUNK_ROWS (2026-11-11, "database
        # is locked" fix): a big symbol's holdings are tens of thousands
        # of rows, and one transaction for all of them held the write
        # lock for minutes.  The DELETE runs in the first chunk's
        # transaction, so a failure in chunk 0 rolls the DELETE back too;
        # a failure in a later chunk leaves the DELETE + earlier chunks
        # committed, and the next build re-runs the stage and rebuilds
        # the table fully (no workbook is exported until the build
        # completes).
        for i, chunk in enumerate(_chunks(rows)):
            with self.conn:
                if i == 0:
                    self.conn.execute("DELETE FROM shareholder_holdings WHERE ins_code=?", (ins_code,))
                for r in chunk:
                    self.conn.execute(sql, tuple(db_num(r.get(c)) if isinstance(r.get(c), Decimal) else r.get(c) for c in cols))
        return len(rows)

    def get_holdings(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT h.*, s.name AS shareholder_name, s.shareholder_type
               FROM shareholder_holdings h
               LEFT JOIN shareholders s ON s.id_scheme=h.id_scheme AND s.shareholder_id=h.shareholder_id
               WHERE h.ins_code=? ORDER BY h.date, h.id_scheme, h.shareholder_id""", (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def replace_other_holdings(self, scheme: str, sid: int, source: str, rows: list[dict]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM other_holdings WHERE id_scheme=? AND shareholder_id=? AND source=?", (scheme, sid, source))
            for r in rows:
                self.conn.execute("INSERT OR REPLACE INTO other_holdings VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  (scheme, sid, r["held_ins_code"], r.get("held_symbol"), r.get("held_name"),
                                   db_num(r.get("shares")), db_num(r.get("percent")), source, r.get("source_url"), utcnow()))

    def upsert_other_holdings(self, scheme: str, sid: int, source: str, rows: list[dict]) -> None:
        """BUG-007: INSERT OR REPLACE without the DELETE that replace_*
        performs.  Used only by collect_other_holdings_api when a holder's
        refresh is incomplete (some share id failed): it stores the
        successfully fetched companies without destroying rows for the
        share ids that were never fetched.  replace_other_holdings is
        unchanged and remains the only path used for a complete refresh
        and by the legacy caller, so their replacement semantics are
        untouched.  The PK (id_scheme, shareholder_id, held_ins_code,
        source) prevents duplicates either way."""
        with self.conn:
            for r in rows:
                self.conn.execute("INSERT OR REPLACE INTO other_holdings VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  (scheme, sid, r["held_ins_code"], r.get("held_symbol"), r.get("held_name"),
                                   db_num(r.get("shares")), db_num(r.get("percent")), source, r.get("source_url"), utcnow()))

    # -------------------------------------------------------------------- funds
    def replace_fund_stats(self, ins_code: str, reg_no: int, rows: list[dict], source_url: str) -> int:
        """Replace the fund statistics for one (ins_code, reg_no) pair.

        Follows the other ``replace_*`` methods: one transaction, DELETE the
        existing rows for this instrument + registration number only (other
        registration numbers for the same instrument are left untouched),
        then INSERT OR REPLACE the supplied rows.  An empty ``rows`` list
        therefore clears the stored stats for that pair, it does not error.
        Numeric fields go through ``db_num`` like every other repository
        writer, so Decimal values are stored as int/float, never as strings.
        """
        with self.conn:
            self.conn.execute("DELETE FROM fund_stats WHERE ins_code=? AND reg_no=?", (ins_code, reg_no))
            for r in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO fund_stats(ins_code,reg_no,record_date,nav_sub,nav_red,
                       nav_stat,net_asset,units_derived,source_url,retrieved_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code, reg_no, r["record_date"], db_num(r.get("nav_sub")),
                     db_num(r.get("nav_red")), db_num(r.get("nav_stat")), db_num(r.get("net_asset")),
                     db_num(r.get("units_derived")), source_url, utcnow()))
        return len(rows)

    # ---------------------------------------------------------------- progress
    def set_coverage(self, ins_code: str, endpoint: str, request_key: str, status: str,
                     rows: int = 0, detail: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO collection_coverage(ins_code,endpoint,request_key,status,rows,detail,updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code,endpoint,request_key) DO UPDATE SET status=excluded.status,
                     rows=excluded.rows, detail=excluded.detail, updated_at=excluded.updated_at""",
                (ins_code, endpoint, request_key, status, rows, detail, utcnow()))

    def get_coverage(self, ins_code: str, endpoint: str | None = None) -> dict:
        if endpoint is None:
            rows = self.conn.execute(
                "SELECT * FROM collection_coverage WHERE ins_code=? ORDER BY endpoint, request_key", (ins_code,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM collection_coverage WHERE ins_code=? AND endpoint=? ORDER BY request_key",
                (ins_code, endpoint)).fetchall()
        return {(r["endpoint"], r["request_key"]): dict(r) for r in rows}

    def set_shareholder_identity(self, scheme: str, sid: int, raw_source_ids: str | None,
                                 identity_status: str | None, commit: bool = True) -> None:
        with (self.conn if commit else nullcontext()):
            self.conn.execute(
                "UPDATE shareholders SET raw_source_ids=?, identity_status=? WHERE id_scheme=? AND shareholder_id=?",
                (raw_source_ids, identity_status, scheme, sid))

    # ---------------------------------------------------------------- progress
    def set_progress(self, ins_code: str, symbol: str, stage: str, status: str,
                     params_hash: str | None = None, detail: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO symbol_progress(ins_code,symbol,stage,status,params_hash,detail,updated_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code) DO UPDATE SET symbol=excluded.symbol, stage=excluded.stage, status=excluded.status,
                     params_hash=COALESCE(excluded.params_hash, params_hash), detail=excluded.detail, updated_at=excluded.updated_at,
                     completed_at=excluded.completed_at""",
                (ins_code, symbol, stage, status, params_hash, detail, utcnow(),
                 utcnow() if status == "completed" else None))

    def get_progress(self, ins_code: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM symbol_progress WHERE ins_code=?", (ins_code,)).fetchone()
        return dict(r) if r else None

    # -------------------------------------------------------- equities universe + exports
    def upsert_universe(self, evidence, classification) -> None:
        """Store one discovery row (evidence + classification).  Re-running
        discovery overwrites the row: discovery state is always the latest
        observation, never an accumulation of stale classifications.

        ``kind`` and ``exclusion_category`` both carry the instrument
        category (``exclusion_category`` is NULL for eligible rows, as
        before); ``flow`` is the market-watch flow, ``cgr_val_cot_title``
        the detailed board title, and ``classification_reason`` the
        classifier's reason -- the persisted evidence for every row.
        """
        from utils.text import normalize_fa
        with self.conn:
            self.conn.execute(
                """INSERT INTO equity_universe(ins_code,symbol,symbol_normalized,name,cisin,market,kind,decision,
                       exclusion_category,flow_title,cgr_val_cot,etf_issued_units,nav,info_status,discovered_at,updated_at,
                       flow,cgr_val_cot_title,classification_reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code) DO UPDATE SET symbol=excluded.symbol, symbol_normalized=excluded.symbol_normalized,
                     name=excluded.name, cisin=excluded.cisin, market=excluded.market, kind=excluded.kind,
                     decision=excluded.decision, exclusion_category=excluded.exclusion_category,
                     flow_title=excluded.flow_title, cgr_val_cot=excluded.cgr_val_cot,
                     etf_issued_units=excluded.etf_issued_units, nav=excluded.nav, info_status=excluded.info_status,
                     updated_at=excluded.updated_at, flow=excluded.flow,
                     cgr_val_cot_title=excluded.cgr_val_cot_title,
                     classification_reason=excluded.classification_reason""",
                (evidence.ins_code, evidence.symbol,
                 normalize_fa(evidence.symbol) if evidence.symbol else None, evidence.name, evidence.cisin,
                 classification.market, classification.kind, classification.decision,
                 classification.category if classification.decision != "eligible" else None,
                 evidence.flow_title, evidence.cgr_val_cot, evidence.etf_issued_units,
                 float(evidence.nav) if evidence.nav is not None else None, evidence.info_status,
                 utcnow(), utcnow(),
                 getattr(evidence, "mw_flow", None),
                 getattr(evidence, "cgr_val_cot_title", None), classification.reason))

    def get_universe(self, decision: str | None = None) -> list[dict]:
        """Universe rows in stable order (market, then symbol).  With no
        decision, all rows."""
        if decision is None:
            cur = self.conn.execute("SELECT * FROM equity_universe ORDER BY market, symbol, ins_code")
        else:
            cur = self.conn.execute(
                "SELECT * FROM equity_universe WHERE decision=? ORDER BY market, symbol, ins_code", (decision,))
        return [dict(r) for r in cur.fetchall()]

    def get_universe_row(self, ins_code: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM equity_universe WHERE ins_code=?", (ins_code,)).fetchone()
        return dict(r) if r else None

    def set_export_status(self, ins_code: str, symbol: str | None, market: str | None, status: str,
                          output_path: str | None, error: str | None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO equity_exports(ins_code,symbol,market,status,output_path,error,updated_at,exported_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(ins_code) DO UPDATE SET symbol=excluded.symbol, market=excluded.market,
                     status=excluded.status, output_path=excluded.output_path, error=excluded.error,
                     updated_at=excluded.updated_at, exported_at=excluded.exported_at""",
                (ins_code, symbol, market, status, output_path, error, utcnow(),
                 utcnow() if status == "exported" else None))

    def get_export_status(self, ins_code: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM equity_exports WHERE ins_code=?", (ins_code,)).fetchone()
        return dict(r) if r else None

    def get_export_candidates(self) -> list[dict]:
        """Eligible stocks whose collection completed, with their export
        state.  The caller decides per row whether export is still
        needed (missing, failed, or pointing at a deleted file)."""
        cur = self.conn.execute(
            """SELECT u.ins_code, u.symbol, u.market, p.status AS progress_status,
                      e.status AS export_status, e.output_path
               FROM equity_universe u
               JOIN symbol_progress p ON p.ins_code = u.ins_code AND p.status = 'completed'
               LEFT JOIN equity_exports e ON e.ins_code = u.ins_code
               WHERE u.decision = 'eligible'
               ORDER BY u.market, u.symbol, u.ins_code""")
        return [dict(r) for r in cur.fetchall()]

    # -------------------------------------------------------- issues and gaps
    def clear_run_artifacts(self, ins_code: str) -> None:
        # NOTE (BUG-002): shareholder_id_links are deliberately NOT deleted
        # here.  They are same-source-row evidence, not per-run scratch:
        # a link is created only when one source row carried both ids, and
        # it cannot be rebuilt for a snapshot date that a resumed run skips
        # as already covered.  Deleting it destroyed exactly the historical
        # evidence for departed holders.  Validation issues, data gaps and
        # unconfirmed link candidates ARE deleted: they are regenerated
        # every run (candidates are rebuilt in the build stage), so keeping
        # them would only carry stale per-run diagnostics forward.  Keeping
        # links also keeps IdentityService's cross-run conflict check
        # working: a new row contradicting a preserved link still raises
        # conflicting_id_link instead of silently replacing it.
        with self.conn:
            self.conn.execute("DELETE FROM validation_issues WHERE ins_code=?", (ins_code,))
            self.conn.execute("DELETE FROM data_gaps WHERE ins_code=?", (ins_code,))
            self.conn.execute("DELETE FROM identity_link_candidates WHERE ins_code=?", (ins_code,))

    def add_issue(self, *, ins_code=None, symbol=None, scheme=None, sid=None, date=None,
                  severity: str, code: str, message: str = "", raw: Any = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO validation_issues(ins_code,symbol,id_scheme,shareholder_id,date,severity,code,message,raw,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (ins_code, symbol, scheme, sid, date, severity, code, message,
                 json.dumps(raw, default=_json_default, ensure_ascii=False) if raw is not None else None, utcnow()))

    def get_issues(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM validation_issues WHERE ins_code=? ORDER BY id", (ins_code,))]

    def get_reconciliation(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM reconciliation_items WHERE ins_code=? ORDER BY created_at, id", (ins_code,))]

    def replace_reconciliation(self, ins_code: str, items: list[dict]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM reconciliation_items WHERE ins_code=?", (ins_code,))
            for it in items:
                va = it.get("value_a")
                vb = it.get("value_b")
                from decimal import Decimal
                if isinstance(va, Decimal):
                    va = str(va)
                if isinstance(vb, Decimal):
                    vb = str(vb)
                self.conn.execute(
                    """INSERT INTO reconciliation_items(ins_code,symbol,category,date,id_scheme,shareholder_id,
                       severity,description,value_a,value_b,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (ins_code, it.get("symbol"), it.get("category"), it.get("date"),
                     it.get("id_scheme"), it.get("shareholder_id"), it.get("severity"),
                     it.get("description"), va, vb, utcnow()))

    def add_gap(self, *, ins_code: str, scheme=None, sid=None, date_from=None, date_to=None,
                reason: str, endpoint: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO data_gaps(ins_code,id_scheme,shareholder_id,date_from,date_to,data_available,reason,endpoint,created_at)
                   VALUES (?,?,?,?,?,0,?,?,?)""",
                (ins_code, scheme, sid, date_from, date_to, reason, endpoint, utcnow()))

    def add_observation(self, obs: dict) -> str:
        """Insert or reconcile a raw source observation.

        Natural key (BUG-016, unchanged): (ins_code, endpoint, id_scheme,
        source_id, row_date).  Returns one of:

        - 'inserted': no row for the key existed.
        - 'duplicate': a row for the key exists and every substantive
          persisted field is equivalent to the incoming row.
        - 'updated': a row for the key exists with the same share count
          but one or more other persisted fields differ; the row is
          updated in place (no new row, no key change).
        - 'conflict': a row for the key exists with a different share
          count; the existing row is left untouched, as before.
        - 'invalid_date': row_date is missing/empty; nothing is inserted
          (previously this silently inserted an unbounded number of
          NULL-dated rows, because NULL never matches in SQL).

        Substantive fields compared, after normalising to stored form:
        source_url, request_ref, raw_holder_id, raw_share_id, name,
        percent, change_code, change_amount, raw_json.  shares is the
        conflict field, not an update field.

        None/empty policy: an incoming None (or empty string, for text
        fields) carries no new information, so it never overwrites a
        stored non-None value, and it does not by itself make a row
        'updated'.  An incoming non-None value fills a stored None or
        replaces a stored different value.  Zero is a real value, not
        missing, for numeric fields.

        retrieved_at policy: retrieved_at is a receipt timestamp, not
        source data — every live re-fetch generates a new one, so a
        difference in retrieved_at alone must NOT turn a duplicate into
        an update (that would destroy the duplicate signal).  It is
        therefore excluded from the equivalence comparison, but it IS
        refreshed to the incoming value (or now) when a row is updated
        for a substantive field change.

        Concurrency: if a concurrent insert wins the race between the
        SELECT and the INSERT, the UNIQUE constraint raises
        IntegrityError; that error is caught, the row is re-read, and
        the same duplicate/update/conflict policy is applied instead
        of leaking an unhandled exception for a normal duplicate race.
        """
        row_date = obs.get("row_date")
        if isinstance(row_date, dt.datetime):
            row_date = row_date.date().isoformat()
        elif isinstance(row_date, dt.date):
            row_date = row_date.isoformat()
        if row_date is None or (isinstance(row_date, str) and not row_date.strip()):
            return "invalid_date"
        key = (obs["ins_code"], obs["endpoint"], obs["id_scheme"], obs["source_id"], row_date)
        cur = self.conn.execute(
            "SELECT * FROM source_observations WHERE ins_code=? AND endpoint=? AND id_scheme=? "
            "AND source_id=? AND row_date=?", key).fetchone()
        if cur is None:
            try:
                with self.conn:
                    self.conn.execute(
                        """INSERT INTO source_observations(ins_code,endpoint,source_url,request_ref,row_date,
                           raw_holder_id,raw_share_id,id_scheme,source_id,name,shares,percent,change_code,
                           change_amount,raw_json,retrieved_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (obs["ins_code"], obs["endpoint"], obs["source_url"], obs.get("request_ref"),
                         row_date, obs.get("raw_holder_id"), obs.get("raw_share_id"),
                         obs["id_scheme"], obs["source_id"], obs.get("name"), db_num(obs.get("shares")),
                         db_num(obs.get("percent")), obs.get("change_code"), db_num(obs.get("change_amount")),
                         json.dumps(obs.get("raw"), default=_json_default, ensure_ascii=False)
                         if obs.get("raw") is not None else None,
                         obs.get("retrieved_at", utcnow())))
                return "inserted"
            except sqlite3.IntegrityError:
                # A concurrent insert of the same key won the race.
                cur = self.conn.execute(
                    "SELECT * FROM source_observations WHERE ins_code=? AND endpoint=? AND id_scheme=? "
                    "AND source_id=? AND row_date=?", key).fetchone()
                if cur is None:
                    raise
        return self._reconcile_observation(cur, obs, key, row_date)

    def _reconcile_observation(self, cur, obs: dict, key: tuple, row_date: str) -> str:
        """Apply the duplicate/update/conflict policy to an existing row."""
        if cur["shares"] != db_num(obs.get("shares")):
            return "conflict"
        incoming = {
            "source_url": obs.get("source_url"),
            "request_ref": obs.get("request_ref"),
            "raw_holder_id": obs.get("raw_holder_id"),
            "raw_share_id": obs.get("raw_share_id"),
            "name": obs.get("name"),
            "percent": db_num(obs.get("percent")),
            "change_code": obs.get("change_code"),
            "change_amount": db_num(obs.get("change_amount")),
            "raw_json": json.dumps(obs.get("raw"), default=_json_default, ensure_ascii=False)
            if obs.get("raw") is not None else None,
        }
        merged = {}
        for field, value in incoming.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                merged[field] = cur[field]
            else:
                merged[field] = value
        if all(merged[field] == cur[field] for field in merged):
            return "duplicate"
        with self.conn:
            self.conn.execute(
                """UPDATE source_observations SET source_url=?, request_ref=?, raw_holder_id=?,
                   raw_share_id=?, name=?, percent=?, change_code=?, change_amount=?, raw_json=?,
                   retrieved_at=? WHERE ins_code=? AND endpoint=? AND id_scheme=? AND source_id=?
                   AND row_date=?""",
                (merged["source_url"], merged["request_ref"], merged["raw_holder_id"],
                 merged["raw_share_id"], merged["name"], merged["percent"], merged["change_code"],
                 merged["change_amount"], merged["raw_json"],
                 obs.get("retrieved_at", utcnow()), *key))
        return "updated"

    def get_observations(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM source_observations WHERE ins_code=? ORDER BY row_date, id_scheme, source_id",
            (ins_code,)).fetchall()
        return [dict(r) for r in rows]

    def get_gaps(self, ins_code: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM data_gaps WHERE ins_code=? ORDER BY id", (ins_code,))]

    def get_other_holdings_for_company(self, ins_code: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT o.*, s.name AS shareholder_name FROM other_holdings o
               JOIN shareholder_company sc ON sc.id_scheme=o.id_scheme AND sc.shareholder_id=o.shareholder_id
               LEFT JOIN shareholders s ON s.id_scheme=o.id_scheme AND s.shareholder_id=o.shareholder_id
               WHERE sc.ins_code=? ORDER BY o.id_scheme, o.shareholder_id, o.held_ins_code""", (ins_code,)).fetchall()
        return [dict(r) for r in rows]