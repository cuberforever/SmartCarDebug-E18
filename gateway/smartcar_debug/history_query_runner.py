"""Bounded async execution for local History queries.

The History query functions (``query_samples`` / ``stats`` / ...) parse MCAP
segments synchronously and can take a long time or allocate a lot of memory.
Calling them directly from an ``async`` route blocks the Edge event loop.
This module is a small, standalone prototype that moves such calls onto a
bounded worker pool and adds optional query budgets:

* at most ``max_workers`` query functions run concurrently (default 2,
  recommended 1-2 on an Edge box);
* at most ``max_workers + max_queue`` queries are admitted at once; once all
  workers and queue slots are busy a new call raises
  :class:`HistoryQueryQueueFull` immediately instead of growing an unbounded
  queue;
* every call has an optional wall-clock ``timeout`` (runner default 15 s,
  covers queue wait + execution) and an optional ``max_query_samples``
  budget;
* exceeding a budget raises a structured :class:`QueryBudgetExceeded`
  (timeouts raise :class:`HistoryQueryTimeout`, a subclass of both
  :class:`QueryBudgetExceeded` and :class:`TimeoutError`).  The History
  return structure is never changed or silently truncated;
* ``close()`` / ``aclose()`` reject new queries, fail still-queued queries
  with :class:`HistoryQueryClosed`, and allow already-running queries to
  finish (optionally waiting up to a grace period).

The runner never opens, holds or closes a SQLite/Store connection.  It only
receives callables; a submitted ``History`` method uses History's own
thread-local companion connection (see ``History._conn``).  The runner does
not call ``History.close()`` / ``release_thread_connection()`` either.

Important limits (see ``docs/History查询隔离.md`` for the long version):

* Python threads cannot be pre-empted.  A timeout / cancellation removes a
  still-queued job before it starts, but a job that already entered the
  History function keeps running in its worker thread until that function
  returns.  Its result is discarded and its worker slot stays occupied.
  The event loop is still free to serve other requests.
* ``max_query_samples`` is checked after the function returns by inspecting
  the History result (``query_samples``: ``raw_total``; ``stats``:
  ``samples.count``; plain lists: their length).  A cheap optional
  ``sample_probe`` can reject an obviously oversized wide query *before*
  parsing; :func:`estimate_history_samples` implements that probe using
  ``History.list_segments(verify="off")``.  It is an estimate only, and it
  deliberately returns ``None`` when sample-level filters are present.
* ``max_query_samples`` is therefore a result/sample-count guard, not a hard
  peak-memory limit: ``history.read_mcap(..., keep_samples=True)`` loads a
  whole segment before filtering.  Hard in-parse bounds need a cooperative
  budget inside ``history.py`` (out of scope here; history.py is unchanged).

Only the Python standard library is used.  This prototype is not imported
by ``app.py`` / ``history.py`` / the front end / MCP; wiring is left to the
lead (suggested diff in the design doc).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
import inspect
import logging
import math
import threading
import time
from typing import Any


LOGGER = logging.getLogger("smartcar_debug.history_query_runner")

DEFAULT_MAX_WORKERS = 2
DEFAULT_MAX_QUEUE = 8
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_QUERY_SAMPLES = None

_UNSET = object()
_PENDING = "pending"
_RUNNING = "running"
_FINISHED = "finished"
_CANCELLED = "cancelled"


# -- structured runner errors -------------------------------------------------


class HistoryQueryError(RuntimeError):
    """Base class for runner-level failures.

    Exceptions raised by the submitted query function itself are never
    wrapped in this class; they pass through unchanged.
    """

    code = "history_query_error"

    def __init__(self, message: str = "", *, operation: str | None = None):
        super().__init__(message)
        self.operation = operation

    def to_dict(self) -> dict[str, Any]:
        """A JSON-friendly description for HTTP / logs."""

        data: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.operation is not None:
            data["operation"] = self.operation
        return data


class HistoryQueryQueueFull(HistoryQueryError):
    """All worker and queue slots are occupied; the query was not admitted."""

    code = "history_query_queue_full"

    def __init__(self, message: str | None = None, *, operation: str | None = None,
                 max_workers: int, max_queue: int, in_flight: int):
        if message is None:
            message = (
                f"历史查询队列已满：在途 {in_flight} 个"
                f"（workers={max_workers}, max_queue={max_queue}），请稍后重试"
            )
        super().__init__(message, operation=operation)
        self.max_workers = max_workers
        self.max_queue = max_queue
        self.in_flight = in_flight

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.update(max_workers=self.max_workers, max_queue=self.max_queue,
                    in_flight=self.in_flight)
        return data


class HistoryQueryClosed(HistoryQueryError):
    """The runner is closed and no longer accepts or runs queued queries."""

    code = "history_query_closed"

    def __init__(self, message: str | None = None, *, operation: str | None = None):
        super().__init__(message or "历史查询执行器已关闭，不再接收新查询",
                         operation=operation)


class QueryBudgetExceeded(HistoryQueryError):
    """A query exceeded its time or sample budget.

    ``budget`` is ``"timeout"`` or ``"max_query_samples"``.  ``phase`` is
    ``"wait"`` for a timeout, ``"preflight"`` for an estimate-based sample
    rejection, or ``"result"`` for the post-query sample check.
    """

    code = "query_budget_exceeded"

    def __init__(self, message: str = "", *, operation: str | None = None,
                 budget: str, limit: float | int | None,
                 observed: float | int | None = None,
                 phase: str = "result", field: str | None = None):
        super().__init__(message, operation=operation)
        self.budget = budget
        self.limit = limit
        self.observed = observed
        self.phase = phase
        self.field = field

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.update(budget=self.budget, limit=self.limit,
                    observed=self.observed, phase=self.phase)
        if self.field is not None:
            data["field"] = self.field
        return data


class HistoryQueryTimeout(QueryBudgetExceeded, TimeoutError):
    """The caller stopped waiting because its timeout budget elapsed.

    This is both a :class:`QueryBudgetExceeded` (``budget == "timeout"``) and
    a built-in :class:`TimeoutError`.  A ``TimeoutError`` raised *by the
    query function itself* is passed through unchanged and is not an
    instance of this class.
    """

    def __init__(self, message: str | None = None, *, operation: str | None = None,
                 timeout: float, elapsed: float):
        self.timeout = float(timeout)
        self.elapsed = float(elapsed)
        if message is None:
            message = (
                f"历史查询超时：已等待 {self.elapsed:.3f}s，"
                f"超过预算 {self.timeout:.3f}s"
            )
        super().__init__(message, operation=operation, budget="timeout",
                         limit=self.timeout, observed=self.elapsed, phase="wait")

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.update(timeout=self.timeout, elapsed=self.elapsed)
        return data


__all__ = [
    "DEFAULT_MAX_QUERY_SAMPLES",
    "DEFAULT_MAX_QUEUE",
    "DEFAULT_MAX_WORKERS",
    "DEFAULT_TIMEOUT",
    "HistoryQueryClosed",
    "HistoryQueryError",
    "HistoryQueryQueueFull",
    "HistoryQueryRunner",
    "HistoryQueryTimeout",
    "QueryBudgetExceeded",
    "estimate_history_samples",
]


# -- validation helpers -------------------------------------------------------


def _operation_name(function: Any) -> str:
    name = getattr(function, "__qualname__", None) or getattr(function, "__name__", None)
    if not name:
        name = type(function).__name__
    return str(name)


def _bounded_int(value: Any, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} 必须是整数")
    if value < minimum:
        raise ValueError(f"{label} 必须 >= {minimum}")
    return value


def _timeout_value(value: Any, label: str, *, allow_none: bool) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise TypeError(f"{label} 必须是正数秒")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} 必须是正数秒或 None")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} 必须是有限正数秒")
    return number


def _wait_seconds(value: Any, label: str = "timeout") -> float | None:
    """Validate a grace-period timeout (None or finite number >= 0)."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} 必须是非负数秒或 None")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{label} 必须是有限非负数秒")
    return number


