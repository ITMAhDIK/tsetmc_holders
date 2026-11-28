"""Thread-safe DB-API facade routing Repository SQL through one writer."""
from __future__ import annotations

import threading
from typing import Any, Iterable


class BufferedCursor:
    """Detached cursor result safe to return from the writer thread."""
    def __init__(self, *, rows=(), description=None, rowcount=-1, lastrowid=None):
        self._rows = list(rows)
        self._index = 0
        self.description = description
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rows = self._rows[self._index:]
        self._index = len(self._rows)
        return rows

    def fetchmany(self, size=1):
        rows = self._rows[self._index:self._index + size]
        self._index += len(rows)
        return rows

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


class WriterConnection:
    """Connection-shaped adapter backed by CentralSQLiteWriter.

    Standalone operations from concurrent workers are batched by the writer.
    Existing Repository with-connection scopes become explicit transactions
    protected by a re-entrant lock, preserving their atomicity.
    """
    def __init__(self, writer):
        self.writer = writer
        self._transaction_lock = threading.RLock()
        self._transaction_state = threading.local()

    def execute(self, sql: str, parameters: Iterable[Any] = ()) -> BufferedCursor:
        def operation(conn):
            cur = conn.execute(sql, tuple(parameters))
            rows = cur.fetchall() if cur.description is not None else ()
            return BufferedCursor(rows=rows, description=cur.description,
                                  rowcount=cur.rowcount, lastrowid=cur.lastrowid)
        with self._transaction_lock:
            return self.writer.execute(operation)

    def executemany(self, sql: str, seq_of_parameters) -> BufferedCursor:
        params = [tuple(row) for row in seq_of_parameters]
        def operation(conn):
            cur = conn.executemany(sql, params)
            return BufferedCursor(description=cur.description, rowcount=cur.rowcount,
                                  lastrowid=cur.lastrowid)
        with self._transaction_lock:
            return self.writer.execute(operation)

    def __enter__(self):
        self._transaction_lock.acquire()
        depth = getattr(self._transaction_state, "depth", 0)
        if depth == 0:
            try:
                self.writer.begin()
            except BaseException:
                self._transaction_lock.release()
                raise
            self._transaction_state.rollback_only = False
        self._transaction_state.depth = depth + 1
        return self

    def __exit__(self, exc_type, exc, tb):
        depth = getattr(self._transaction_state, "depth", 1) - 1
        self._transaction_state.depth = depth
        if exc_type is not None:
            self._transaction_state.rollback_only = True
        try:
            if depth == 0:
                if self._transaction_state.rollback_only:
                    self.writer.rollback()
                else:
                    self.writer.commit()
                self._transaction_state.rollback_only = False
        finally:
            self._transaction_lock.release()
        return False

    def commit(self):
        with self._transaction_lock:
            self.writer.commit()

    def rollback(self):
        with self._transaction_lock:
            self.writer.rollback()

    def close(self):
        self.writer.close()
