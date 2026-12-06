"""BUG-012C: safe corporate-action persistence.

Old behaviour: ``finalize_actions`` and ``tools/import_workbook.py`` both
called ``replace_corporate_actions`` (DELETE the whole instrument's action
table, then INSERT the new records).  A failed feed, a failed price-
adjustment fetch, a derived recomputation from unavailable share-count
data, or a workbook import of inferred actions therefore deleted
previously stored records that were not successfully re-collected.

New behaviour: category-scoped upsert.  The schema's primary key
(ins_code, date, action_type, source_endpoint) gives each category a
distinct source_endpoint, so each category is written only when it was
successfully collected, and other categories are never touched:

* feed: Instrument/GetInstrumentShareChange, only when feed.ok
* derived: Instrument/GetInstrumentHistory, upsert-only (never deleted)
* price adjustments: ClosingPrice/GetPriceAdjustList, only when
  feed.price_adjust_ok (a new flag; previously there was none)
* inferred (workbook): "(workbook) reported percent / shares", upsert-only

A successful empty feed writes nothing instead of deleting, because
empty is not authoritative deletion (the feed is documented incomplete
for funds even when it succeeds).  A derived event genuinely
contradicted by later observed data lingers -- the same deliberate
tradeoff as the Stage 22 share-count upsert, requiring a manual
correction path.

All tests use tmp databases; finalize tests use direct FeedResult
objects, and the price-adjustment flag test uses mocked transport.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.corporate_actions import FeedResult, collect_feed, finalize_actions
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ShareChange
from tests.conftest import CISIN, INS, make_cfg
from providers.tsetmc.models import InstrumentRef

COMPANY = {"ins_code": INS, "symbol": "تست"}
FEED_EP = "Instrument/GetInstrumentShareChange"
DERIVED_EP = "Instrument/GetInstrumentHistory"
ADJ_EP = "ClosingPrice/GetPriceAdjustList"
INFERRED_EP = "(workbook) reported percent / shares"


def _action(date, action_type, old, new, endpoint, source="test"):
    return {"date": date, "event_date": date, "effective_date": date, "action_type": action_type,
            "old_total_shares": old, "new_total_shares": new, "share_change_amount": (new - old) if old and new else None,
            "ratio": None, "source": source, "source_endpoint": endpoint, "source_url": "test",
            "verification_status": "test", "detail": "test", "notes": None}


def _setup(tmp_path, seed):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN, 1_000_000), "تست", "test")
    if seed:
        repo.upsert_corporate_actions(INS, seed)
        repo.conn.commit()
    return cfg, repo


def _by_key(repo):
    return {(r["date"], r["action_type"], r["source_endpoint"]): r for r in repo.get_corporate_actions(INS)}


def _seed_all():
    return [
        _action("2019-11-05", "capital_increase", 1000, 1500, FEED_EP),
        _action("2019-11-06", "issued_shares_increase", 1500, 2000, DERIVED_EP),
        _action("2019-11-07", "price_adjustment", None, None, ADJ_EP),
        _action("2019-11-08", "issued_shares_increase", 2000, 2500, INFERRED_EP),
    ]


def test_feed_failure_preserves_previously_stored_feed_actions(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    feed = FeedResult(changes=[], ok=False, structure="failed", url="feed")
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    by = _by_key(repo)
    assert ("2019-11-05", "capital_increase", FEED_EP) in by
    assert ("2019-11-06", "issued_shares_increase", DERIVED_EP) in by
    assert ("2019-11-07", "price_adjustment", ADJ_EP) in by
    assert ("2019-11-08", "issued_shares_increase", INFERRED_EP) in by


def test_successful_feed_updates_its_own_actions_without_deleting_unrelated(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    # Same date/type as the seeded feed event, corrected totals.
    feed = FeedResult(changes=[ShareChange(dt.date(2019, 11, 5), 1000, 1800)], ok=True,
                      structure="list", url="feed", price_adjust_ok=False)
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    by = _by_key(repo)
    assert by[("2019-11-05", "capital_increase", FEED_EP)]["new_total_shares"] == 1800
    # Unrelated categories untouched, including price adjustments (not re-collected).
    assert ("2019-11-06", "issued_shares_increase", DERIVED_EP) in by
    assert ("2019-11-07", "price_adjustment", ADJ_EP) in by
    assert ("2019-11-08", "issued_shares_increase", INFERRED_EP) in by


def test_empty_successful_feed_does_not_delete_old_records(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    feed = FeedResult(changes=[], ok=True, structure="empty_list", url="feed", price_adjust_ok=False)
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    assert len(_by_key(repo)) == 4


def test_price_adjustment_failure_preserves_prior_adjustments(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    feed = FeedResult(changes=[], ok=True, structure="empty_list", url="feed",
                      adjustments=[], price_adjust_ok=False)
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    assert ("2019-11-07", "price_adjustment", ADJ_EP) in _by_key(repo)


def test_successful_price_adjustment_updates_its_own_data(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    adj = _action("2019-11-07", "price_adjustment", None, None, ADJ_EP)
    adj["ratio"] = 0.9
    feed = FeedResult(changes=[], ok=True, structure="empty_list", url="feed",
                      adjustments=[adj], price_adjust_ok=True)
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    by = _by_key(repo)
    assert float(by[("2019-11-07", "price_adjustment", ADJ_EP)]["ratio"]) == 0.9
    assert ("2019-11-05", "capital_increase", FEED_EP) in by
    assert ("2019-11-06", "issued_shares_increase", DERIVED_EP) in by


def test_derived_recomputation_with_unavailable_data_does_not_erase_derived(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    # Derived list is empty because share-count data was unavailable this
    # run (all points None); previously derived events must survive.
    feed = FeedResult(changes=[], ok=False, structure="failed", url="feed", price_adjust_ok=False)
    finalize_actions(repo, COMPANY, feed, [], lambda *a, **k: None)
    assert ("2019-11-06", "issued_shares_increase", DERIVED_EP) in _by_key(repo)


def test_valid_derived_update_corrects_its_own_event(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    derived = [_action("2019-11-06", "issued_shares_increase", 1500, 2200, DERIVED_EP)]
    feed = FeedResult(changes=[], ok=True, structure="empty_list", url="feed", price_adjust_ok=False)
    finalize_actions(repo, COMPANY, feed, derived, lambda *a, **k: None)
    by = _by_key(repo)
    assert by[("2019-11-06", "issued_shares_increase", DERIVED_EP)]["new_total_shares"] == 2200
    assert ("2019-11-05", "capital_increase", FEED_EP) in by


def test_workbook_import_upserts_inferred_without_deleting_feed_or_derived(tmp_path):
    # Workbook import persistence is the same upsert call the import tool
    # now uses; a direct replace would delete the other categories.
    cfg, repo = _setup(tmp_path, _seed_all())
    inferred = [_action("2019-11-09", "issued_shares_increase", 2500, 3000, INFERRED_EP)]
    repo.upsert_corporate_actions(INS, inferred)
    by = _by_key(repo)
    assert ("2019-11-09", "issued_shares_increase", INFERRED_EP) in by
    assert ("2019-11-05", "capital_increase", FEED_EP) in by
    assert ("2019-11-06", "issued_shares_increase", DERIVED_EP) in by
    assert ("2019-11-07", "price_adjustment", ADJ_EP) in by
    assert ("2019-11-08", "issued_shares_increase", INFERRED_EP) in by


def test_upsert_with_empty_input_is_a_noop(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    repo.upsert_corporate_actions(INS, [])
    assert len(_by_key(repo)) == 4


def test_write_failure_rolls_back_partial_upserts(tmp_path):
    cfg, repo = _setup(tmp_path, _seed_all())
    repo.conn.execute(
        "CREATE TRIGGER fail_ca BEFORE INSERT ON corporate_actions "
        "WHEN NEW.date='2019-11-09' BEGIN SELECT RAISE(ABORT, 'boom'); END")
    repo.conn.commit()
    good = _action("2019-11-08", "issued_shares_increase", 2000, 2600, INFERRED_EP)
    bad = _action("2019-11-09", "issued_shares_increase", 2600, 3000, INFERRED_EP)
    with pytest.raises(Exception):
        repo.upsert_corporate_actions(INS, [good, bad])
    by = _by_key(repo)
    # The good row's update must roll back with the failed insert.
    assert by[("2019-11-08", "issued_shares_increase", INFERRED_EP)]["new_total_shares"] == 2500
    assert ("2019-11-09", "issued_shares_increase", INFERRED_EP) not in by


def test_collect_feed_sets_price_adjust_ok_only_on_success(tmp_path):
    cfg, repo = _setup(tmp_path, [])

    def ok_handler(req):
        url = str(req.url)
        if "GetInstrumentShareChange" in url:
            return httpx.Response(200, text=json.dumps({"instrumentShareChange": []}))
        if "GetPriceAdjustList" in url:
            return httpx.Response(200, text=json.dumps({"priceAdjust": []}))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(ok_handler), sleep=lambda s: None)
    try:
        feed = collect_feed(client, repo, cfg, COMPANY, lambda *a, **k: None)
    finally:
        client.close()
    assert feed.ok is True and feed.price_adjust_ok is True

    # Fresh database in a separate directory: the first run cached the
    # price-adjustment response under this URL, so a second run against
    # the same database would return the cached 200 instead of the new 500.
    cfg, repo = _setup(tmp_path / "second", [])

    def fail_handler(req):
        url = str(req.url)
        if "GetInstrumentShareChange" in url:
            return httpx.Response(200, text=json.dumps({"instrumentShareChange": []}))
        if "GetPriceAdjustList" in url:
            return httpx.Response(500, text="boom")
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(fail_handler), sleep=lambda s: None)
    try:
        feed = collect_feed(client, repo, cfg, COMPANY, lambda *a, **k: None)
    finally:
        client.close()
    assert feed.ok is True and feed.price_adjust_ok is False
