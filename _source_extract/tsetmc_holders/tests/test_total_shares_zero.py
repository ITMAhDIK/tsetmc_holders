"""Regression tests for BUG-005: a placeholder zero must not overwrite a
valid stored current total.

Data contract established from the current code (see the trace in the
BUG-005 report):

* ``GetInstrumentIdentity.zTitad`` is always 0.0 in the recorded samples
  (``collectors/total_shares.py`` module docstring) -- it is a placeholder,
  not a real share count.  A listed instrument or ETF cannot have zero
  shares/units outstanding.
* ``parse_instrument_info`` and ``parse_instrument_history`` already map
  zero to ``None`` (``zt if zt else None``; the ``InstrumentInfo`` model
  comments say "None when 0/absent"), ``resolve_symbol`` treats a zero
  identity total as absent (``ident.total_shares or ref.total_shares``),
  and ``ownership_percent`` treats zero as unavailable (``not total``).
* The leak was that ``parse_identity`` / ``parse_search`` carry the raw
  ``to_int_exact(zTitad)`` value, so 0.0 became the integer 0, and
  ``upsert_company``'s ``COALESCE(excluded.total_shares_current, ...)``
  only guards ``NULL`` -- so that 0 overwrote a previously valid positive
  total.  There is no supported case in which zero is a legitimate
  ``total_shares_current``; the correct stored value for it is "absent"
  (``NULL``), never 0.

All databases here are in-memory or tmp_path, all companies synthetic,
and no live API is called: the collector-level tests use an
``httpx.MockTransport``.
"""
from __future__ import annotations

import httpx
import pytest

from collectors.total_shares import collect_instrument_info
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from tests.conftest import make_cfg
from utils.numbers import loads_decimal

INS = "12345678901234567"
POSITIVE = 2_500_000
NEW_TOTAL = 3_000_000


def _repo():
    return Repository(connect(":memory:"))


def _seed(repo, total):
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001"), "تست", "test://id")
    if total is not None:
        repo.update_company(INS, total_shares_current=total, total_shares_source="seed")


def _total(repo):
    return repo.get_company(INS)["total_shares_current"]


# ------------------------------------------------------- 1. placeholder zero keeps a positive total
def test_upsert_with_zero_preserves_existing_positive_total():
    repo = _repo()
    _seed(repo, POSITIVE)
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", 0), "تست", "test://id")
    assert _total(repo) == POSITIVE


# ------------------------------------------------------- 2. None keeps a positive total (already guarded by COALESCE)
def test_upsert_with_none_preserves_existing_positive_total():
    repo = _repo()
    _seed(repo, POSITIVE)
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", None), "تست", "test://id")
    assert _total(repo) == POSITIVE


# ------------------------------------------------------- 3+4. positive updates, and populates an empty record
def test_upsert_with_positive_updates_and_populates():
    repo = _repo()
    _seed(repo, POSITIVE)
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", NEW_TOTAL), "تست", "test://id")
    assert _total(repo) == NEW_TOTAL
    repo2 = _repo()
    repo2.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", None), "تست", "test://id")
    assert _total(repo2) is None
    repo2.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", POSITIVE), "تست", "test://id")
    assert _total(repo2) == POSITIVE


# ------------------------------------------------------- 5. zero is absent, never a legitimate stored total
def test_zero_is_stored_as_absent_not_as_zero():
    repo = _repo()
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", 0), "تست", "test://id")
    assert _total(repo) is None
    # And a zero upsert on an empty record does not create a zero total.
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001", 0), "تست", "test://id")
    assert _total(repo) is None


# ------------------------------------------------------- 6. parser output and repository behaviour agree about zero
def test_parser_and_repository_agree_that_zero_means_absent():
    # parse_instrument_info / parse_instrument_history already map 0 -> None.
    info = parser.parse_instrument_info(loads_decimal(
        '{"instrumentInfo": {"insCode": "%s", "lVal18AFC": "تست", "zTitad": 0.0}}' % INS))
    assert info.issued_shares is None and info.etf_issued_units is None
    hist = parser.parse_instrument_history(loads_decimal(
        '{"instrumentHistory": {"cIsin": "IRO1TEST0001", "zTitad": 0.0}}'))
    assert hist.issued_shares is None
    # parse_identity / parse_search do NOT map 0 -> None (raw to_int_exact):
    # that raw 0 is exactly what used to leak into the database.  The
    # repository must therefore neutralise it, so the end-to-end result
    # agrees with the other parsers.
    ident = parser.parse_identity(loads_decimal(
        '{"instrumentIdentity": {"insCode": "%s", "lVal18AFC": "تست", "zTitad": 0.0}}' % INS))
    assert ident.total_shares == 0
    repo = _repo()
    _seed(repo, POSITIVE)
    repo.upsert_company(ident, "تست", "test://id")
    assert _total(repo) == POSITIVE


# ------------------------------------------------------- collector-level: update path
def _info_client(cfg, repo, ztitad, etf_units=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if "GetInstrumentInfo" in request.url.path:
            body = {"instrumentInfo": {"insCode": INS, "lVal18AFC": "تست", "lVal30": "شرکت تست",
                                       "cIsin": "IRO1TEST0001", "zTitad": ztitad,
                                       "etfIssuedUnit": etf_units, "etfUnitDeven": 20191117}}
            import json
            return httpx.Response(200, text=json.dumps(body, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_collect_instrument_info_with_zero_preserves_existing_positive_total(tmp_path):
    repo = _repo()
    _seed(repo, POSITIVE)
    cfg = make_cfg(tmp_path)
    client = _info_client(cfg, repo, 0.0, None)
    issues = []
    result = collect_instrument_info(client, repo, cfg, repo.get_company(INS),
                                     lambda sev, code, msg="": issues.append((sev, code)))
    assert result["total"] is None
    assert _total(repo) == POSITIVE
    assert repo.get_company(INS)["total_shares_source"] == "seed"
    client.close()


def test_collect_instrument_info_with_positive_still_updates(tmp_path):
    repo = _repo()
    _seed(repo, POSITIVE)
    cfg = make_cfg(tmp_path)
    client = _info_client(cfg, repo, 0.0, float(NEW_TOTAL))
    result = collect_instrument_info(client, repo, cfg, repo.get_company(INS),
                                     lambda sev, code, msg="": None)
    assert result["total"] == NEW_TOTAL
    assert _total(repo) == NEW_TOTAL
    client.close()
