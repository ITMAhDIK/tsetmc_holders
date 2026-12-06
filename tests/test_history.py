import datetime as dt
from decimal import Decimal

from config import Config
from services.history import (BuildContext, CorpAction, Observation, build_holder_rows,
                              compute_removed_markers, dedupe_observations, derive_corporate_actions)
from services.reconciliation import (TotalShares, check_implied_total_shares, check_percent_range,
                                     check_percent_sum, ownership_percent)
from providers.tsetmc.models import ShareChange

D = dt.date


def issues_collector():
    out = []

    def f(sev, code, msg="", **kw):
        out.append((sev, code, msg, kw))
    f.items = out
    return f


def obs(day, shares, source="api_history", url="u", percent=None):
    return Observation(day, shares, source, "ep", url, "2020-01-01T00:00:00Z", percent)


def make_ctx(days, prices, actions=(), changes=(), cfg=None, current_total=None):
    cfg = cfg or Config()
    changes = list(changes)
    if not changes and current_total:
        changes = [ShareChange(D(1990, 1, 1), current_total, current_total)]   # constant-count feed for these unit tests
    price_map = {d.isoformat(): {"is_trading_day": 1, "p_closing": p, "p_last": p} for d, p in zip(days, prices)}
    return BuildContext("1", "SYM", cfg, price_map, list(days), list(actions),
                        TotalShares(list(changes), current_total), "2020-01-01T00:00:00Z")


DAYS = [D(2019, 11, 5), D(2019, 11, 6), D(2019, 11, 7), D(2019, 11, 10)]


def test_user_example_new_then_unchanged():
    ctx = make_ctx(DAYS[:2], [245, 250], current_total=1_000_000)
    rows = build_holder_rows(ctx, "holder_id", 27549509, [obs(DAYS[0], 140000), obs(DAYS[1], 140000)], [], issues_collector())
    r1, r2 = rows
    assert (r1["date"], r1["jalali_date"]) == ("2019-11-05", "1398/08/14")
    assert r1["change_type"] == "new" and r1["previous_shares"] is None and r1["shares_change"] is None
    assert r1["price"] == 245 and r1["market_value"] == 34_300_000
    assert r2["jalali_date"] == "1398/08/15"
    assert r2["shares"] == 140000 and r2["previous_shares"] == 140000
    assert r2["shares_change"] == 0 and r2["shares_change_percent"] == 0
    assert r2["change_type"] == "unchanged" and r2["price"] == 250 and r2["market_value"] == 35_000_000


def test_increase_decrease_and_percent():
    ctx = make_ctx(DAYS, [10, 10, 10, 10])
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100), obs(DAYS[1], 150), obs(DAYS[2], 75), obs(DAYS[3], 75)], [], issues_collector())
    assert [r["change_type"] for r in rows] == ["new", "increase", "decrease", "unchanged"]
    assert rows[1]["shares_change"] == 50 and rows[1]["shares_change_percent"] == Decimal(50)
    assert rows[2]["shares_change"] == -75 and rows[2]["shares_change_percent"] == Decimal(-50)


def test_previous_zero_gives_null_percent_without_crash():
    ctx = make_ctx(DAYS[:2], [10, 10])
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 0), obs(DAYS[1], 50)], [], issues_collector())
    assert rows[1]["shares_change"] == 50 and rows[1]["shares_change_percent"] is None
    assert "source_reports_zero_shares" in rows[0]["anomaly_flags"]


def test_dates_are_sorted_even_if_input_is_not():
    ctx = make_ctx(DAYS, [1, 2, 3, 4])
    unsorted = [obs(DAYS[2], 30), obs(DAYS[0], 10), obs(DAYS[1], 20)]
    deduped = dedupe_observations(unsorted, issues_collector())
    rows = build_holder_rows(ctx, "holder_id", 1, deduped, [], issues_collector())
    assert [r["date"] for r in rows] == sorted(r["date"] for r in rows)
    assert rows[1]["previous_shares"] == 10 and rows[2]["previous_shares"] == 20


