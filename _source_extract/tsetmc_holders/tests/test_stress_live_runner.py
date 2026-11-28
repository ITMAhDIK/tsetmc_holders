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
