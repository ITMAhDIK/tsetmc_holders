"""Thread-safe DB-API facade routing Repository SQL through one writer."""
from __future__ import annotations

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

    Each SQL statement is a queued operation. The writer serializes all access,
    groups concurrent producer operations into bounded transactions, and
    isolates each statement with a SAVEPOINT. Repository writes are idempotent
    and symbol checkpoints make interrupted stages replayable.
    """
    def __init__(self, writer):
        self.writer = writer

    def execute(self, sql: str, parameters: Iterable[Any] = ()) -> BufferedCursor:
        def operation(conn):
            cur = conn.execute(sql, tuple(parameters))
            rows = cur.fetchall() if cur.description is not None else ()
            return BufferedCursor(rows=rows, description=cur.description,
                                  rowcount=cur.rowcount, lastrowid=cur.lastrowid)
        return self.writer.execute(operation)

    def executemany(self, sql: str, seq_of_parameters) -> BufferedCursor:
        params = [tuple(row) for row in seq_of_parameters]
        def operation(conn):
            cur = conn.executemany(sql, params)
            return BufferedCursor(description=cur.description, rowcount=cur.rowcount,
                                  lastrowid=cur.lastrowid)
        return self.writer.execute(operation)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def commit(self):
        # The writer commits each batch before resolving submitted futures.
        return None

    def rollback(self):
        # Failed statements roll back to their own SAVEPOINT.
        return None

    def close(self):
        self.writer.close()
