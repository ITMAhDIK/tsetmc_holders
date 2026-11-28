"""Single-owner SQLite writer with bounded backpressure and batched commits."""
from __future__ import annotations

import queue
import sqlite3
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable, Any

WriteOperation = Callable[[sqlite3.Connection], Any]


@dataclass
class _Request:
    operation: WriteOperation
    future: Future


_STOP = object()


class CentralSQLiteWriter:
    """One writable SQLite connection owned by one writer thread.

    Producers submit operations. Successful operations in each batch share
    one transaction; SAVEPOINTs isolate failures within that batch.
    """

    def __init__(
        self,
        connection_factory: Callable[[], sqlite3.Connection],
        *,
        queue_size: int = 256,
        batch_size: int = 64,
        flush_interval_s: float = 0.025,
        thread_name: str = "sqlite-central-writer",
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be >= 1")
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if flush_interval_s < 0:
            raise ValueError("flush_interval_s must be >= 0")
        self._factory = connection_factory
        self._queue: queue.Queue[_Request | object] = queue.Queue(maxsize=queue_size)
        self._batch_size = batch_size
        self._flush_interval = flush_interval_s
        self._closed = False
        self._state_lock = threading.Lock()
        self._startup = threading.Event()
        self._startup_error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name=thread_name, daemon=True)
        self._thread.start()
        self._startup.wait()
        if self._startup_error is not None:
            raise RuntimeError("SQLite writer failed to initialize") from self._startup_error

    def submit(self, operation: WriteOperation, *, timeout: float | None = None) -> Future:
        if not callable(operation):
            raise TypeError("operation must be callable")
        with self._state_lock:
            if self._closed:
                raise RuntimeError("writer is closed")
            future: Future = Future()
            self._queue.put(_Request(operation, future), timeout=timeout)
            return future

    def execute(self, operation: WriteOperation, *, timeout: float | None = None) -> Any:
        return self.submit(operation, timeout=timeout).result()

    def close(self, *, wait: bool = True) -> None:
        with self._state_lock:
            if not self._closed:
                self._closed = True
                self._queue.put(_STOP)
        if wait:
            self._thread.join()

    def __enter__(self) -> "CentralSQLiteWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _run(self) -> None:
        conn = None
        try:
            conn = self._factory()
        except BaseException as exc:
            self._startup_error = exc
            self._startup.set()
            return
        self._startup.set()
        stop_after_batch = False
        try:
            while True:
                first = self._queue.get()
                if first is _STOP:
                    break
                batch = [first]
                while len(batch) < self._batch_size:
                    try:
                        item = self._queue.get(timeout=self._flush_interval)
                    except queue.Empty:
                        break
                    if item is _STOP:
                        stop_after_batch = True
                        break
                    batch.append(item)

                outcomes: list[tuple[_Request, Any, BaseException | None]] = []
                try:
                    with conn:
                        for index, request in enumerate(batch):
                            savepoint = f"write_job_{index}"
                            conn.execute(f"SAVEPOINT {savepoint}")
                            try:
                                value = request.operation(conn)
                            except BaseException as exc:
                                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                                outcomes.append((request, None, exc))
                            else:
                                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                                outcomes.append((request, value, None))
                except BaseException as batch_error:
                    for request in batch:
                        if not request.future.done():
                            request.future.set_exception(batch_error)
                else:
                    for request, value, error in outcomes:
                        if error is not None:
                            request.future.set_exception(error)
                        else:
                            request.future.set_result(value)
                if stop_after_batch:
                    break
        finally:
            try:
                conn.close()
            finally:
                while True:
                    try:
                        pending = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if isinstance(pending, _Request) and not pending.future.done():
                        pending.future.set_exception(
                            RuntimeError("writer stopped before processing request")
                        )
