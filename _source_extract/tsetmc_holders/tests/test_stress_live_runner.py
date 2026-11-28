from __future__ import annotations

import sqlite3

from tools.stress_live_1000 import count_completed


def test_count_completed_reads_only_the_selected_live_stress_symbols(tmp_path):
    db_path = tmp_path / "stress.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE symbol_progress (
                ins_code TEXT PRIMARY KEY,
                status TEXT NOT NULL
            );
            CREATE TABLE _stress_live_keep (
                ins_code TEXT PRIMARY KEY
            );
            """
        )
        conn.executemany(
            "INSERT INTO _stress_live_keep(ins_code) VALUES (?)",
            [("selected-complete",), ("selected-failed",)],
        )
        conn.executemany(
            "INSERT INTO symbol_progress(ins_code, status) VALUES (?, ?)",
            [
                ("selected-complete", "completed"),
                ("selected-failed", "failed"),
                ("selected-running", "running"),
                ("outside-selection", "completed"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    assert count_completed(db_path) == (1, 1)

def test_prepare_copy_rehydrates_missing_company_rows_from_verified_universe(tmp_path):
    from tools.stress_live_1000 import prepare_copy
    from database.sqlite import connect

    db_path = tmp_path / "live-copy.sqlite"
    conn = connect(db_path)
    try:
        conn.executemany(
            """INSERT INTO equity_universe(
                   ins_code,symbol,symbol_normalized,name,cisin,market,kind,decision,info_status
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"1234567890123456{i}",
                    f"TEST{i}",
                    f"TEST{i}",
                    f"Test Company {i}",
                    f"IRO1TEST000{i}",
                    "TSE",
                    "ordinary_equity",
                    "eligible",
                    "ok",
                )
                for i in range(2)
            ],
        )
        conn.commit()
    finally:
        conn.close()

    selected = prepare_copy(db_path, 2)

    assert len(selected) == 2
    conn = connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM _stress_live_keep").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 2
        assert conn.execute(
            "SELECT symbol FROM companies WHERE ins_code=?",
            ("12345678901234560",),
        ).fetchone()[0] == "TEST0"
    finally:
        conn.close()
