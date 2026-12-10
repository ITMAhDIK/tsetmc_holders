"""Per-symbol atomic Excel export: process_all callback + os.replace writes.

All tests are offline, use tmp_path directories and synthetic fixtures,
and never touch the production database, the production output
directory, or any network service.  The pipeline tests (1-6, 10) use a
stubbed Pipeline whose ``process`` is replaced by a fake, so no
collection code runs at all; the workbook tests (7-9, 11, 12) use the
existing fake-TSETMC ``env`` fixture to populate one synthetic company
and then exercise only ``export_symbol``.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import collectors.pipeline as pipeline_mod
from collectors.pipeline import Pipeline, SymbolResult
from database.repository import Repository
from database.sqlite import connect
from exporters import excel as excel_mod
from exporters.excel import (
    ACTION_COLUMNS,
    COMPANY_COLUMNS,
    ERROR_COLUMNS,
    GAP_COLUMNS,
    HOLDING_COLUMNS,
    RECON_COLUMNS,
    SHAREHOLDER_COLUMNS,
    export_symbol,
    safe_filename,
)
from providers.tsetmc.models import InstrumentRef
from tests.conftest import INS, make_cfg


# --------------------------------------------------------------------- helpers
class _StubCfg:
    force_refresh = False

    def params_hash(self):
        return "hash"


class _StubRepo:
    """Only get_progress is used by process_all's skip branch."""

    def __init__(self, completed_ins=()):
        self.completed_ins = set(completed_ins)

    def get_progress(self, ins_code):
        if ins_code in self.completed_ins:
            return {"status": "completed", "params_hash": "hash"}
        return None


def _fake_pipeline(monkeypatch, results_by_ins, completed_ins=()):
    """A Pipeline whose process() returns canned results in call order."""
    pipe = Pipeline.__new__(Pipeline)
    pipe.cfg = _StubCfg()
    pipe.repo = _StubRepo(completed_ins)
    pipe.client = object()
    import logging

    pipe.log = logging.getLogger("test-per-symbol-export")
    calls = []

    def fake_process(ins_code):
        calls.append(ins_code)
        return results_by_ins[ins_code]

    monkeypatch.setattr(pipe, "process", fake_process)
    return pipe, calls


def _refs(monkeypatch, pairs):
    monkeypatch.setattr(
        pipeline_mod,
        "list_all_instruments",
        lambda client, cfg: [InstrumentRef(ins, sym, None) for ins, sym in pairs],
    )


def _company_for(env):
    cfg, repo, client, fake = env
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "completed", res.error
    return cfg, repo, repo.get_company(INS)


# ------------------------------------------------------- Tests 1-6, 10: callback
def test_1_export_callback_runs_before_next_symbol_starts(monkeypatch):
    events = []
    pipe, _ = _fake_pipeline(
        monkeypatch,
        {"111": SymbolResult("A", "111", "completed"), "222": SymbolResult("B", "222", "completed")},
    )
    _refs(monkeypatch, [("111", "A"), ("222", "B")])

    def fake_process_with_events(ins_code):
        events.append(("process", ins_code))
        return {"111": SymbolResult("A", "111", "completed"),
                "222": SymbolResult("B", "222", "completed")}[ins_code]

    monkeypatch.setattr(pipe, "process", fake_process_with_events)
    pipe.process_all(on_complete=lambda r: events.append(("export", r.ins_code)))
    assert events == [("process", "111"), ("export", "111"), ("process", "222"), ("export", "222")]


def test_2_no_callback_preserves_existing_behavior(monkeypatch):
    pipe, calls = _fake_pipeline(
        monkeypatch,
        {"111": SymbolResult("A", "111", "completed"), "222": SymbolResult("B", "222", "failed", error="boom")},
    )
    _refs(monkeypatch, [("111", "A"), ("222", "B")])
    results = pipe.process_all()
    assert [(r.symbol, r.status) for r in results] == [("A", "completed"), ("B", "failed")]
    assert calls == ["111", "222"]
    assert results[1].error == "boom" and results[1].export_error is None


def test_3_every_completed_symbol_gets_export_before_batch_finishes(monkeypatch):
    exported = []
    pipe, _ = _fake_pipeline(
        monkeypatch,
        {f"{i}": SymbolResult(f"S{i}", f"{i}", "completed") for i in ("111", "222", "333")},
    )
    _refs(monkeypatch, [("111", "S111"), ("222", "S222"), ("333", "S333")])
    results = pipe.process_all(on_complete=lambda r: exported.append(r.ins_code))
    assert exported == ["111", "222", "333"]
    assert len(results) == 3


def test_4_pipeline_notifies_caller_about_skipped_result(monkeypatch):
    """Pipeline side only: process_all notifies the callback about a
    skipped result (it does NOT decide about rewriting).  Whether an
    existing workbook is rewritten is the caller's decision, proven
    separately in test_5 via main.export_result."""
    seen = []
    pipe, calls = _fake_pipeline(monkeypatch, {}, completed_ins={"111"})
    _refs(monkeypatch, [("111", "A")])
    results = pipe.process_all(on_complete=lambda r: seen.append(r.status))
    assert calls == []  # process() never ran for a skipped symbol
    assert results[0].status == "skipped" and seen == ["skipped"]


