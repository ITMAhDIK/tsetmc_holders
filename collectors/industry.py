"""Persist authoritative TSETMC industry and sub-industry identity fields."""
from __future__ import annotations

import datetime

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ParseError, TsetmcError
from utils.numbers import loads_decimal


def parse_instrument_classification(obj: dict) -> dict:
    if not isinstance(obj, dict) or not isinstance(obj.get("instrumentIdentity"), dict):
        raise ParseError("instrument_identity: expected object 'instrumentIdentity'")
    identity = obj["instrumentIdentity"]
    sector = identity.get("sector") or {}
    sub = identity.get("subSector") or {}
    if not isinstance(sector, dict) or not isinstance(sub, dict):
        raise ParseError("instrument_identity: sector/subSector must be objects")
    return {
        "c_sec_val": str(sector.get("cSecVal")).strip() if sector.get("cSecVal") is not None else None,
        "l_sec_val": str(sector.get("lSecVal")).strip() or None if sector.get("lSecVal") is not None else None,
        "c_so_sec_val": str(sub.get("cSoSecVal")).strip() if sub.get("cSoSecVal") is not None else None,
        "l_so_sec_val": str(sub.get("lSoSecVal")).strip() or None if sub.get("lSoSecVal") is not None else None,
        "raw": identity,
    }


def collect_instrument_classification(client: TsetmcClient, repo: Repository, cfg: Config,
                                      company: dict, issue) -> dict | None:
    ins, symbol = company["ins_code"], company["symbol"]
    url = ep.instrument_identity(cfg, ins)
    try:
        response = client.get(url, endpoint="instrument_identity", cache="ttl",
                              symbol=symbol, ins_code=ins)
        if not response.found:
            repo.set_coverage(ins, "instrument_identity", "classification", "not_found", 0, "HTTP 404")
            return None
        row = parse_instrument_classification(loads_decimal(response.body))
    except ParseError as exc:
        repo.set_coverage(ins, "instrument_identity", "classification", "unparseable", 0, str(exc)[:200])
        issue("warning", "instrument_classification_unparseable", str(exc))
        return None
    except TsetmcError as exc:
        repo.set_coverage(ins, "instrument_identity", "classification", "failed", 0, str(exc)[:200])
        issue("warning", "instrument_classification_failed", str(exc))
        return None
    row.update(source_endpoint="Instrument/GetInstrumentIdentity", source_url=url)
    repo.upsert_instrument_classification(ins, row)
    # Current identity data is an observation, NOT proof of historical effective dates.
    repo.append_classification_observation(ins, {
        "observed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "effective_from": None,
        "effective_to": None,
        "sector_code": row.get("c_sec_val"),
        "sector_name": row.get("l_sec_val"),
        "subsector_code": row.get("c_so_sec_val"),
        "subsector_name": row.get("l_so_sec_val"),
        "membership_basis": "first_observed",
        "quality_status": "current_identity_observation",
        "source_endpoint": row["source_endpoint"],
        "source_url": url,
        "raw": row.get("raw"),
    })
    present = bool(row["c_sec_val"] or row["c_so_sec_val"])
    repo.set_coverage(ins, "instrument_identity", "classification", "ok" if present else "empty",
                      1 if present else 0, "industry/sub-industry fields parsed")
    return row
