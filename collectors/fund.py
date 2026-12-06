"""Optional fund data (Fund/GetFundInDetail): units history derived from net asset / NAV, investor counts.

The source does not link a fund's regNo to its insCode, so the regNo must be supplied
(``--fund-reg-no``).  Nothing is matched by name.  retInvNo/insInvNo equal to 0 mean
"not provided" in the recorded samples and are stored as NULL, never as a count of 0.
"""
from __future__ import annotations

from decimal import Decimal

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import TsetmcError
from utils.numbers import loads_decimal


def collect_fund(client: TsetmcClient, repo: Repository, cfg: Config, company: dict, issue) -> dict | None:
    reg = cfg.fund_reg_no or company.get("fund_reg_no")
    if not reg:
        return None
    ins = company["ins_code"]
    url = ep.fund_in_detail(cfg, reg)
    try:
        res = client.get(url, endpoint="fund_in_detail", cache="ttl", symbol=company["symbol"], ins_code=ins)
        if not res.found:
            issue("warning", "fund_detail_404", f"regNo {reg}")
            return None
        fd = parser.parse_fund_detail(loads_decimal(res.body))
    except TsetmcError as e:
        issue("warning", "fund_detail_failed", str(e))
        return None
    rows = [dict(record_date=s.record_date.isoformat(), nav_sub=s.nav_sub, nav_red=s.nav_red, nav_stat=s.nav_stat,
                 net_asset=s.net_asset,
                 units_derived=(s.net_asset / s.nav_stat).quantize(Decimal("1")) if s.net_asset and s.nav_stat else None)
            for s in fd.stats]
    # An empty stats list is ambiguous: it may mean the fund genuinely has no
    # stats, or that this response carried no usable stats (e.g. stats rows
    # without a valid recordDate, which the parser drops).  It is not an
    # authoritative "there are no stats" signal, so never let it delete the
    # rows a previous successful fetch stored.  replace_fund_stats itself
    # still clears on an explicit empty list; this guard is the collector's
    # promise never to pass it one from a fetch.
    if rows:
        repo.replace_fund_stats(ins, reg, rows, url)
    else:
        issue("warning", "fund_detail_empty_stats", f"regNo {reg}: no usable fund stats; keeping existing rows")
    repo.update_company(ins, fund_reg_no=reg, initiation_date=fd.initiation_date.isoformat() if fd.initiation_date else None)
    count = None
    if fd.retail_investors or fd.institutional_investors:
        count = (fd.retail_investors or 0) + (fd.institutional_investors or 0)
    return {"reg_no": reg, "date": fd.record_date.isoformat() if fd.record_date else None, "count": count,
            "units": fd.units, "initiation_date": fd.initiation_date}
