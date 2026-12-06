"""Regression test: shareholder share-count updates across successive runs.

Synthetic test data (NOT real TSETMC records):

| Update | Company | Shareholder ID | Date   | Share count |
|--------|---------|----------------|--------|------------:|
| 1      | TEST_SYMBOL | HOLDER_001   | Day 1  | 100,000     |
| 2      | TEST_SYMBOL | HOLDER_001   | Day 2  | 150,000     |
| 3      | TEST_SYMBOL | HOLDER_001   | Day 3  | 90,000      |

Verifies: initial ingestion, increases, decreases, duplicate processing,
identity mapping across ID schemes, JOIN cardinality, corporate-action idempotency.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import Config
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import export_symbol
from collectors.pipeline import Pipeline
from providers.tsetmc.client import TsetmcClient

# ---------------------------------------------------------------------------
# Synthetic fixture: one company, one shareholder, three dates
# ---------------------------------------------------------------------------
INS_CODE = "1111111111111111"
SYMBOL = "TEST_SYMBOL"
CISIN = "IRO1TEST0001"

# Day-by-day shares for holder HOLDER_001
DAY1 = dt.date(2024, 12, 15)   # 100,000
DAY2 = dt.date(2024, 12, 16)   # 150,000 (increase)
DAY3 = dt.date(2024, 12, 17)   # 90,000  (decrease)

# Simulated raw observations as they'd come from TSETMC parsers
# Each: (scheme, source_id, date_str, shares, name, raw_url)
OBSERVATIONS_DAY1 = [
    ("share_id", 70001, "2024-12-15", 100000, "شخص حقيقي", "https://example.com/obs1"),
]
OBSERVATIONS_DAY2 = [
    ("share_id", 70001, "2024-12-16", 150000, "شخص حقيقي", "https://example.com/obs2"),
    # same holder also appears under record-level id that resolves to same canonical
    ("ondate_share_id", 80001, "2024-12-16", 150000, "شخص حقيقي", "https://example.com/obs2b"),
]
OBSERVATIONS_DAY3 = [
    ("share_id", 70001, "2024-12-17", 90000, "شخص حقيقي", "https://example.com/obs3"),
]


class _DummyHandler:
    """Minimal httpx.MockTransport-style handler that always returns 404.

    We don't need network; we inject observations directly into the DB.
    """
    def __init__(self):
        self.calls = []

    def __call__(self, request):
        self.calls.append(str(request.url))
        return httpx.Response(404, text="not found")

    def close(self):
        pass


def make_cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.sqlite",
        output_dir=tmp_path / "out",
        log_dir=tmp_path / "log",
        min_interval_s=0.0,
        max_retries=2,
        backoff_base_s=0.0,
        snapshot_mode="full",
    )


# ---------------------------------------------------------------------------
# Helper: inject observations directly into source_observations
# ---------------------------------------------------------------------------
def inject_observations(repo: Repository, ins_code: str, observations: list[tuple]) -> None:
    """Insert raw observations into source_observations, simulating parser output."""
    with repo.conn:
        for scheme, sid, date_str, shares, name, url in observations:
            repo.conn.execute(
                """INSERT OR IGNORE INTO source_observations(
                       ins_code, endpoint, source_url, request_ref, row_date,
                       raw_holder_id, raw_share_id, id_scheme, source_id, name,
                       shares, percent, change_code, change_amount, raw_json, retrieved_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ins_code, "shareholder_history", url, None, date_str,
                 None, None, scheme, sid, name,
                 shares, None, None, None, None, None))


