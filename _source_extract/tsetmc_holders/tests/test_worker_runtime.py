import sqlite3
import threading
import time

import pytest

from database.writer import CentralSQLiteWriter
from services.worker_pool import BoundedWorkerPool


def _factory(path):
    def connect():
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE IF NOT EXISTS values_table (value INTEGER PRIMARY KEY)")
        return conn
    return connect


def test_central_writer_handles_1000_concurrent_producers(tmp_path):
    db = tmp_path / "writer.sqlite"
    with CentralSQLiteWriter(_factory(db), queue_size=24, batch_size=16) as writer:
        with BoundedWorkerPool(max_workers=8, max_queue=16) as workers:
            futures = [
                workers.submit(
                    lambda value=i: writer.submit(
                        lambda conn, value=value: conn.execute(
                            "INSERT INTO values_table(value) VALUES (?)", (value,)
                        ).rowcount
                    ).result()
                )
                for i in range(1000)
            ]
            assert sum(f.result(timeout=30) for f in futures) == 1000

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM values_table").fetchone()[0] == 1000
        assert conn.execute("SELECT COUNT(DISTINCT value) FROM values_table").fetchone()[0] == 1000
    finally:
        conn.close()


def test_failed_write_isolated_by_savepoint(tmp_path):
    db = tmp_path / "savepoint.sqlite"
    with CentralSQLiteWriter(_factory(db), batch_size=10, flush_interval_s=0.05) as writer:
        good_a = writer.submit(lambda c: c.execute("INSERT INTO values_table VALUES (1)").rowcount)

        def bad(conn):
            conn.execute("INSERT INTO values_table VALUES (2)")
            raise ValueError("intentional failure")

        bad_future = writer.submit(bad)
        good_b = writer.submit(lambda c: c.execute("INSERT INTO values_table VALUES (3)").rowcount)
        assert good_a.result(timeout=5) == 1
        with pytest.raises(ValueError, match="intentional"):
            bad_future.result(timeout=5)
        assert good_b.result(timeout=5) == 1

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT value FROM values_table ORDER BY value").fetchall() == [(1,), (3,)]
    finally:
        conn.close()


def test_writer_rejects_submit_after_close(tmp_path):
    writer = CentralSQLiteWriter(_factory(tmp_path / "closed.sqlite"))
    writer.close()
    with pytest.raises(RuntimeError, match="closed"):
        writer.submit(lambda conn: None)


def test_bounded_pool_processes_1000_items_and_caps_concurrency():
    active = 0
    peak = 0
    lock = threading.Lock()

    def task(value):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.0005)
        with lock:
            active -= 1
        return value * 2

    with BoundedWorkerPool(max_workers=6, max_queue=10) as pool:
        results = [result for _, result, error in pool.map_unordered(task, range(1000))]
        assert len(results) == 1000
        assert all(value >= 0 for value in results)
        assert peak <= 6


def test_worker_pool_validates_limits_and_close(tmp_path):
    with pytest.raises(ValueError):
        BoundedWorkerPool(max_workers=0)
    with pytest.raises(ValueError):
        BoundedWorkerPool(max_workers=2, max_queue=-1)
    pool = BoundedWorkerPool(max_workers=1, max_queue=0)
    pool.close()
    with pytest.raises(RuntimeError, match="closed"):
        pool.submit(lambda: None)
