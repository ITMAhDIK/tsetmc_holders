import sqlite3
import threading

from database.writer import CentralSQLiteWriter
from database.writer_connection import WriterConnection


def test_writer_connection_serializes_all_sql_on_owner_thread(tmp_path):
    path = tmp_path / "writer.sqlite"
    owner_threads = []

    def factory():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        owner_threads.append(threading.get_ident())
        return conn

    writer = CentralSQLiteWriter(factory, queue_size=8, batch_size=4, flush_interval_s=0.001)
    db = WriterConnection(writer)
    try:
        db.execute("CREATE TABLE values_table (id INTEGER PRIMARY KEY, value TEXT)")
        with db:
            db.executemany("INSERT INTO values_table(value) VALUES (?)", [(str(i),) for i in range(10)])
        rows = db.execute("SELECT value FROM values_table ORDER BY id").fetchall()
        assert [r["value"] for r in rows] == [str(i) for i in range(10)]
        assert len(owner_threads) == 1
    finally:
        db.close()


def test_writer_isolates_failed_operation_and_continues(tmp_path):
    path = tmp_path / "writer.sqlite"
    writer = CentralSQLiteWriter(lambda: sqlite3.connect(path), queue_size=8, batch_size=8,
                                 flush_interval_s=0.02)
    db = WriterConnection(writer)
    try:
        db.execute("CREATE TABLE t (v INTEGER UNIQUE)")
        db.execute("INSERT INTO t VALUES (1)")
        try:
            db.execute("INSERT INTO t VALUES (1)")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("duplicate insert should fail")
        db.execute("INSERT INTO t VALUES (2)")
        assert db.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2
    finally:
        db.close()


def test_real_pipeline_can_run_through_central_writer(tmp_path):
    import httpx
    from collectors.pipeline import Pipeline
    from database.repository import Repository
    from database.sqlite import connect
    from providers.tsetmc.client import TsetmcClient
    from providers.tsetmc.models import InstrumentRef
    from tests.conftest import FakeTsetmc, INS, make_cfg

    cfg = make_cfg(tmp_path)
    writer = CentralSQLiteWriter(lambda: connect(cfg.db_path), queue_size=64, batch_size=16)
    repo = Repository(WriterConnection(writer))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(FakeTsetmc().handler), sleep=lambda _: None)
    try:
        results = Pipeline(cfg, repo, client).process_all(
            refs=[InstrumentRef(INS, "تست", "شرکت تست")], workers=2, max_queue=2)
        assert len(results) == 1
        assert results[0].status == "completed", results[0].error
        assert repo.get_progress(INS)["status"] == "completed"
        assert repo.conn.execute("SELECT COUNT(*) FROM shareholder_holdings").fetchone()[0] > 0
    finally:
        client.close()
        writer.close()


def test_repository_transaction_context_rolls_back_as_one_unit(tmp_path):
    path = tmp_path / "writer.sqlite"
    writer = CentralSQLiteWriter(lambda: sqlite3.connect(path), queue_size=8, batch_size=4,
                                 flush_interval_s=0.001)
    db = WriterConnection(writer)
    try:
        db.execute("CREATE TABLE tx (value INTEGER)")
        try:
            with db:
                db.execute("INSERT INTO tx VALUES (1)")
                db.execute("INSERT INTO tx VALUES (2)")
                raise RuntimeError("simulate interrupted repository stage")
        except RuntimeError:
            pass
        assert db.execute("SELECT COUNT(*) FROM tx").fetchone()[0] == 0
        with db:
            db.execute("INSERT INTO tx VALUES (3)")
        assert db.execute("SELECT value FROM tx").fetchall()[0][0] == 3
    finally:
        db.close()
