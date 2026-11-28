"""Bounded thread pool for network-bound collector tasks."""
from __future__ import annotations

import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable, Any


class BoundedWorkerPool:
    """ThreadPoolExecutor with a hard bound on running + queued tasks.

    The semaphore applies backpressure once max_workers + max_queue tasks
    are outstanding; the executor's internal queue cannot grow unbounded.
    """

    def __init__(
        self,
        max_workers: int = 8,
        max_queue: int = 32,
        *,
        thread_name_prefix: str = "collector",
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if max_queue < 0:
            raise ValueError("max_queue must be >= 0")
        self.max_workers = max_workers
        self.max_queue = max_queue
        self._slots = threading.BoundedSemaphore(max_workers + max_queue)
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix
        )
        self._closed = False
        self._lock = threading.Lock()

    def submit(
        self, fn: Callable[..., Any], /, *args,
        timeout: float | None = None, **kwargs
    ) -> Future:
        with self._lock:
            if self._closed:
                raise RuntimeError("worker pool is closed")
        acquired = self._slots.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError("worker pool is full")
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("worker pool is closed")
                future = self._executor.submit(fn, *args, **kwargs)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def map_unordered(self, fn: Callable[[Any], Any], items):
        """Yield (input, result, error) as work completes, bounded in memory."""
        iterator = iter(items)
        pending: dict[Future, Any] = {}
        exhausted = False
        capacity = self.max_workers + self.max_queue
        while pending or not exhausted:
            while not exhausted and len(pending) < capacity:
                try:
                    item = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                pending[self.submit(fn, item)] = item
            if pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    item = pending.pop(future)
                    try:
                        yield item, future.result(), None
                    except BaseException as exc:
                        yield item, None, exc

    def close(self, *, wait_for_tasks: bool = True, cancel_futures: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=wait_for_tasks, cancel_futures=cancel_futures)

    def __enter__(self) -> "BoundedWorkerPool":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