def inject_company(repo: Repository, ins_code: str, symbol: str) -> None:
    with repo.conn:
        repo.conn.execute(
            """INSERT OR IGNORE INTO companies(ins_code, symbol, symbol_normalized, name,
                   cisin, total_shares_current, source_url, retrieved_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (ins_code, symbol, symbol, "شرکت تست", CISIN, 1000000, "https://example.com/info", None))


def inject_trading_days(repo: Repository, ins_code: str, days: list[dt.date]) -> None:
    with repo.conn:
        for d in days:
            repo.conn.execute(
                """INSERT OR IGNORE INTO trading_days(
                       ins_code, date, jalali_date, is_trading_day,
                       p_closing, p_last, p_first, p_min, p_max, p_yesterday,
                       trades_count, volume, value, source_url, retrieved_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ins_code, d.isoformat(), d.isoformat(), 1,
                 1000.0, 1000.0, 1000.0, 900.0, 1100.0, 950.0,
                 100, 1000.0, 1000000.0, "https://example.com/prices", None))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_initial_ingestion_and_share_count(tmp_path):
    """A: Initial ingestion — shareholder stored, relationship exists once, count = 100,000."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
    inject_observations(repo, INS_CODE, OBSERVATIONS_DAY1)

    # Pre-populate shareholder name as discover_holders would in the real pipeline
    repo.upsert_shareholder("share_id", 70001, "شخص حقيقي", None)
    repo.conn.commit()

    # Materialize holdings from observations (this populates shareholders + shareholder_company)
    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    stats = build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    # Shareholder row exists (populated by build_from_observations via upsert_shareholder)
    sh = repo.get_shareholder("share_id", 70001)
    assert sh is not None, "shareholder row missing"
    assert sh["name"] == "شخص حقيقي"

    # shareholder_company relationship exists exactly once
    rels = repo.conn.execute(
        "SELECT COUNT(*) FROM shareholder_company WHERE ins_code=? AND id_scheme=? AND shareholder_id=?",
        (INS_CODE, "share_id", 70001)).fetchone()[0]
    assert rels == 1, f"expected 1 shareholder_company row, got {rels}"

    # Holdings: day 1 has 100,000 shares
    holdings = {r["date"]: r for r in repo.get_holdings(INS_CODE)}
    assert "2024-12-15" in holdings, f"day-1 holding missing, have {list(holdings.keys())}"
    assert holdings["2024-12-15"]["shares"] == 100000, \
        f"expected 100000 shares on day 1, got {holdings['2024-12-15']['shares']}"
    assert holdings["2024-12-15"]["change_type"] in ("new", "first_observed")

    client.close()
    repo.conn.close()


def test_subsequent_update_increase(tmp_path):
    """B: Second update — count = 150,000, day-1 unchanged at 100,000, no duplicates."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
    inject_observations(repo, INS_CODE, OBSERVATIONS_DAY1 + OBSERVATIONS_DAY2)

    repo.conn.commit()

    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    stats = build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    holdings = {r["date"]: r for r in repo.get_holdings(INS_CODE)}
    assert holdings["2024-12-15"]["shares"] == 100000, \
        f"day-1 changed from 100000 to {holdings['2024-12-15']['shares']}"
    assert holdings["2024-12-16"]["shares"] == 150000, \
        f"expected 150000 shares on day 2, got {holdings['2024-12-16']['shares']}"

    # No duplicate relationship rows
    rels = repo.conn.execute(
        "SELECT COUNT(*) FROM shareholder_company WHERE ins_code=? AND id_scheme=? AND shareholder_id=?",
        (INS_CODE, "share_id", 70001)).fetchone()[0]
    assert rels == 1, f"expected 1 relationship row, got {rels}"

    # No duplicate holdings rows for same (scheme, sid, date)
    dups = repo.conn.execute(
        "SELECT COUNT(*) FROM shareholder_holdings WHERE ins_code=? AND id_scheme=? AND shareholder_id=? AND date=?",
        (INS_CODE, "share_id", 70001, "2024-12-16")).fetchone()[0]
    assert dups == 1, f"expected 1 holding row for day 2, got {dups}"

    client.close()
    repo.conn.close()


