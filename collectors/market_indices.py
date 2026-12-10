"""Historical TSETMC market-index benchmark collection."""
from __future__ import annotations

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import TsetmcError
from providers.brsapi.parser import tsetmc_index_history, BrsApiParseError
from utils.numbers import loads_decimal

# TSETMC main index instrument codes. The historical endpoint returns daily official index levels.
INDEX_CATALOG = (
    ("32097828799138957", "TSE", "شاخص کل بورس", "broad_market"),
    ("43685683301327984", "IFB", "شاخص کل فرابورس", "broad_market"),
)


def collect_market_index_histories(client: TsetmcClient, repo: Repository, cfg: Config, issue) -> dict:
    summaries = {}
    for code, market, name, kind in INDEX_CATALOG:
        repo.upsert_market_index(code, market, name, kind, provider="tsetmc")
        url = ep.index_history(cfg, code)
        try:
            response = client.get(url, endpoint="index_history", cache="ttl", symbol=name, ins_code=code)
            if not response.found:
                repo.set_coverage(code, "index_history", "all", "not_found", 0, "HTTP 404")
                summaries[market] = {"status": "not_found", "rows": 0}
                continue
            parsed = tsetmc_index_history(loads_decimal(response.body), code)
            count = repo.upsert_market_index_history(code, parsed, url)
            status = "ok" if count else "empty"
            repo.set_coverage(code, "index_history", "all", status, count,
                              "Index/GetIndexB2History daily benchmark levels")
            summaries[market] = {"status": status, "rows": count,
                                 "first_date": parsed[0]["date"] if parsed else None,
                                 "last_date": parsed[-1]["date"] if parsed else None}
        except (TsetmcError, BrsApiParseError, ValueError) as exc:
            repo.set_coverage(code, "index_history", "all", "failed", 0, str(exc)[:300])
            issue("warning", "market_index_history_failed", f"{market}: {exc}")
            summaries[market] = {"status": "failed", "rows": 0, "error": str(exc)[:300]}
    return summaries
