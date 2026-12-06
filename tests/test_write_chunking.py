"""Chunked bulk writes: no single transaction holds the write lock long.

Covers (2026-11-11, "database is locked" fix): upsert_share_counts,
replace_company_daily, replace_trading_days, upsert_trading_days and
replace_holdings commit every WRITE_CHUNK_ROWS (500) rows instead of the
whole batch in one transaction, so a concurrent writer -- another
download process, or the http-cache write of a snapshot response -- never
waits out the 30 s busy timeout.  Also covers the busy timeout itself (a
second writer waits instead of failing when a sibling holds the lock
past the 5 s SQLite default), and a concurrent big-write + cache_put
smoke test mirroring the 2026-11-08 failure (a worker's cache_put died
while its sibling built a big symbol).
"""
import datetime as dt
import sqlite3
import threading
import time

import pytest

import database.repository as repository_mod
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.models import DailyPrice
from tests.conftest import INS, make_cfg

N_BIG = 1200


def _dates(n):
    base = dt.date(2020, 1, 1)
    return [(base + dt.timedelta(days=i)).isoformat() for i in range(n)]


def _share_count_rows(n):
    return [{"date": d, "total_shares": 1_000_000 + i, "previous_total_shares": None,
             "total_shares_change": None, "basis": "observed", "data_available": True,
             "effective_date": d, "source": "test", "source_url": "test://",
             "retrieved_at": "2020-01-01T00:00:00Z", "note": None}
            for i, d in enumerate(_dates(n))]


def _daily_rows(n):
    return [{"symbol": "تست", "date": d, "total_company_shares": 1_000_000 + i}
            for i, d in enumerate(_dates(n))]


def _holding_rows(n):
    # id_scheme, jalali_date, change_type, source and data_available are
    # NOT NULL in shareholder_holdings (data_available has a DEFAULT, but
    # the INSERT lists the column explicitly, so an omitted value arrives
    # as NULL); one holder over n dates.
    return [{"ins_code": INS, "symbol": "تست", "id_scheme": "record",
             "shareholder_id": 555001, "date": d, "jalali_date": "1398-10-11",
             "shares": 100 + i, "change_type": "unknown", "source": "test",
             "data_available": 1}
            for i, d in enumerate(_dates(n))]


def _prices(n):
    base = dt.date(2020, 1, 1)
    return [DailyPrice(base + dt.timedelta(days=i), None, None, None, None,
                       None, None, 1, None, None) for i in range(n)]


def _repo(tmp_path):
    cfg = make_cfg(tmp_path)
    return Repository(connect(cfg.db_path))


