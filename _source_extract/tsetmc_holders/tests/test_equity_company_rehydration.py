from __future__ import annotations

from config import Config
from collectors.pipeline import SymbolResult
from database.repository import Repository
from database.sqlite import connect
from services.equities import run_equities


def _database(tmp_path, *, info_status="ok"):
    db_path = tmp_path / "collector.sqlite"
    conn = connect(db_path)
    conn.execute(
        """INSERT INTO equity_universe(
               ins_code,symbol,symbol_normalized,name,cisin,market,kind,decision,info_status
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            "12345678901234567",
            "آزمایشی",
            "آزمایشی",
            "شرکت آزمایشی",
            "IRO1TEST0001",
            "TSE",
            "ordinary_equity",
            "eligible",
            info_status,
        ),
    )
    conn.commit()
    return db_path, conn


def test_run_equities_restores_missing_company_from_verified_universe(tmp_path):
    db_path, conn = _database(tmp_path)
    repo = Repository(conn)
    cfg = Config(
        db_path=db_path,
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
    )
    processed = []

    def process(ins_code):
        processed.append(ins_code)
        return SymbolResult(
            symbol="آزمایشی",
            ins_code=ins_code,
            status="failed",
            error="intentional test failure after company hydration",
        )

    try:
        assert repo.get_company("12345678901234567") is None

        summary = run_equities(repo, cfg, process, workers=1)

        company = repo.get_company("12345678901234567")
        assert company is not None
        assert company["symbol"] == "آزمایشی"
        assert company["name"] == "شرکت آزمایشی"
        assert company["cisin"] == "IRO1TEST0001"
        assert company["source_url"]
        assert processed == ["12345678901234567"]
        assert summary["eligible"] == 1
        assert summary["failed"] == ["آزمایشی"]
    finally:
        conn.close()


def test_run_equities_does_not_invent_company_for_unverified_universe_row(tmp_path):
    db_path, conn = _database(tmp_path, info_status="failed")
    repo = Repository(conn)
    cfg = Config(
        db_path=db_path,
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
    )
    processed = []

    try:
        summary = run_equities(
            repo,
            cfg,
            lambda ins_code: processed.append(ins_code),
            workers=1,
        )

        assert repo.get_company("12345678901234567") is None
        assert processed == []
        assert summary["failed"] == ["آزمایشی"]
    finally:
        conn.close()