def test_missing_is_not_zero_removed_row():
    ctx = make_ctx(DAYS, [10, 10, 10, 10])
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100), obs(DAYS[1], 100)], [(DAYS[2], DAYS[1])], issues_collector())
    removed = rows[-1]
    assert removed["change_type"] == "unknown" and removed["change_calculation_status"] == "not_disclosed_on_date" and removed["date"] == "2019-11-07"
    assert removed["shares"] is None and removed["shares_change"] is None and removed["market_value"] is None
    assert removed["data_available"] == 0 and "NOT zero" in removed["note"]
    assert removed["previous_shares"] == 100


def test_reappearance_after_removal_is_new_with_unknown_previous():
    ctx = make_ctx(DAYS, [10] * 4)
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100), obs(DAYS[3], 120)], [(DAYS[1], DAYS[0])], issues_collector())
    assert [r["change_type"] for r in rows] == ["new", "unknown", "new"]
    assert rows[2]["previous_shares"] is None and rows[2]["shares_change"] is None
    assert "not zero" in rows[2]["note"]


def test_compute_removed_markers_needs_absence_and_no_other_observation():
    a, b, c = D(2020, 1, 1), D(2020, 1, 2), D(2020, 1, 3)
    presence = {a: {"X", "Y"}, b: {"Y"}, c: {"Y"}}
    obs_dates = {"X": {a}, "Y": {a, b, c}}
    assert compute_removed_markers(presence, obs_dates, [a, b, c]) == {"X": [(b, a)]}
    obs_dates["X"] = {a, b}                       # another source has data on b -> not removed
    assert compute_removed_markers(presence, obs_dates, [a, b, c]) == {}


def test_corporate_action_flagged_not_treated_as_trade():
    days = [D(2019, 11, 11), D(2019, 11, 13)]
    changes = [ShareChange(D(2019, 11, 12), 1_000_000, 2_500_000)]
    actions = derive_corporate_actions(changes)
    assert actions[0].action_type == "capital_increase" and actions[0].ratio == Decimal("2.5")
    ctx = make_ctx(days, [258, 262], actions, changes)
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(days[0], 150000, percent=Decimal(15)), obs(days[1], 375000, percent=Decimal(15))], [], issues_collector())
    r = rows[1]
    assert r["corporate_action"] == "capital_increase" and r["corporate_action_date"] == "2019-11-12"
    assert r["corporate_action_ratio"] == Decimal("2.5")
    assert r["change_type"] == "increase" and r["shares_change"] == 225000      # change kept as observed
    assert "do not read as a trade" in r["note"]
    assert r["total_company_shares"] == 2_500_000 and r["ownership_percent_calc"] == Decimal(15) and r["ownership_diff"] == 0
    assert rows[0]["total_company_shares"] == 1_000_000


def test_user_capital_increase_example_100k_to_250k():
    d0, d1 = D(2025, 6, 28), D(2025, 6, 30)
    actions = [CorpAction(D(2025, 6, 29), "capital_increase", 1000, 2500, Decimal("2.5"))]
    ctx = make_ctx([d0, d1], [10, 10], actions)
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(d0, 100_000), obs(d1, 250_000)], [], issues_collector())
    assert rows[1]["corporate_action"] == "capital_increase"


def test_suspicious_jump_without_corporate_action_is_flagged():
    ctx = make_ctx(DAYS[:2], [10, 10])
    f = issues_collector()
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100), obs(DAYS[1], 1000)], [], f)
    assert rows[1]["anomaly_flags"] == "suspicious_jump"
    assert any(i[1] == "suspicious_jump" for i in f.items)


def test_gap_of_trading_days_is_reported_not_filled():
    ctx = make_ctx(DAYS, [10] * 4)
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100), obs(DAYS[3], 110)], [], issues_collector())
    assert rows[1]["gap_trading_days"] == 2 and "without an observation" in rows[1]["note"]
    assert len(rows) == 2                                   # nothing interpolated


def test_no_price_means_null_value_not_zero():
    cfg = Config()
    ctx = BuildContext("1", "S", cfg, {}, [DAYS[0]], [], TotalShares([], None), "t")
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(DAYS[0], 100)], [], issues_collector())
    assert rows[0]["price"] is None and rows[0]["market_value"] is None and "no price record" in rows[0]["note"]