# ------------------------------------------------------- large-batch correctness
def test_upsert_share_counts_writes_large_batch(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_share_counts(INS, _share_count_rows(N_BIG))
    got = repo.get_share_counts(INS)
    assert len(got) == N_BIG
    assert got[0]["total_shares"] == 1_000_000
    assert got[-1]["total_shares"] == 1_000_000 + N_BIG - 1


def test_replace_company_daily_writes_large_batch(tmp_path):
    repo = _repo(tmp_path)
    repo.replace_company_daily(INS, _daily_rows(N_BIG))
    got = repo.get_company_daily(INS)
    assert len(got) == N_BIG
    assert got[-1]["total_company_shares"] == 1_000_000 + N_BIG - 1


def test_replace_trading_days_writes_large_batch(tmp_path):
    repo = _repo(tmp_path)
    assert repo.replace_trading_days(INS, _prices(N_BIG), "test://") == N_BIG
    assert len(repo.get_trading_days(INS)) == N_BIG


def test_upsert_trading_days_writes_large_batch(tmp_path):
    repo = _repo(tmp_path)
    assert repo.upsert_trading_days(INS, _prices(N_BIG), "test://") == N_BIG
    assert len(repo.get_trading_days(INS)) == N_BIG


def test_replace_holdings_writes_large_batch(tmp_path):
    repo = _repo(tmp_path)
    assert repo.replace_holdings(INS, _holding_rows(N_BIG)) == N_BIG
    assert len(repo.get_holdings(INS)) == N_BIG


# ------------------------------------------------------- chunk-boundary behaviour
def test_upsert_share_counts_partial_commit_on_failure(tmp_path, monkeypatch):
    """Chunks are separate transactions: a failure in chunk 1 leaves
    chunk 0 committed and never attempts chunk 2."""
    monkeypatch.setattr(repository_mod, "WRITE_CHUNK_ROWS", 2)
    repo = _repo(tmp_path)
    rows = _share_count_rows(5)
    del rows[3]["date"]  # KeyError inside chunk 1 (rows 2-3).
    with pytest.raises(KeyError):
        repo.upsert_share_counts(INS, rows)
    got = [r["date"] for r in repo.get_share_counts(INS)]
    assert got == [rows[0]["date"], rows[1]["date"]]


def test_replace_holdings_partial_commit_on_failure(tmp_path, monkeypatch):
    """Same boundary for a DELETE-then-rebuild: chunk 0 (DELETE + rows
    0-1) commits, the failing chunk 1 rolls back, chunk 2 never runs."""
    monkeypatch.setattr(repository_mod, "WRITE_CHUNK_ROWS", 2)
    repo = _repo(tmp_path)
    rows = _holding_rows(5)
    rows[3]["shares"] = {"not": "a number"}  # sqlite3 cannot bind a dict.
    with pytest.raises(sqlite3.ProgrammingError):
        repo.replace_holdings(INS, rows)
    got = [r["date"] for r in repo.get_holdings(INS)]
    assert got == [rows[0]["date"], rows[1]["date"]]


# ------------------------------------------------------- busy timeout (pilot B)
def test_busy_timeout_lets_second_writer_wait(tmp_path):
    """Pilot B (2026-11-07): worker_1 died with 'database is locked' in
    cache_put while its sibling held a write lock past the 5 s SQLite
    default. connect() must set a 30 s busy timeout so the second writer
    waits for the lock instead of failing."""
    db = tmp_path / "busy.sqlite"
    c1 = connect(db)
    c1.execute("CREATE TABLE t (x INTEGER)")
    c1.commit()
    c1.execute("BEGIN IMMEDIATE")
    c1.execute("INSERT INTO t VALUES (1)")
    done = []

    def writer():
        # Each thread needs its own connection, exactly like each worker
        # process has its own (a connection cannot be shared across threads).
        c2 = connect(db)
        try:
            c2.execute("INSERT INTO t VALUES (2)")
            c2.commit()
            done.append(True)
        finally:
            c2.close()

    th = threading.Thread(target=writer)
    th.start()
    time.sleep(7)  # Longer than the 5 s default, shorter than the 30 s timeout.
    c1.commit()
    th.join(timeout=25)
    assert not th.is_alive()
    assert done == [True]
    rows = [r[0] for r in c1.execute("SELECT x FROM t ORDER BY x").fetchall()]
    assert rows == [1, 2]
    c1.close()


# ------------------------------------------------------- concurrent writers (2026-11-08)
def test_concurrent_big_write_and_cache_put_both_succeed(tmp_path):
    """The 2026-11-08 failure in miniature: one writer replaces a big
    holdings table while another writes cache rows.  With chunked
    commits the cache writer always gets the lock between chunks, so
    neither side sees 'database is locked'."""
    cfg = make_cfg(tmp_path)
    repo = _repo(tmp_path)
    repo.cache_put("test://seed", 200, "{}")
    errors = []

    def big_writer():
        try:
            r = Repository(connect(cfg.db_path))
            r.replace_holdings(INS, _holding_rows(3000))
            r.conn.close()
        except Exception as e:  # noqa: BLE001 - collected for the assertion
            errors.append(e)

    def cache_writer():
        try:
            r = Repository(connect(cfg.db_path))
            for i in range(50):
                r.cache_put(f"test://{i}", 200, "{}")
            r.conn.close()
        except Exception as e:  # noqa: BLE001 - collected for the assertion
            errors.append(e)

    t1 = threading.Thread(target=big_writer)
    t2 = threading.Thread(target=cache_writer)
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert len(repo.get_holdings(INS)) == 3000
    n_cache = repo.conn.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0]
    assert n_cache == 51