def test_4b_skipped_result_export_failure_is_recorded_not_fatal(monkeypatch):
    """A callback failure for a skipped result is recorded on that
    result (export_error) without changing its status and without
    stopping the next symbol."""
    def boom(result):
        raise RuntimeError("export boom (simulated)")

    pipe, _ = _fake_pipeline(
        monkeypatch, {"222": SymbolResult("B", "222", "completed")}, completed_ins={"111"})
    _refs(monkeypatch, [("111", "A"), ("222", "B")])
    results = pipe.process_all(on_complete=boom)
    assert [r.status for r in results] == ["skipped", "completed"]
    assert results[0].export_error and "export boom" in results[0].export_error
    assert results[1].export_error and "export boom" in results[1].export_error


def test_5_skipped_symbol_with_missing_workbook_is_regenerated(env, tmp_path):
    """main.export_result, exercised directly: skipped + missing file
    -> export; skipped + existing file -> no rewrite."""
    import logging

    import main as main_mod

    cfg, repo, company = _company_for(env)
    log = logging.getLogger("test-per-symbol-export")
    skipped = SymbolResult(company["symbol"], company["ins_code"], "skipped")
    out_dir = tmp_path / "out"
    cfg.output_dir = out_dir
    out = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    assert not out.exists()
    main_mod.export_result(repo, cfg, log, skipped)
    assert out.exists()
    first_bytes = out.read_bytes()
    # Existing workbook: the same skipped result must not rewrite it.
    main_mod.export_result(repo, cfg, log, skipped)
    assert out.read_bytes() == first_bytes
    # And a completed result DOES rewrite it (fresh export).
    completed = SymbolResult(company["symbol"], company["ins_code"], "completed")
    main_mod.export_result(repo, cfg, log, completed)
    assert out.exists()
    assert load_workbook(out).sheetnames[0] == "company_history"


def test_6_failed_symbol_does_not_invoke_export_callback(monkeypatch):
    seen = []
    pipe, _ = _fake_pipeline(
        monkeypatch,
        {"111": SymbolResult("A", "111", "failed", error="boom"),
         "222": SymbolResult("B", "222", "completed")},
    )
    _refs(monkeypatch, [("111", "A"), ("222", "B")])
    results = pipe.process_all(on_complete=lambda r: seen.append(r.ins_code))
    assert seen == ["222"]
    assert results[0].status == "failed"


def test_10_export_failure_does_not_corrupt_processing_status(monkeypatch):
    def boom(result):
        raise RuntimeError("disk full (simulated)")

    pipe, _ = _fake_pipeline(
        monkeypatch,
        {"111": SymbolResult("A", "111", "completed"), "222": SymbolResult("B", "222", "completed")},
    )
    _refs(monkeypatch, [("111", "A"), ("222", "B")])
    results = pipe.process_all(on_complete=boom)
    # Both symbols still processed, statuses untouched, error recorded
    # on the result (not as a processing failure), and the second
    # symbol proceeded after the first symbol's export failure.
    assert [r.status for r in results] == ["completed", "completed"]
    assert all(r.export_error and "disk full" in r.export_error for r in results)
    assert all(r.error is None for r in results)


# ------------------------------------------------------- Tests 7-9, 11, 12: atomic
def test_7_atomic_replacement_replaces_existing_workbook(env, tmp_path):
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    # Pre-existing VALID workbook with a marker sheet.
    old = Workbook()
    old.active.title = "OLDMARKER"
    old_path = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    out_dir.mkdir(parents=True)
    old.save(old_path)
    assert load_workbook(old_path).sheetnames == ["OLDMARKER"]
    final = export_symbol(repo, cfg, company, out_dir)
    assert final == old_path
    wb = load_workbook(final)
    assert "OLDMARKER" not in wb.sheetnames
    assert wb.sheetnames[0] == "company_history"
    assert [p.name for p in out_dir.iterdir()] == [final.name]


def test_8_workbook_generation_failure_preserves_existing_and_cleans_tmp(env, tmp_path, monkeypatch):
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    final = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    final.write_bytes(b"OLD-CONTENT")
    monkeypatch.setattr(excel_mod, "build_workbook", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("build boom")))
    with pytest.raises(RuntimeError, match="build boom"):
        export_symbol(repo, cfg, company, out_dir)
    assert final.read_bytes() == b"OLD-CONTENT"
    assert [p.name for p in out_dir.iterdir()] == [final.name]
    # No final file is created when none existed before.
    out_dir2 = tmp_path / "out2"
    with pytest.raises(RuntimeError, match="build boom"):
        export_symbol(repo, cfg, company, out_dir2)
    assert not (out_dir2 / final.name).exists()
    # Build-first ordering means the directory itself is never created
    # when generation fails before the write step.
    assert not out_dir2.exists() or list(out_dir2.iterdir()) == []