def test_price_field_is_configurable():
    days = DAYS[:1]
    price_map = {days[0].isoformat(): {"is_trading_day": 1, "p_closing": 100, "p_last": 90}}
    for field, expected in (("pClosing", 100), ("pDrCotVal", 90)):
        ctx = BuildContext("1", "S", Config(price_field=field), price_map, days, [], TotalShares([], None), "t")
        r = build_holder_rows(ctx, "holder_id", 1, [obs(days[0], 10)], [], issues_collector())[0]
        assert r["price"] == expected and r["market_value"] == 10 * expected and r["price_field"] == field


def test_from_to_filter_keeps_previous_context():
    ctx = make_ctx(DAYS, [1, 2, 3, 4], cfg=Config(from_date=DAYS[2]))
    rows = build_holder_rows(ctx, "holder_id", 1, [obs(d, 10 * (i + 1)) for i, d in enumerate(DAYS)], [], issues_collector())
    assert [r["date"] for r in rows] == ["2019-11-07", "2019-11-10"]
    assert rows[0]["previous_shares"] == 20 and rows[0]["change_type"] == "increase"


def test_duplicate_detection():
    f = issues_collector()
    out = dedupe_observations([obs(DAYS[0], 100, url="same"), obs(DAYS[0], 100, url="same"), obs(DAYS[1], 5)], f)
    assert len(out) == 2 and any(i[1] == "duplicate_record" for i in f.items)
    f2 = issues_collector()
    out2 = dedupe_observations([obs(DAYS[0], 100, url="a"), obs(DAYS[0], 101, url="b")], f2)
    assert len(out2) == 1 and any(i[1] == "duplicate_conflict" for i in f2.items)
    # overlapping snapshot responses repeating the same fact are merged silently
    f3 = issues_collector()
    dedupe_observations([obs(DAYS[0], 100, "snapshot", "u1"), obs(DAYS[0], 100, "snapshot", "u2")], f3)
    assert f3.items == []


def test_source_priority_and_conflict():
    f = issues_collector()
    out = dedupe_observations([obs(DAYS[0], 100, "snapshot"), obs(DAYS[0], 90, "api_history")], f)
    assert out[0].shares == 90 and out[0].source == "api_history" and out[0].alt_sources == ("snapshot",)
    assert any(i[1] == "source_conflict" for i in f.items)


# ------------------------------------------------------------------- reconciliation
def test_total_shares_timeline_and_ownership():
    ts = TotalShares([ShareChange(D(2020, 1, 10), 1000, 2500)], 2500)
    assert ts.on(D(2020, 1, 9)) == (1000, "share_change_events")
    assert ts.on(D(2020, 1, 10)) == (2500, "share_change_events")
    # today's count is NEVER silently used for history (it may predate later capital events)
    assert TotalShares([], 777).on(D(2020, 1, 1)) == (None, "unavailable")
    assert TotalShares([], 777, feed_ok=False).on(D(2020, 1, 1)) == (None, "unavailable")
    pts = {D(2020, 1, 1): (1000, "dated_instrument_history"), D(2020, 1, 2): (None, "unavailable")}
    assert TotalShares([], 777, points=pts).on(D(2020, 1, 1)) == (1000, "dated_instrument_history")
    assert TotalShares([], 777, points=pts).on(D(2020, 1, 3)) == (None, "unavailable")
    assert ownership_percent(250, 1000) == Decimal(25)
    assert ownership_percent(250, None) is None and ownership_percent(None, 100) is None


def test_percent_checks():
    f = issues_collector()
    check_percent_range([{"date": "2020-01-01", "ownership_percent": Decimal("120")}], f)
    assert f.items[0][1] == "impossible_ownership_percent"
    f = issues_collector()
    check_percent_sum([{"date": "d", "ownership_percent": Decimal(60)}, {"date": "d", "ownership_percent": Decimal(55)}], f)
    assert f.items[0][1] == "ownership_sum_exceeds_100"


def test_unexplained_total_shares_change_detected():
    rows = [{"date": "2020-01-01", "shares": 100, "ownership_percent": Decimal(10)},
            {"date": "2020-01-02", "shares": 250, "ownership_percent": Decimal(10)}]
    f = issues_collector()
    check_implied_total_shares(rows, [], f)
    assert f.items and f.items[0][1] == "unexplained_total_shares_change"
    f = issues_collector()
    check_implied_total_shares(rows, [ShareChange(D(2020, 1, 2), 1000, 2500)], f)
    assert f.items == []