def _sample_limit(value: Any, label: str = "max_query_samples") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} 必须是正整数或 None")
    if value < 1:
        raise ValueError(f"{label} 必须 >= 1")
    return value


def _count_value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _sample_count(result: Any) -> tuple[str, int] | None:
    """Return ``(field, count)`` for History-shaped results.

    ``query_samples`` exposes ``raw_total`` (all matching raw samples);
    ``stats`` exposes ``samples.count``.  A plain list/tuple is treated as a
    list of samples (useful for small fakes).  Other envelopes (events,
    params, sessions, segments) do not expose a sample count and are not
    constrained by ``max_query_samples``.
    """

    if isinstance(result, Mapping):
        observed = _count_value(result.get("raw_total"))
        if observed is not None:
            return "raw_total", observed
        samples = result.get("samples")
        if isinstance(samples, Mapping):
            observed = _count_value(samples.get("count"))
            if observed is not None:
                return "samples.count", observed
        if isinstance(samples, (list, tuple)):
            return "samples", len(samples)
        return None
    if isinstance(result, (list, tuple)):
        return "result", len(result)
    return None


def estimate_history_samples(history: Any, **query_params: Any) -> int | None:
    """Cheap preflight estimate of raw samples for a ``query_samples`` call.

    Uses only ``History.list_segments(..., verify="off")`` (an existing
    History API; ``history.py`` is not modified) and sums indexed
    ``samples`` counts over the matching segments.  It never parses MCAP.

    The estimate is intentionally conservative:

    * if sample-level filters are present (``var_key``, ``var_keys``,
      ``call_site``, ``source``, ``line``, or any ``from_*``/``to_*`` time
      bound), this returns ``None`` so the runner skips preflight rather
      than rejecting a narrowed query based on all-variable segment totals;
    * ``include_incomplete`` / ``include_corrupt`` / ``recordings_dir`` are
      forwarded to ``list_segments``; ``max_points`` / paging / ordering
      do not narrow raw samples and are ignored;
    * unindexed, active or legacy segments may report a stale/zero
      ``samples`` count, so the value is an estimate, not a hard upper
      bound.  The runner always re-checks the actual result when
      ``max_query_samples`` is set.
    """

    for key in ("var_key", "var_keys", "call_site", "source", "line",
                "from_ms", "to_ms", "from_us", "to_us"):
        if query_params.get(key) is not None:
            return None
    allowed = ("device_id", "build_id", "session_id",
               "include_incomplete", "include_corrupt", "recordings_dir")
    kwargs = {key: query_params[key] for key in allowed
              if query_params.get(key) is not None}
    total_samples = 0
    page = 1
    page_size = 500  # History.list_segments maximum page size
    while True:
        envelope = history.list_segments(**kwargs, verify="off",
                                        page=page, page_size=page_size)
        segments = envelope.get("segments") or []
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            count = _count_value(segment.get("samples"))
            if count:
                total_samples += count
        if not segments:
            break
        try:
            total_segments = int(envelope.get("total", 0))
        except (TypeError, ValueError):
            total_segments = 0
        if page * page_size >= total_segments:
            break
        page += 1
    return total_samples