def test_9_replacement_failure_preserves_destination_and_cleans_tmp(env, tmp_path, monkeypatch):
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    final = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    final.write_bytes(b"OLD-CONTENT")
    real_replace = os.replace

    def boom_replace(src, dst):
        raise OSError("replace boom")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="replace boom"):
        export_symbol(repo, cfg, company, out_dir)
    assert final.read_bytes() == b"OLD-CONTENT"
    assert [p.name for p in out_dir.iterdir()] == [final.name]
    monkeypatch.setattr(os, "replace", real_replace)


def test_11_workbook_compatibility_against_existing_contract(env, tmp_path):
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    final = export_symbol(repo, cfg, company, out_dir)
    assert final.name == f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    wb = load_workbook(final)
    assert wb.sheetnames == ["company_history", "shareholders", "holdings_history", "corporate_actions",
                             "reconciliation", "data_gaps", "errors", "prices", "issued_shares_history",
                             "dividend_history", "price_adjustments", "instrument_master", "instrument_returns",
                             "classification_history", "relative_strength", "adjusted_prices",
                             "investor_flow_history", "benchmark_history", "metadata"]
    headers = {}
    for name in wb.sheetnames:
        if name == "metadata":
            continue
        headers[name] = [c.value for c in next(wb[name].iter_rows(min_row=1, max_row=1))]
    assert headers["company_history"] == COMPANY_COLUMNS
    assert headers["shareholders"] == SHAREHOLDER_COLUMNS
    assert headers["holdings_history"] == HOLDING_COLUMNS
    assert headers["corporate_actions"] == ACTION_COLUMNS
    assert headers["reconciliation"] == RECON_COLUMNS
    assert headers["data_gaps"] == GAP_COLUMNS
    assert headers["errors"] == ERROR_COLUMNS
    # Number-format contract: data rows in holdings_history format the
    # shares column with INT_FMT ("#,##0") when rows exist.
    ws = wb["holdings_history"]
    shares_col = HOLDING_COLUMNS.index("shares") + 1
    if ws.max_row >= 2:
        assert ws.cell(row=2, column=shares_col).number_format == "#,##0"
    meta = {row[0].value: row[1].value for row in wb["metadata"].iter_rows(min_row=2)}
    assert meta.get("symbol") == company["symbol"]


def test_12_no_temporary_files_remain_and_temp_names_cannot_match_final(env, tmp_path, monkeypatch):
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    # Observe the ACTUAL temporary path passed to Workbook.save, by
    # wrapping the real workbook's save method (not by constructing a
    # hypothetical name).
    recorded = []
    orig_build = excel_mod.build_workbook

    def recording_build(*args, **kwargs):
        wb = orig_build(*args, **kwargs)
        orig_save = wb.save

        def save(path, *a, **k):
            recorded.append(Path(path))
            return orig_save(path, *a, **k)

        wb.save = save
        return wb

    monkeypatch.setattr(excel_mod, "build_workbook", recording_build)
    final = export_symbol(repo, cfg, company, out_dir)
    assert len(recorded) == 1
    tmp = recorded[0]
    assert tmp != final and tmp.parent == out_dir
    assert tmp.name.startswith(".") and ".tmp-" in tmp.name
    assert tmp.name != final.name
    names = [p.name for p in out_dir.iterdir()]
    assert names == [final.name]


def test_13_partial_save_and_interruption_clean_up_temp_file(env, tmp_path, monkeypatch):
    """A save that writes partial bytes and then raises -- including
    raising KeyboardInterrupt -- must leave the old final file
    byte-identical, clean up the temporary file, and propagate the
    original exception (an interrupt is never converted to success)."""
    cfg, repo, company = _company_for(env)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    final = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    final.write_bytes(b"OLD-CONTENT")

    class PartialWorkbook:
        def __init__(self, exc):
            self.exc = exc

        def save(self, path):
            Path(path).write_bytes(b"PARTIAL")
            raise self.exc

    for exc in (RuntimeError("save boom"), KeyboardInterrupt()):
        def _build(*a, e=exc, **k):
            return PartialWorkbook(e)

        monkeypatch.setattr(excel_mod, "build_workbook", _build)
        with pytest.raises(type(exc)):
            export_symbol(repo, cfg, company, out_dir)
        assert final.read_bytes() == b"OLD-CONTENT"
        assert [p.name for p in out_dir.iterdir()] == [final.name]


def test_14_export_only_uses_tmp_database_and_writes_workbook(env, tmp_path):
    """--export-only compatibility, isolated: main() is run in-process
    against the env fixture's temporary database (never the production
    database) with a temporary output directory."""
    import main as main_mod

    cfg, repo, company = _company_for(env)
    db_path = cfg.db_path
    before = db_path.read_bytes()
    out_dir = tmp_path / "export-only-out"
    rc = main_mod.main(["--symbol", "تست", "--export-only",
                        "--db", str(db_path), "--output-dir", str(out_dir)])
    assert rc == 0
    out = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    assert out.exists()
    assert load_workbook(out).sheetnames[0] == "company_history"
    # The database file itself is untouched by the read-only export.
    assert db_path.read_bytes() == before
