"""Regression tests built from REAL observations of the instrument that exposed the defects
(زرگر / insCode 16817885126368964).  No fabricated shareholder data."""
import json
from collections import defaultdict
from pathlib import Path

import pytest

from services.xref import STATUS_INFERRED, STATUS_UNLINKED, Canonicalizer, build_xref
from services.identity import SCHEME_ONDATE, SCHEME_SHARE

FX = json.loads((Path(__file__).parent / "fixtures" / "zargar_real_observations.json").read_text(encoding="utf-8"))
NAMES = FX["names"]


def observations():
    out = []
    for kind, sid, day, shares, pct in FX["obs"]:
        hist = kind == "h"
        out.append(dict(endpoint="shareholder_history" if hist else "shareholders_on_date",
                        id_scheme=SCHEME_SHARE if hist else SCHEME_ONDATE, source_id=sid, row_date=day, shares=shares,
                        percent=pct, name=None if hist else NAMES[str(sid)]))
    return out


@pytest.fixture(scope="module")
def xref():
    names = {(SCHEME_SHARE, int(k)): v for k, v in NAMES.items()}
    rows, findings = build_xref(observations(), names)
    return rows, findings


def test_original_defect_was_161_ids_for_67_holders(xref):
    rows, findings = xref
    canon = Canonicalizer(rows)
    ids = {(o["id_scheme"], o["source_id"]) for o in observations()}
    assert len(ids) == 161                                        # what the old workbook listed as "shareholders"
    canonical = {canon.canonical(*k)[:2] for k in ids}
    assert len(canonical) == 67                                   # distinct identities after the cross-reference
    assert findings == []                                          # no contradiction / ambiguity in the real data


def test_links_are_exact_evidence_not_name_similarity(xref):
    rows, _ = xref
    linked = [r for r in rows if r["status"] == STATUS_INFERRED]
    assert len(linked) == 94 and sum(1 for r in rows if r["status"] == STATUS_UNLINKED) == 52
    obs = observations()
    stable = {(o["source_id"], o["row_date"]): o["shares"] for o in obs if o["endpoint"] == "shareholder_history"}
    by_rec = defaultdict(list)
    for o in obs:
        if o["endpoint"] == "shareholders_on_date":
            by_rec[o["source_id"]].append(o)
    for r in linked:
        matches = [o for o in by_rec[r["source_id"]] if stable.get((r["canonical_id"], o["row_date"])) == o["shares"]]
        assert matches, "every link must rest on at least one exact (date, shares) equality"
        assert r["evidence_count"] == len(matches)
        for o in by_rec[r["source_id"]]:                          # and never on a contradiction
            if (r["canonical_id"], o["row_date"]) in stable:
                assert stable[(r["canonical_id"], o["row_date"])] == o["shares"]


def test_disclosed_percent_never_exceeds_100_after_cross_reference(xref):
    """The old workbook summed 150-198% because one holder appeared under two ids."""
    rows, _ = xref
    canon = Canonicalizer(rows)
    best = {}
    for o in observations():
        key = (canon.canonical(o["id_scheme"], o["source_id"])[:2], o["row_date"])
        best.setdefault(key, o["percent"])
    by_date = defaultdict(float)
    for (ident, day), pct in best.items():
        by_date[day] += pct
    assert max(by_date.values()) <= 100.0 + 1e-9
    # and without the cross-reference the same data double-counts (the defect)
    raw = defaultdict(float)
    for o in observations():
        raw[o["row_date"]] += o["percent"]
    assert max(raw.values()) > 140.0


def test_same_holder_has_one_identity_across_changing_record_ids(xref):
    rows, _ = xref
    canon = Canonicalizer(rows)
    etf = [k for k, v in NAMES.items() if "ETF" in v and int(k) in {937088}]
    assert etf
    recs = [r for r in rows if r["canonical_id"] == 937088 and r["status"] == STATUS_INFERRED]
    assert len(recs) >= 5                                           # many record ids -> one holder
    assert len({canon.canonical(r["source_scheme"], r["source_id"])[:2] for r in recs}) == 1


def test_implied_totals_show_unit_issuance_the_feed_did_not_report():
    """Reported shares/percent imply the issued units changed 500M -> 1B -> 3B -> 4.5B."""
    from statistics import median
    by = defaultdict(list)
    for kind, sid, day, shares, pct in FX["obs"]:
        if pct and pct >= 1.0:
            by[day].append(shares / pct * 100)
    imp = {d: median(v) for d, v in by.items() if len(v) >= 2}
    assert abs(imp["2025-08-31"] - 500e6) / 500e6 < 0.001 if "2025-08-31" in imp else abs(imp["2025-09-02"] - 500e6) / 500e6 < 0.001
    assert abs(imp["2025-09-03"] - 1e9) / 1e9 < 0.001
    assert abs(imp["2025-12-02"] - 3e9) / 3e9 < 0.001
    assert abs(imp["2026-07-15"] - 4.5e9) / 4.5e9 < 0.001