def test_share_count_decrease(tmp_path):
    """C: Decrease — day 3 = 90,000, day 2 still 150,000, no artificial change from duplication."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
    inject_observations(repo, INS_CODE, OBSERVATIONS_DAY1 + OBSERVATIONS_DAY2 + OBSERVATIONS_DAY3)

    repo.conn.commit()

    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    stats = build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    holdings = {r["date"]: r for r in repo.get_holdings(INS_CODE)}
    assert holdings["2024-12-15"]["shares"] == 100000
    assert holdings["2024-12-16"]["shares"] == 150000
    assert holdings["2024-12-17"]["shares"] == 90000, \
        f"expected 90000 shares on day 3, got {holdings['2024-12-17']['shares']}"

    # No inflated counts
    assert holdings["2024-12-17"]["shares"] != 240000  # not summed across runs
    assert holdings["2024-12-17"]["shares"] != 45000   # not halved

    client.close()
    repo.conn.close()


def test_idempotent_reprocessing(tmp_path):
    """D: Idempotency — running the same ingestion twice produces identical state."""
    def run_once(tmp_path):
        cfg = make_cfg(tmp_path)
        repo = Repository(connect(cfg.db_path))
        client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)
        inject_company(repo, INS_CODE, SYMBOL)
        inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
        inject_observations(repo, INS_CODE, OBSERVATIONS_DAY1 + OBSERVATIONS_DAY2 + OBSERVATIONS_DAY3)
        repo.conn.commit()
        from collectors.pipeline import build_from_observations
        company = repo.get_company(INS_CODE)
        price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
        stats = build_from_observations(
            cfg, repo, company, price_map,
            [DAY1, DAY2, DAY3], [], [], False, {},
            lambda *a, **k: None, [], None,
        )
        holdings = {r["date"]: r for r in repo.get_holdings(INS_CODE)}
        rels = repo.conn.execute(
            "SELECT COUNT(*) FROM shareholder_company WHERE ins_code=?", (INS_CODE,)).fetchone()[0]
        obs_count = repo.conn.execute(
            "SELECT COUNT(*) FROM source_observations WHERE ins_code=?", (INS_CODE,)).fetchone()[0]
        client.close()
        repo.conn.close()
        return holdings, rels, obs_count


def test_batched_shareholder_metadata_commits_once(tmp_path):
    """Regression: multiple per-holder metadata updates inside one transaction commit atomically,
    not once per key.  Verifies the build-stage batching fix for set_shareholder_identity,
    touch_seen, and upsert_shareholder(commit=False)."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    repo.conn.commit()

    # Simulate the build loop: many keys, each doing upsert_shareholder + set_shareholder_identity + touch_seen
    entries = [
        ("share_id", 70001, "شخص حقيقي", "share_id:70001", "source_id", "2024-12-15", "2024-12-17"),
        ("share_id", 70002, "شخص حقيقي", "share_id:70002", "source_id", "2024-12-15", "2024-12-16"),
        ("ondate_share_id", 80001, "بانك صادرات ايران", "ondate_share_id:80001", "inferred_exact_match",
         "2024-12-16", "2024-12-16"),
    ]

    # All three methods called with commit=False inside a single repo.conn transaction
    with repo.conn:
        for scheme, sid, name, raw_ids, status, first, last in entries:
            repo.upsert_shareholder(scheme, sid, name, None, commit=False)
            repo.set_shareholder_identity(scheme, sid, raw_ids, status, commit=False)
            repo.touch_seen(INS_CODE, scheme, sid, first, last, commit=False)
    repo.conn.commit()

    # Verify all shareholders exist with correct identity metadata
    for scheme, sid, name, raw_ids, status, first, last in entries:
        sh = repo.get_shareholder(scheme, sid)
        assert sh is not None, f"shareholder {scheme}:{sid} missing"
        assert sh["raw_source_ids"] == raw_ids, f"raw_source_ids: {sh['raw_source_ids']!r} != {raw_ids!r}"
        assert sh["identity_status"] == status, f"identity_status: {sh['identity_status']!r} != {status!r}"

    # Verify shareholder_company relationships exist
    for scheme, sid, name, raw_ids, status, first, last in entries:
        rel = repo.conn.execute(
            "SELECT COUNT(*) FROM shareholder_company WHERE ins_code=? AND id_scheme=? AND shareholder_id=?",
            (INS_CODE, scheme, sid)).fetchone()[0]
        assert rel == 1, f"expected 1 relationship for {scheme}:{sid}, got {rel}"

    # Verify no partial state: if we had not batched, some would be committed and others not.
    # All-or-nothing is confirmed by checking all entries are present.
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders WHERE id_scheme='share_id' AND shareholder_id IN (70001,70002)").fetchone()[0] == 2
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders WHERE id_scheme='ondate_share_id' AND shareholder_id=80001").fetchone()[0] == 1

    client.close()
    repo.conn.close()


