"""Regression tests for BUG-004: ambiguous normalized symbol resolution.

Before this fix, ``Repository.find_company_by_symbol`` used ``fetchone()``
on ``symbol_normalized``, a non-unique index (the companies table's primary
key is ``ins_code`` only).  The cached path in ``resolve_symbol`` returned
that arbitrary first row with no ambiguity check, while the live-search path
already raised ``AmbiguousSymbol`` for several distinct instruments.  The
fix makes the repository lookup itself raise ``AmbiguousSymbol`` when
several distinct ``ins_code`` values share one normalized symbol, so the
cached, uncached, force-refresh, export-only, and pipeline paths all see
the same behaviour, and no path can silently pick a company.

All companies here are synthetic, all databases are in-memory or tmp_path,
and no live API is called: every cached-path lookup below passes a client
that would fail loudly if it were ever used, and the one live-path test
uses an ``httpx.MockTransport``.
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from collectors.companies import AmbiguousSymbol, resolve_symbol
from collectors.pipeline import Pipeline
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from tests.conftest import make_cfg
from utils.text import normalize_fa

# Two distinct raw symbols that normalize to the same value: Persian
# "ملی" vs the same word written with the Arabic yeh.  normalize_fa maps
# Arabic ي -> Persian ی, so both become "ملی", but they are different
# stored symbols belonging to different companies.
SYM_A, SYM_B = "ملی", "ملي"
INS_A, INS_B = "11111111111111111", "22222222222222222"
NAME_A, NAME_B = "شرکت الف", "شرکت ب"


def _repo():
    return Repository(connect(":memory:"))


def _seed(repo, *companies):
    for ins, sym, name in companies:
        repo.upsert_company(InstrumentRef(ins, sym, name), normalize_fa(sym), "test://identity")


def _norm():
    norm = normalize_fa(SYM_A)
    assert normalize_fa(SYM_B) == norm and SYM_A != SYM_B
    return norm


# ------------------------------------------------------------ 1. unique, uncached (repository)
def test_unique_symbol_resolves_on_repository_path():
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A))
    found = repo.find_company_by_symbol(_norm())
    assert found is not None and found["ins_code"] == INS_A and found["symbol"] == SYM_A
    assert [c["ins_code"] for c in repo.find_companies_by_symbol(_norm())] == [INS_A]
    assert repo.find_company_by_symbol("no-such-symbol") is None


# ------------------------------------------------------------ 2. unique, cached (resolve_symbol)
def test_unique_symbol_resolves_on_cached_path_without_network(tmp_path):
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A))
    cfg = make_cfg(tmp_path)
    # The client is deliberately unusable: a cached hit must never call it.
    assert resolve_symbol(None, repo, cfg, SYM_A)["ins_code"] == INS_A
    # The Arabic spelling of the same symbol resolves to the same company.
    assert resolve_symbol(None, repo, cfg, SYM_B)["ins_code"] == INS_A


# ------------------------------------------------------------ 3. ambiguous, uncached (repository)
def test_two_companies_with_same_normalized_symbol_raise_on_repository_path():
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A), (INS_B, SYM_B, NAME_B))
    with pytest.raises(AmbiguousSymbol) as exc:
        repo.find_company_by_symbol(_norm())
    # The error names both candidates, so it cannot be mistaken for a lookup miss.
    assert INS_A in str(exc.value) and INS_B in str(exc.value)
    # The list form still exposes both rows, in deterministic ins_code order,
    # for callers that need to report them -- it never selects one.
    assert [c["ins_code"] for c in repo.find_companies_by_symbol(_norm())] == [INS_A, INS_B]


# ------------------------------------------------------------ 4+5. ambiguous, cached; no bypass
def test_ambiguity_is_detected_on_cached_path_and_cannot_be_bypassed(tmp_path):
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A), (INS_B, SYM_B, NAME_B))
    cfg = make_cfg(tmp_path)
    # Cached path (force_refresh off): the previously cached company must
    # not be returned just because it happens to be in the database.
    with pytest.raises(AmbiguousSymbol):
        resolve_symbol(None, repo, cfg, SYM_A)
    # Repeated lookups still raise: there is no in-memory cache entry that
    # could make a later lookup succeed, and the database is unchanged.
    with pytest.raises(AmbiguousSymbol):
        resolve_symbol(None, repo, cfg, SYM_B)
    assert [c["ins_code"] for c in repo.find_companies_by_symbol(_norm())] == [INS_A, INS_B]
    # force_refresh must not bypass the check by going to the live path.
    cfg.force_refresh = True
    with pytest.raises(AmbiguousSymbol):
        resolve_symbol(None, repo, cfg, SYM_A)


def test_live_search_ambiguity_still_raises_when_database_is_empty(tmp_path):
    """The pre-existing live path: two exact live matches, no cached rows."""
    repo = _repo()
    cfg = make_cfg(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if "GetInstrumentSearch" in request.url.path:
            return httpx.Response(200, text=json.dumps({"instrumentSearch": [
                {"insCode": INS_A, "lVal18AFC": SYM_A, "lVal30": NAME_A},
                {"insCode": INS_B, "lVal18AFC": SYM_A, "lVal30": NAME_B}]}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(AmbiguousSymbol) as exc:
        resolve_symbol(client, repo, cfg, SYM_A)
    assert INS_A in str(exc.value) and INS_B in str(exc.value)
    client.close()


# ------------------------------------------------------------ 6. genuine unique identifier
def test_explicit_ins_code_still_selects_the_intended_company(tmp_path):
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A), (INS_B, SYM_B, NAME_B))
    cfg = make_cfg(tmp_path)
    # An insCode is a primary-key lookup, not a symbol lookup: it is unique
    # even when the symbol is ambiguous, so it must keep working for both.
    assert resolve_symbol(None, repo, cfg, INS_A)["ins_code"] == INS_A
    assert resolve_symbol(None, repo, cfg, INS_B)["ins_code"] == INS_B
    assert repo.get_company(INS_B)["symbol"] == SYM_B


# ------------------------------------------------------------ 7. pipeline cannot silently route data
def test_pipeline_fails_without_associating_data_with_an_arbitrary_company(tmp_path):
    repo = _repo()
    _seed(repo, (INS_A, SYM_A, NAME_A), (INS_B, SYM_B, NAME_B))
    # A pre-existing issue for company A proves the run stopped before
    # clear_run_artifacts (which runs after resolution) could wipe anything.
    repo.add_issue(ins_code=INS_A, symbol=SYM_A, severity="warning", code="pre_existing",
                   message="must survive")
    cfg = make_cfg(tmp_path)
    result = Pipeline(cfg, repo, None).process(SYM_A)
    assert result.status == "failed"
    assert "AmbiguousSymbol" in result.error
    assert result.ins_code is None
    for ins in (INS_A, INS_B):
        assert repo.get_observations(ins) == []
        assert repo.get_holdings(ins) == []
        assert repo.get_progress(ins) is None
    assert any(i["code"] == "pre_existing" for i in repo.get_issues(INS_A))


# ------------------------------------------------------------ main.py export-only branch
def test_export_only_reports_ambiguity_instead_of_exporting(tmp_path, monkeypatch):
    """main() is invoked in-process with logging stubbed out, so it cannot
    write the project's pipeline.log; the database and output dir are tmp."""
    import main as main_mod

    db_path = tmp_path / "t.sqlite"
    repo = Repository(connect(db_path))
    _seed(repo, (INS_A, SYM_A, NAME_A), (INS_B, SYM_B, NAME_B))
    repo.conn.close()
    monkeypatch.setattr(main_mod, "setup_logging", lambda *a, **k: logging.getLogger("test-export"))
    out_dir = tmp_path / "xl"
    rc = main_mod.main(["--symbol", SYM_A, "--export-only", "--db", str(db_path),
                        "--output-dir", str(out_dir)])
    assert rc == 1
    assert not list(out_dir.glob("*.xlsx")) if out_dir.exists() else True
    # Both companies are still there, untouched by the failed export.
    repo2 = Repository(connect(db_path))
    assert [c["ins_code"] for c in repo2.find_companies_by_symbol(_norm())] == [INS_A, INS_B]
    repo2.conn.close()