# -- internal job -------------------------------------------------------------


class _Job:
    __slots__ = ("function", "args", "kwargs", "operation", "timeout",
                 "max_query_samples", "sample_probe", "waiter", "loop",
                 "state", "abandoned", "submitted_at", "started_at")

    def __init__(self, *, function: Callable[..., Any], args: tuple[Any, ...],
                 kwargs: dict[str, Any], operation: str, timeout: float | None,
                 max_query_samples: int | None,
                 sample_probe: Callable[..., Any] | None,
                 loop: asyncio.AbstractEventLoop, waiter: asyncio.Future):
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.operation = operation
        self.timeout = timeout
        self.max_query_samples = max_query_samples
        self.sample_probe = sample_probe
        self.waiter = waiter
        self.loop = loop
        self.state = _PENDING
        self.abandoned = False
        self.submitted_at = time.monotonic()
        self.started_at: float | None = None


# -- runner -------------------------------------------------------------------


class HistoryQueryRunner:
    """Async facade around a small bounded pool of History query workers.

    Parameters
    ----------
    max_workers:
        Number of worker threads (default 2; use 1 on a very small Edge box).
    max_queue:
        Maximum number of admitted-but-not-yet-running queries beyond the
        workers.  Total in-flight capacity is ``max_workers + max_queue``.
        ``0`` means "no waiting": a query is rejected as soon as all workers
        are busy.
    default_timeout:
        Per-query timeout in seconds used when ``run(..., timeout=...)`` is
        omitted.  Includes queue wait + execution.  ``None`` disables the
        default.  An explicit ``timeout=None`` per call also disables it.
    default_max_query_samples:
        Default ``max_query_samples`` budget; ``None`` (default) means the
        runner does not inspect result sample counts unless a budget is
        supplied per call.
    thread_name_prefix:
        Prefix for daemon worker thread names (for logs / debugging).

    The runner holds no History, Store or SQLite object.  Worker threads are
    daemon threads so a stuck History parse can never block interpreter
    exit; call :meth:`close` / :meth:`aclose` for an orderly shutdown.
    """

    def __init__(self, *, max_workers: int = DEFAULT_MAX_WORKERS,
                 max_queue: int = DEFAULT_MAX_QUEUE,
                 default_timeout: float | None = DEFAULT_TIMEOUT,
                 default_max_query_samples: int | None = DEFAULT_MAX_QUERY_SAMPLES,
                 thread_name_prefix: str = "history-query"):
        self.max_workers = _bounded_int(max_workers, "max_workers", minimum=1)
        self.max_queue = _bounded_int(max_queue, "max_queue", minimum=0)
        self.default_timeout = _timeout_value(default_timeout, "default_timeout",
                                              allow_none=True)
        self.default_max_query_samples = _sample_limit(
            default_max_query_samples, "default_max_query_samples")
        if not isinstance(thread_name_prefix, str) or not thread_name_prefix.strip():
            raise ValueError("thread_name_prefix 必须是非空字符串")
        self.thread_name_prefix = thread_name_prefix
        self._capacity = self.max_workers + self.max_queue
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: deque[_Job] = deque()
        self._active = 0
        self._closed = False
        self._counters = {
            "accepted": 0,
            "succeeded": 0,
            "failed": 0,
            "budget_exceeded": 0,
            "timed_out": 0,
            "cancelled": 0,
            "abandoned_running": 0,
            "rejected_queue_full": 0,
            "rejected_closed": 0,
            "closed_queued": 0,
        }
        self._threads: list[threading.Thread] = []
        for index in range(self.max_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"{thread_name_prefix}-{index + 1}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    # -- public introspection -------------------------------------------------

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def stats(self) -> dict[str, Any]:
        """A consistent snapshot of limits, occupancy and lifetime counters.

        ``succeeded`` / ``failed`` count worker executions (a query may still
        finish after its caller timed out or cancelled; that also increments
        ``abandoned_running``).  ``timed_out`` / ``cancelled`` count caller
        events; ``budget_exceeded`` is included in ``failed``.
        """

        with self._cond:
            snapshot = {
                "max_workers": self.max_workers,
                "max_queue": self.max_queue,
                "capacity": self._capacity,
                "active": self._active,
                "queued": len(self._jobs),
                "in_flight": self._active + len(self._jobs),
                "closed": self._closed,
                "workers_alive": sum(1 for thread in self._threads
                                     if thread.is_alive()),
            }
            snapshot.update(self._counters)
            return snapshot

    # -- async submission -----------------------------------------------------

    async def run(self, function: Callable[..., Any], *args: Any,
                  timeout: Any = _UNSET, max_query_samples: Any = _UNSET,
                  sample_probe: Callable[..., Any] | None = None,
                  **params: Any) -> Any:
        """Run ``function(*args, **params)`` on a worker and await its result.

        ``timeout`` / ``max_query_samples`` / ``sample_probe`` are reserved
        runner keywords; all other keywords are passed to ``function``
        untouched (History query parameters work as-is).  Omitting a budget
        uses the runner default; passing ``None`` explicitly disables that
        budget for this call.

        Raises:
            HistoryQueryQueueFull: no worker/queue slot is available.  The
                query is not queued and never runs.
            HistoryQueryClosed: the runner is closing/closed.
            HistoryQueryTimeout: the timeout elapsed before the worker
                delivered a result.  A still-queued query is removed before
                it runs; an already-running query continues in the background.
            QueryBudgetExceeded: ``max_query_samples`` was exceeded by the
                preflight estimate or by the returned sample count.
            BaseException: anything raised by ``function`` is re-raised
                unchanged (including a plain ``TimeoutError``).
            asyncio.CancelledError: if this coroutine is cancelled; a queued
                query is removed, a running one is left to finish and its
                result is discarded.
        """

        if not callable(function):
            raise TypeError("function 必须可调用")
        if inspect.iscoroutinefunction(function) or inspect.iscoroutinefunction(
                getattr(function, "__call__", None)):
            raise TypeError("run 只接受同步查询函数；异步函数请直接 await")
        if timeout is _UNSET:
            resolved_timeout = self.default_timeout
        else:
            resolved_timeout = _timeout_value(timeout, "timeout", allow_none=True)
        if max_query_samples is _UNSET:
            resolved_samples = self.default_max_query_samples
        else:
            resolved_samples = _sample_limit(max_query_samples, "max_query_samples")
        if sample_probe is not None and not callable(sample_probe):
            raise TypeError("sample_probe 必须可调用或 None")

        operation = _operation_name(function)
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future = loop.create_future()
        job = _Job(function=function, args=args, kwargs=params,
                   operation=operation, timeout=resolved_timeout,
                   max_query_samples=resolved_samples, sample_probe=sample_probe,
                   loop=loop, waiter=waiter)
        try:
            self._enqueue(job)
        except BaseException:
            if not waiter.done():
                waiter.cancel()
            raise

        if resolved_timeout is None:
            try:
                return await waiter
            except asyncio.CancelledError:
                self._abandon(job)
                self._bump("cancelled")
                raise

        try:
            done, _pending = await asyncio.wait({waiter}, timeout=resolved_timeout)
        except asyncio.CancelledError:
            self._abandon(job)
            self._bump("cancelled")
            raise
        if waiter in done:
            # Re-raises the query function's own exception unchanged.
            return waiter.result()

        elapsed = time.monotonic() - job.submitted_at
        self._abandon(job)
        self._bump("timed_out")
        raise HistoryQueryTimeout(operation=operation, timeout=resolved_timeout,
                                  elapsed=elapsed)

    # -- shutdown -------------------------------------------------------------

    def close(self, *, wait: bool = True, timeout: float | None = None) -> bool:
        """Stop accepting queries and wait for workers to exit.

        New submissions raise :class:`HistoryQueryClosed`.  Queued queries
        fail with :class:`HistoryQueryClosed` immediately; already-running
        queries are allowed to finish and still deliver their result to
        their awaiter.  ``timeout`` bounds only how long *this call* waits
        for worker threads (not a query timeout); it may be ``0``.  Returns
        ``True`` when all workers have exited, else ``False``.  Idempotent;
        never closes Store/History connections.
        """

        deadline = self._begin_close(timeout)
        if not wait:
            return self._stopped()
        current = threading.current_thread()
        for thread in list(self._threads):
            if thread is current:
                continue
            if deadline is None:
                thread.join()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                thread.join(remaining)
        return self._stopped()

    async def aclose(self, *, wait: bool = True,
                     timeout: float | None = None) -> bool:
        """Async variant of :meth:`close` that never blocks the event loop.

        Polls worker liveness with short ``asyncio.sleep`` yields while
        running queries finish.  Returns ``True`` if all workers exited
        within the grace period, else ``False`` (the runner is closed
        either way; call again later to wait for the stragglers).
        """

        deadline = self._begin_close(timeout)
        if not wait:
            return self._stopped()
        while True:
            if self._stopped():
                return True
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                await asyncio.sleep(min(0.005, remaining))
            else:
                await asyncio.sleep(0.005)

    def __enter__(self) -> "HistoryQueryRunner":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        self.close()
        return False

    async def __aenter__(self) -> "HistoryQueryRunner":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        await self.aclose()
        return False

    # -- internals ------------------------------------------------------------

    def _bump(self, name: str) -> None:
        with self._cond:
            self._counters[name] += 1

    def _enqueue(self, job: _Job) -> None:
        with self._cond:
            if self._closed:
                self._counters["rejected_closed"] += 1
                raise HistoryQueryClosed(operation=job.operation)
            in_flight = self._active + len(self._jobs)
            if in_flight >= self._capacity:
                self._counters["rejected_queue_full"] += 1
                raise HistoryQueryQueueFull(
                    operation=job.operation, max_workers=self.max_workers,
                    max_queue=self.max_queue, in_flight=in_flight)
            job.state = _PENDING
            self._jobs.append(job)
            self._counters["accepted"] += 1
            self._cond.notify()

    def _abandon(self, job: _Job) -> None:
        """Give up waiting for a job (timeout / cancellation; called on loop thread)."""

        with self._cond:
            state = job.state
            if state == _PENDING:
                try:
                    self._jobs.remove(job)
                except ValueError:
                    pass
                job.state = _CANCELLED
                self._cond.notify_all()
            elif state == _RUNNING:
                job.abandoned = True
                self._counters["abandoned_running"] += 1
            waiter = job.waiter
        if waiter is not None and not waiter.done():
            waiter.cancel()

    def _begin_close(self, timeout: float | None) -> float | None:
        grace = _wait_seconds(timeout, "timeout")
        deadline = None if grace is None else time.monotonic() + grace
        drained: list[_Job] = []
        with self._cond:
            self._closed = True
            if self._jobs:
                queued = list(self._jobs)
                self._jobs.clear()
                for job in queued:
                    if job.state == _PENDING:
                        job.state = _CANCELLED
                        drained.append(job)
                self._counters["closed_queued"] += len(drained)
            self._cond.notify_all()
        for job in drained:
            waiter = job.waiter
            if waiter is None or waiter.done():
                continue
            error = HistoryQueryClosed(operation=job.operation)

            def deliver(waiter: asyncio.Future = waiter,
                        error: HistoryQueryClosed = error) -> None:
                if not waiter.done():
                    waiter.set_exception(error)

            try:
                job.loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                pass  # event loop already closed; nobody is waiting
        return deadline

    def _stopped(self) -> bool:
        return all(not thread.is_alive() for thread in self._threads)

    def _worker_loop(self) -> None:
        while True:
            job: _Job | None = None
            with self._cond:
                while not self._jobs and not self._closed:
                    self._cond.wait()
                if not self._jobs:
                    break
                job = self._jobs.popleft()
                if job.state != _PENDING:
                    continue
                job.state = _RUNNING
                job.started_at = time.monotonic()
                self._active += 1
            try:
                self._execute(job)
            except BaseException as exc:  # pragma: no cover - defensive
                LOGGER.exception("history query worker 未捕获异常")
                try:
                    self._settle(job, error=exc)
                except BaseException:
                    pass
            finally:
                with self._cond:
                    self._active -= 1
                    self._cond.notify_all()
                job = None  # do not retain function/args/owner while idle

    def _execute(self, job: _Job) -> None:
        limit = job.max_query_samples
        try:
            if limit is not None and job.sample_probe is not None:
                estimated: int | None = None
                raw_estimate: Any = None
                try:
                    raw_estimate = job.sample_probe(*job.args, **job.kwargs)
                except Exception:
                    LOGGER.warning(
                        "History sample_probe 失败，跳过预检，改由结果检查约束：%s",
                        job.operation, exc_info=True)
                else:
                    estimated = _count_value(raw_estimate)
                    if raw_estimate is not None and estimated is None:
                        LOGGER.warning(
                            "History sample_probe 返回非负整数以外的值，已忽略：%r",
                            raw_estimate)
                if estimated is not None and estimated > limit:
                    raise QueryBudgetExceeded(
                        f"历史查询预检超出样本预算：估计 {estimated} > "
                        f"max_query_samples={limit}",
                        operation=job.operation, budget="max_query_samples",
                        limit=limit, observed=estimated, phase="preflight",
                        field="segments.samples")
            result = job.function(*job.args, **job.kwargs)
        except BaseException as exc:
            self._settle(job, error=exc)
            return

        if limit is not None:
            counted = _sample_count(result)
            if counted is not None:
                field, observed = counted
                if observed > limit:
                    self._settle(job, error=QueryBudgetExceeded(
                        f"历史查询超出样本预算：{field}={observed} > "
                        f"max_query_samples={limit}",
                        operation=job.operation, budget="max_query_samples",
                        limit=limit, observed=observed, phase="result",
                        field=field))
                    return
        self._settle(job, result=result)

    def _settle(self, job: _Job, *, result: Any = None,
                error: BaseException | None = None) -> None:
        with self._cond:
            if job.state == _FINISHED:
                return
            job.state = _FINISHED
            if error is None:
                self._counters["succeeded"] += 1
            else:
                self._counters["failed"] += 1
                if isinstance(error, QueryBudgetExceeded):
                    self._counters["budget_exceeded"] += 1
            abandoned = job.abandoned
            waiter = job.waiter
            loop = job.loop
        if abandoned or waiter is None or waiter.done():
            return

        def deliver() -> None:
            if waiter.done():
                return
            if error is not None:
                waiter.set_exception(error)
            else:
                waiter.set_result(result)

        try:
            loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            pass  # event loop already closed; drop the result