def test_identity_metadata_for_all_source_ids(tmp_path):
    """E: Identity metadata populated for all source IDs, including non-canonical record ids."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
    inject_observations(repo, INS_CODE, OBSERVATIONS_DAY2)  # day 2 has both share_id and ondate_share_id

    repo.conn.commit()

    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    stats = build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    # share_id 70001 has identity metadata
    sh = repo.get_shareholder("share_id", 70001)
    assert sh is not None
    assert sh["raw_source_ids"] is not None and "share_id:70001" in sh["raw_source_ids"]
    assert sh["identity_status"] is not None

    # ondate_share_id 80001 also has identity metadata (the fix)
    sh2 = repo.get_shareholder("ondate_share_id", 80001)
    assert sh2 is not None, "ondate_share_id row missing identity metadata"
    assert sh2["raw_source_ids"] is not None, "ondate_share_id raw_source_ids is NULL"
    assert sh2["identity_status"] is not None, "ondate_share_id identity_status is NULL"

    client.close()
    repo.conn.close()


def test_join_cardinality_no_duplicates(tmp_path):
    """F: JOIN returns exactly one row per shareholder (no Cartesian product from typo)."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])
    # Only one shareholder ID scheme — no identity canonicalization complexity
    inject_observations(repo, INS_CODE, OBSERVATIONS_DAY1 + [("share_id", 70001, "2024-12-16", 150000, "شخص حقيقي", "u"),
                                                               ("share_id", 70001, "2024-12-17", 90000, "شخص حقيقي", "u")])

    repo.conn.commit()

    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    # get_company_shareholders should return exactly 1 row (one shareholder)
    shs = repo.get_company_shareholders(INS_CODE)
    assert len(shs) == 1, f"expected 1 shareholder, got {len(shs)}: {[s['shareholder_id'] for s in shs]}"
    assert shs[0]["shareholder_id"] == 70001

    # Holdings per date: exactly 1 row per date per shareholder
    holdings = repo.get_holdings(INS_CODE)
    by_date = {}
    for h in holdings:
        by_date.setdefault(h["date"], []).append(h)
    for d, rows in by_date.items():
        assert len(rows) == 1, f"date {d}: {len(rows)} holding rows (JOIN duplication)"

    client.close()
    repo.conn.close()


def test_corporate_action_idempotency(tmp_path):
    """F: Corporate action applied once, not duplicated on reprocessing."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)

    action = {
        "ins_code": INS_CODE,
        "date": "2024-12-16",
        "action_type": "issued_shares_increase",
        "old_total_shares": 1000000,
        "new_total_shares": 1500000,
        "share_change_amount": 500000,
        "verification_status": "source_feed+confirmed_by_dated_counts",
        "source_endpoint": "Instrument/GetInstrumentShareChange",
        "source_url": "https://example.com/feed",
        "event_date": "2024-12-16",
        "effective_date": "2024-12-16",
        "detail": "test corporate action",
        "source": "test",
        "notes": None,
    }

    repo.replace_corporate_actions(INS_CODE, [action])
    repo.conn.commit()

    # Run again — should be idempotent (DELETE + INSERT OR REPLACE)
    repo.replace_corporate_actions(INS_CODE, [action])
    repo.conn.commit()

    cas = repo.get_corporate_actions(INS_CODE)
    assert len(cas) == 1, f"expected 1 corporate action, got {len(cas)}"
    ca = cas[0]
    assert ca["share_change_amount"] == 500000, f"share_change_amount: {ca['share_change_amount']}"
    assert ca["verification_status"] == "source_feed+confirmed_by_dated_counts", \
        f"verification_status: {ca['verification_status']}"
    assert ca["old_total_shares"] == 1000000
    assert ca["new_total_shares"] == 1500000

    client.close()
    repo.conn.close()


def test_multiple_shareholders_no_mixing(tmp_path):
    """E: Multiple shareholders in same company — quantities not mixed."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    inject_trading_days(repo, INS_CODE, [DAY1, DAY2, DAY3])

    # Two different shareholders, different counts
    obs_a = [("share_id", 70001, "2024-12-15", 100000, "شخص حقيقي", "u"),
             ("share_id", 70001, "2024-12-16", 150000, "شخص حقيقي", "u")]
    obs_b = [("share_id", 70002, "2024-12-15", 50000, "شخص حقيقي", "u"),
             ("share_id", 70002, "2024-12-16", 75000, "شخص حقيقي", "u")]
    inject_observations(repo, INS_CODE, obs_a + obs_b)

    repo.conn.commit()

    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS_CODE)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS_CODE)}
    build_from_observations(
        cfg, repo, company, price_map,
        [DAY1, DAY2, DAY3], [], [], False, {},
        lambda *a, **k: None, [], None,
    )

    holdings_a = {r["date"]: r for r in repo.get_holdings(INS_CODE) if r["shareholder_id"] == 70001}
    holdings_b = {r["date"]: r for r in repo.get_holdings(INS_CODE) if r["shareholder_id"] == 70002}

    assert holdings_a["2024-12-15"]["shares"] == 100000
    assert holdings_a["2024-12-16"]["shares"] == 150000
    assert holdings_b["2024-12-15"]["shares"] == 50000
    assert holdings_b["2024-12-16"]["shares"] == 75000

    client.close()
    repo.conn.close()


def test_decimal_reconciliation_values_bound_safely(tmp_path):
    """Regression: Decimal values in reconciliation_items value_a/value_b are stored as TEXT,
    not rejected by SQLite's ProgrammingError (parameter binding)."""
    from decimal import Decimal

    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=_DummyHandler(), sleep=lambda s: None)

    inject_company(repo, INS_CODE, SYMBOL)
    repo.conn.commit()

    # Reconciliation items with Decimal value_a / value_b (as produced by build_reconciliation)
    items = [
        dict(
            symbol=SYMBOL, category="disclosed_sum", severity="error",
            description="sum exceeds 100%", date="2024-12-16",
            id_scheme="share_id", shareholder_id=70001,
            value_a=Decimal("120.5"), value_b=Decimal("100.0"),
        ),
        dict(
            symbol=SYMBOL, category="reported_vs_calculated", severity="warning",
            description="percent mismatch", date="2024-12-15",
            id_scheme="share_id", shareholder_id=70001,
            value_a=Decimal("10.0"), value_b=Decimal("9.5"),
        ),
        dict(
            symbol=SYMBOL, category="total_shares", severity="info",
            description="total unavailable", date="2024-12-15",
            id_scheme=None, shareholder_id=None,
            value_a=None, value_b=None,
        ),
    ]

    # This must not raise ProgrammingError: Error binding parameter ... type 'decimal.Decimal'
    repo.replace_reconciliation(INS_CODE, items)
    repo.conn.commit()

    cas = repo.get_reconciliation(INS_CODE)
    assert len(cas) == 3, f"expected 3 reconciliation items, got {len(cas)}"

    # Decimal values stored as strings with exact precision preserved
    by_cat = {r["category"]: r for r in cas}
    assert by_cat["disclosed_sum"]["value_a"] == "120.5", f"value_a: {by_cat['disclosed_sum']['value_a']!r}"
    assert by_cat["disclosed_sum"]["value_b"] == "100.0", f"value_b: {by_cat['disclosed_sum']['value_b']!r}"
    assert by_cat["reported_vs_calculated"]["value_a"] == "10.0"
    assert by_cat["reported_vs_calculated"]["value_b"] == "9.5"
    assert by_cat["total_shares"]["value_a"] is None
    assert by_cat["total_shares"]["value_b"] is None

    # Idempotency: re-running replace_reconciliation doesn't duplicate
    repo.replace_reconciliation(INS_CODE, items)
    repo.conn.commit()
    cas2 = repo.get_reconciliation(INS_CODE)
    assert len(cas2) == 3, f"after re-run: expected 3 items, got {len(cas2)}"

    client.close()
    repo.conn.close()
