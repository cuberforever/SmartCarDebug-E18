"""Tests for the bounded History query runner prototype.

Everything here uses fake query functions / fake History objects: no MCAP
files, serial ports, boards, network or FastAPI app are touched.  The
submitted functions are deliberately real blocking calls (``time.sleep`` /
``threading.Event.wait``) so the asyncio tests prove the event loop keeps
running while a query is in flight.
"""

from __future__ import annotations

import asyncio
import copy
import gc
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
import weakref


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.history import HistoryNotFoundError, HistoryValidationError  # noqa: E402
from smartcar_debug.history_query_runner import (  # noqa: E402
    DEFAULT_MAX_QUEUE,
    DEFAULT_MAX_QUERY_SAMPLES,
    DEFAULT_MAX_WORKERS,
    DEFAULT_TIMEOUT,
    HistoryQueryClosed,
    HistoryQueryQueueFull,
    HistoryQueryRunner,
    HistoryQueryTimeout,
    QueryBudgetExceeded,
    estimate_history_samples,
)


LOGGER_NAME = "smartcar_debug.history_query_runner"


async def wait_until(predicate, *, timeout=3.0, message="condition"):
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {message}")
        await asyncio.sleep(0.005)


class FakeSegmentHistory:
    """Only the one History method used by ``estimate_history_samples``."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def list_segments(self, **kwargs):
        self.calls.append(dict(kwargs))
        page = kwargs.get("page", 1)
        total = sum(len(items) for items in self.pages)
        segments = self.pages[page - 1] if 1 <= page <= len(self.pages) else []
        return {"segments": segments, "total": total}


class SampleEstimateTests(unittest.TestCase):
    """The optional preflight estimator is pure and does not parse MCAP."""

    def test_pages_with_history_max_page_size_and_forwards_only_segment_filters(self):
        pages = [
            [{"samples": 1}] * 500,
            [{"samples": 2}] * 500,
            [{"samples": 3}] * 200,
        ]
        history = FakeSegmentHistory(pages)
        estimate = estimate_history_samples(
            history,
            device_id="dev-1", build_id="build-1", session_id="s" * 32,
            include_incomplete=False, include_corrupt=False,
            recordings_dir="D:/recordings",
            # These do not narrow the raw sample set and must not be forwarded
            # to list_segments or disable the estimate.
            max_points=100, page=9, page_size=1, order="desc", ignored="x",
            # Explicit None means "no filter" and must not disable it either.
            var_key=None, var_keys=None, call_site=None, source=None, line=None,
            from_ms=None, to_ms=None, from_us=None, to_us=None,
        )
        self.assertEqual(estimate, 500 * 1 + 500 * 2 + 200 * 3)
        self.assertEqual([call["page"] for call in history.calls], [1, 2, 3])
        for call in history.calls:
            self.assertEqual(call["verify"], "off")
            self.assertEqual(call["page_size"], 500)
            self.assertEqual(call["device_id"], "dev-1")
            self.assertEqual(call["build_id"], "build-1")
            self.assertEqual(call["session_id"], "s" * 32)
            self.assertIs(call["include_incomplete"], False)
            self.assertIs(call["include_corrupt"], False)
            self.assertEqual(call["recordings_dir"], "D:/recordings")
            for key in ("max_points", "page_size", "order", "ignored",
                        "var_key", "var_keys", "call_site", "source", "line",
                        "from_ms", "to_ms", "from_us", "to_us"):
                if key == "page_size":
                    continue  # the helper always requests 500
                self.assertNotIn(key, call)

    def test_sample_level_filters_skip_preflight_instead_of_overestimating(self):
        cases = (
            {"var_key": "v1"},
            {"var_keys": ["v1", "v2"]},
            {"call_site": "app/main.c:10"},
            {"source": "app/main.c"},
            {"line": 10},
            {"from_ms": 0},
            {"to_ms": 1},
            {"from_us": 0},
            {"to_us": 1},
        )
        for params in cases:
            with self.subTest(params=params):
                history = FakeSegmentHistory([[{"samples": 4}]])
                self.assertIsNone(estimate_history_samples(history, **params))
                self.assertEqual(history.calls, [])

    def test_ignores_invalid_segment_counts_and_continues_paging(self):
        first = [
            {"samples": 3},
            {"samples": "bad"},
            {"samples": None},
            {"samples": True},
            {"samples": -2},
            {"samples": 0},
            {"nope": 1},
            "not-a-mapping",
        ] + [{"samples": 0}] * 492
        second = [{"samples": 5}]
        history = FakeSegmentHistory([first, second])
        self.assertEqual(estimate_history_samples(history), 8)
        self.assertEqual([call["page"] for call in history.calls], [1, 2])

    def test_empty_history_returns_zero(self):
        history = FakeSegmentHistory([])
        self.assertEqual(estimate_history_samples(history), 0)
        self.assertEqual(len(history.calls), 1)  # one empty page, then stop
        history = FakeSegmentHistory([[]])
        self.assertEqual(estimate_history_samples(history), 0)
        self.assertEqual(len(history.calls), 1)

    def test_list_segments_errors_are_not_swallowed_by_the_helper(self):
        class BrokenHistory:
            def list_segments(self, **kwargs):
                raise RuntimeError("db unavailable")

        with self.assertRaises(RuntimeError):
            estimate_history_samples(BrokenHistory())


class RunnerConfigTests(unittest.TestCase):
    def test_defaults_are_bounded_and_worker_count_is_one_or_two(self):
        self.assertEqual(DEFAULT_MAX_WORKERS, 2)
        self.assertIn(DEFAULT_MAX_WORKERS, (1, 2))
        self.assertEqual(DEFAULT_MAX_QUEUE, 8)
        self.assertEqual(DEFAULT_TIMEOUT, 15.0)
        self.assertIsNone(DEFAULT_MAX_QUERY_SAMPLES)
        runner = HistoryQueryRunner()
        try:
            snapshot = runner.stats()
            self.assertEqual(snapshot["max_workers"], 2)
            self.assertEqual(snapshot["max_queue"], 8)
            self.assertEqual(snapshot["capacity"], 10)
            self.assertEqual(snapshot["workers_alive"], 2)
            self.assertEqual(snapshot["in_flight"], 0)
            self.assertFalse(snapshot["closed"])
            self.assertEqual(runner.default_timeout, 15.0)
            self.assertIsNone(runner.default_max_query_samples)
            self.assertEqual(runner.capacity, 10)
        finally:
            self.assertTrue(runner.close())
        self.assertTrue(runner.closed)
        self.assertEqual(runner.stats()["workers_alive"], 0)

    def test_invalid_constructor_options_are_rejected(self):
        cases = (
            {"max_workers": 0},
            {"max_workers": -1},
            {"max_workers": True},
            {"max_workers": 1.5},
            {"max_workers": "2"},
            {"max_queue": -1},
            {"max_queue": True},
            {"max_queue": 1.5},
            {"default_timeout": 0},
            {"default_timeout": -1.0},
            {"default_timeout": float("nan")},
            {"default_timeout": float("inf")},
            {"default_timeout": True},
            {"default_timeout": "15"},
            {"default_max_query_samples": 0},
            {"default_max_query_samples": -3},
            {"default_max_query_samples": True},
            {"default_max_query_samples": 1.5},
            {"thread_name_prefix": ""},
            {"thread_name_prefix": "   "},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((TypeError, ValueError)):
                    HistoryQueryRunner(**kwargs)

    def test_sync_context_manager_closes_workers(self):
        runner = HistoryQueryRunner(max_workers=1)
        with runner as active:
            self.assertIs(active, runner)
            self.assertFalse(runner.closed)
            self.assertEqual(runner.stats()["workers_alive"], 1)
        self.assertTrue(runner.closed)
        self.assertEqual(runner.stats()["workers_alive"], 0)
        self.assertTrue(runner.close())  # idempotent


class RunnerAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._runners = []
        self._tasks = []
        self._gates = []

    def make_runner(self, **kwargs):
        runner = HistoryQueryRunner(**kwargs)
        self._runners.append(runner)
        return runner

    def track(self, task):
        self._tasks.append(task)
        return task

    def block(self):
        gate = threading.Event()
        self._gates.append(gate)
        return gate

    async def asyncTearDown(self):
        for gate in self._gates:
            gate.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for runner in self._runners:
            await runner.aclose(wait=True, timeout=3.0)


class RuntimeExceptionTests(RunnerAsyncTests):
    async def test_normal_result_is_unchanged_and_args_are_forwarded(self):
        runner = self.make_runner(max_workers=1)
        payload = {
            "samples": [{"var_key": "v1", "value": 3}],
            "total": 1, "raw_total": 1, "page": 1, "page_size": 100,
            "has_more": False, "series": [], "gaps": [],
            "range": {"first_us": None, "last_us": None},
        }
        seen = {}

        def query(*args, **kwargs):
            seen["args"] = args
            seen["kwargs"] = kwargs
            seen["thread"] = threading.get_ident()
            return payload

        result = await runner.run(query, 1, "two", session_id="s" * 32,
                                  var_keys=["v1"], max_points=50, page=2,
                                  include_incomplete=False)
        self.assertIs(result, payload)
        self.assertEqual(seen["args"], (1, "two"))
        self.assertEqual(seen["kwargs"], {
            "session_id": "s" * 32, "var_keys": ["v1"], "max_points": 50,
            "page": 2, "include_incomplete": False,
        })
        self.assertNotEqual(seen["thread"], threading.get_ident())

    async def test_invalid_per_call_budget_is_rejected_before_submission(self):
        runner = self.make_runner()
        called = []

        def query(**kwargs):
            called.append(kwargs)
            return "ok"

        cases = (
            {"timeout": 0},
            {"timeout": -0.1},
            {"timeout": float("nan")},
            {"timeout": float("inf")},
            {"timeout": True},
            {"timeout": "1"},
            {"max_query_samples": 0},
            {"max_query_samples": -1},
            {"max_query_samples": True},
            {"max_query_samples": 1.5},
            {"sample_probe": 7},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((TypeError, ValueError)):
                    await runner.run(query, **kwargs)
        with self.assertRaises(TypeError):
            await runner.run("not-callable")

        async def async_query(**kwargs):
            return "not supported on a worker thread"

        with self.assertRaises(TypeError):
            await runner.run(async_query)
        self.assertEqual(called, [])
        self.assertEqual(runner.stats()["accepted"], 0)
        self.assertEqual(runner.stats()["rejected_queue_full"], 0)

    async def test_query_runs_off_event_loop_and_loop_stays_responsive(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()
        ticks = 0

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            return {"raw_total": 1, "samples": [], "thread": threading.get_ident()}

        async def ticker(stop):
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        stop = asyncio.Event()
        ticker_task = self.track(asyncio.create_task(ticker(stop)))
        query_task = self.track(asyncio.create_task(runner.run(slow_query)))
        await wait_until(started.is_set, message="slow query start")
        await asyncio.sleep(0.08)
        self.assertFalse(query_task.done())
        self.assertGreaterEqual(ticks, 3)
        # Unrelated event-loop work still completes while the worker blocks.
        marker = await asyncio.wait_for(asyncio.sleep(0.01, result="loop-alive"), 1.0)
        self.assertEqual(marker, "loop-alive")
        release.set()
        result = await query_task
        stop.set()
        await ticker_task
        self.assertEqual(result["raw_total"], 1)
        self.assertNotEqual(result["thread"], threading.get_ident())

    async def test_query_exceptions_pass_through_unchanged(self):
        runner = self.make_runner(max_workers=1)
        custom = RuntimeError("custom query failure")
        missing = HistoryNotFoundError("找不到录制会话：x")
        invalid = HistoryValidationError("from_ms 不能大于 to_ms")
        plain = ValueError("plain value error")
        for error in (custom, missing, invalid, plain):
            with self.subTest(error=type(error).__name__):
                def query(**kwargs):
                    raise error

                with self.assertRaises(type(error)) as caught:
                    await runner.run(query, session_id="s")
                self.assertIs(caught.exception, error)
                self.assertNotIsInstance(caught.exception, QueryBudgetExceeded)
        snapshot = runner.stats()
        self.assertEqual(snapshot["failed"], 4)
        self.assertEqual(snapshot["budget_exceeded"], 0)
        self.assertEqual(snapshot["succeeded"], 0)

    async def test_query_raised_timeout_error_is_not_misclassified(self):
        runner = self.make_runner(max_workers=1)
        inner = TimeoutError("query-owned timeout, e.g. sqlite busy")

        def query(**kwargs):
            raise inner

        with self.assertRaises(TimeoutError) as caught:
            await runner.run(query, timeout=5.0)
        self.assertIs(caught.exception, inner)
        self.assertNotIsInstance(caught.exception, HistoryQueryTimeout)
        self.assertNotIsInstance(caught.exception, QueryBudgetExceeded)
        snapshot = runner.stats()
        self.assertEqual(snapshot["failed"], 1)
        self.assertEqual(snapshot["timed_out"], 0)
        self.assertEqual(snapshot["budget_exceeded"], 0)

    async def test_concurrent_queries_are_isolated_and_bounded(self):
        runner = self.make_runner(max_workers=2, max_queue=10)
        release = self.block()
        lock = threading.Lock()
        started = []
        active = 0
        max_active = 0

        def query(*, tag, payload, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                started.append(tag)
            release.wait(3.0)
            with lock:
                active -= 1
            return {"tag": tag, "payload": payload, "kwargs": kwargs,
                    "thread": threading.get_ident()}

        tasks = [
            self.track(asyncio.create_task(
                runner.run(query, tag=index, payload={"index": index},
                           session_id=f"s-{index}")))
            for index in range(6)
        ]
        await wait_until(
            lambda: len(started) == 2 and runner.stats()["queued"] == 4,
            message="two running and four queued")
        await asyncio.sleep(0.03)
        self.assertEqual(len(started), 2)
        self.assertLessEqual(max_active, 2)
        self.assertEqual(runner.stats()["active"], 2)
        self.assertEqual(runner.stats()["in_flight"], 6)
        release.set()
        results = await asyncio.gather(*tasks)
        self.assertEqual([item["tag"] for item in results], list(range(6)))
        self.assertEqual([item["payload"] for item in results],
                         [{"index": index} for index in range(6)])
        self.assertEqual([item["kwargs"] for item in results],
                         [{"session_id": f"s-{index}"} for index in range(6)])
        self.assertLessEqual(max_active, 2)
        self.assertEqual(len({item["thread"] for item in results}), 2)
        self.assertNotIn(threading.get_ident(),
                         {item["thread"] for item in results})
        snapshot = runner.stats()
        self.assertEqual(snapshot["succeeded"], 6)
        self.assertEqual(snapshot["active"], 0)
        self.assertEqual(snapshot["queued"], 0)

    async def test_runner_does_not_retain_or_close_query_owner(self):
        runner = self.make_runner(max_workers=1)
        # Real History opens a per-thread companion connection via _conn();
        # this fake uses one shared in-memory connection (the runner must
        # neither own nor close it).
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(connection.close)
        connection.execute("create table t(x)")
        connection.execute("insert into t values (1)")
        connection.commit()
        close_calls = {"history": 0}

        class FakeHistory:
            def __init__(self, db):
                self.db = db

            def query_samples(self, **kwargs):
                value = self.db.execute("select count(*) from t").fetchone()[0]
                return {"raw_total": value, "samples": [], "kwargs": dict(kwargs)}

            def close(self):
                close_calls["history"] += 1
                self.db.close()

        history = FakeHistory(connection)
        result = await runner.run(history.query_samples, session_id="s")
        self.assertEqual(result["raw_total"], 1)
        self.assertEqual(result["kwargs"], {"session_id": "s"})
        self.assertEqual(close_calls, {"history": 0})

        owner = weakref.ref(history)
        del history
        gc.collect()
        await asyncio.sleep(0.02)
        self.assertIsNone(owner(), "runner retained the query owner after completion")
        # Runner close must not close the caller-owned SQLite connection.
        self.assertEqual(connection.execute("select count(*) from t").fetchone()[0], 1)
        self.assertTrue(await runner.aclose(wait=True, timeout=1.0))
        self.assertEqual(runner.stats()["workers_alive"], 0)
        self.assertEqual(close_calls["history"], 0)
        self.assertEqual(connection.execute("select count(*) from t").fetchone()[0], 1)

    async def test_runner_defaults_apply_and_explicit_none_disables_them(self):
        runner = self.make_runner(max_workers=2, default_timeout=0.06,
                                  default_max_query_samples=2)

        def slow_query(**kwargs):
            time.sleep(0.15)
            return {"raw_total": 1, "samples": []}

        with self.assertRaises(HistoryQueryTimeout):
            await runner.run(slow_query)
        # timeout=None disables the runner default for this call.
        result = await runner.run(slow_query, timeout=None)
        self.assertEqual(result["raw_total"], 1)

        def big_query(**kwargs):
            return {"raw_total": 3, "samples": []}

        with self.assertRaises(QueryBudgetExceeded) as caught:
            await runner.run(big_query, timeout=None)
        self.assertEqual((caught.exception.budget, caught.exception.limit,
                          caught.exception.observed),
                         ("max_query_samples", 2, 3))
        # max_query_samples=None disables the default sample budget.
        self.assertEqual(
            (await runner.run(big_query, timeout=None,
                              max_query_samples=None))["raw_total"], 3)


class QueueTimeoutCancelTests(RunnerAsyncTests):
    async def test_zero_queue_rejects_as_soon_as_all_workers_are_busy(self):
        runner = self.make_runner(max_workers=1, max_queue=0)
        started = threading.Event()
        release = self.block()

        def query(**kwargs):
            started.set()
            release.wait(3.0)
            return "ok"

        task = self.track(asyncio.create_task(runner.run(query)))
        await wait_until(started.is_set, message="worker busy")
        with self.assertRaises(HistoryQueryQueueFull) as caught:
            await runner.run(query)
        self.assertEqual(caught.exception.to_dict()["in_flight"], 1)
        snapshot = runner.stats()
        self.assertEqual(snapshot["active"], 1)
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(snapshot["accepted"], 1)
        self.assertEqual(snapshot["rejected_queue_full"], 1)
        release.set()
        self.assertEqual(await task, "ok")

    async def test_queue_full_rejects_immediately_with_structured_error(self):
        runner = self.make_runner(max_workers=1, max_queue=1)
        started = threading.Event()
        release = self.block()
        ran = []

        def query(*, tag, **kwargs):
            ran.append(tag)
            if tag == "running":
                started.set()
                release.wait(3.0)
            return tag

        first = self.track(asyncio.create_task(runner.run(query, tag="running")))
        await wait_until(started.is_set, message="running query start")
        queued = self.track(asyncio.create_task(runner.run(query, tag="queued")))
        await wait_until(lambda: runner.stats()["queued"] == 1,
                         message="queued query")
        with self.assertRaises(HistoryQueryQueueFull) as caught:
            await runner.run(query, tag="rejected")
        exc = caught.exception
        self.assertEqual((exc.max_workers, exc.max_queue, exc.in_flight), (1, 1, 2))
        data = exc.to_dict()
        self.assertEqual(data["code"], "history_query_queue_full")
        self.assertEqual(data["max_workers"], 1)
        self.assertEqual(data["max_queue"], 1)
        self.assertEqual(data["in_flight"], 2)
        self.assertIn("query", data["operation"])
        self.assertIn("message", data)
        self.assertEqual(runner.stats()["rejected_queue_full"], 1)
        release.set()
        self.assertEqual(await first, "running")
        self.assertEqual(await queued, "queued")
        self.assertEqual(ran, ["running", "queued"])  # rejected never ran
        self.assertEqual(await runner.run(query, tag="after"), "after")
        self.assertEqual(ran, ["running", "queued", "after"])

    async def test_timeout_raises_timeout_budget_and_worker_recovers(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            return {"raw_total": 999, "samples": []}

        task = self.track(asyncio.create_task(
            runner.run(slow_query, session_id="slow", timeout=0.08)))
        await wait_until(started.is_set, message="slow query start")
        with self.assertRaises(HistoryQueryTimeout) as caught:
            await task
        exc = caught.exception
        self.assertIsInstance(exc, QueryBudgetExceeded)
        self.assertIsInstance(exc, TimeoutError)
        self.assertEqual(exc.budget, "timeout")
        self.assertEqual(exc.limit, 0.08)
        self.assertGreaterEqual(exc.observed, 0.08 * 0.9)
        self.assertEqual(exc.phase, "wait")
        self.assertIn("slow_query", exc.operation)
        data = exc.to_dict()
        self.assertEqual(data["code"], "query_budget_exceeded")
        self.assertEqual(data["budget"], "timeout")
        self.assertEqual(data["phase"], "wait")
        self.assertIn("timeout", data)
        self.assertIn("elapsed", data)
        self.assertIn("message", data)

        # The timer cannot kill a Python thread: the worker is still occupied
        # and the query is marked abandoned; its eventual result is discarded.
        snapshot = runner.stats()
        self.assertEqual(snapshot["timed_out"], 1)
        self.assertEqual(snapshot["abandoned_running"], 1)
        self.assertEqual(snapshot["active"], 1)
        release.set()
        await wait_until(lambda: runner.stats()["active"] == 0,
                         message="abandoned query finish")
        self.assertEqual(runner.stats()["succeeded"], 1)
        self.assertEqual(await runner.run(lambda **kwargs: "recovered"), "recovered")

    async def test_timeout_while_queued_never_runs_query(self):
        runner = self.make_runner(max_workers=1, max_queue=2)
        started = threading.Event()
        release = self.block()
        second_calls = []

        def first(**kwargs):
            started.set()
            release.wait(3.0)
            return "first"

        def second(**kwargs):
            second_calls.append(kwargs)
            return "second"

        first_task = self.track(asyncio.create_task(runner.run(first)))
        await wait_until(started.is_set, message="first query start")
        second_task = self.track(asyncio.create_task(
            runner.run(second, timeout=0.1, session_id="queued")))
        await wait_until(lambda: runner.stats()["queued"] == 1,
                         message="second query queued")
        with self.assertRaises(HistoryQueryTimeout) as caught:
            await second_task
        self.assertGreaterEqual(caught.exception.observed, 0.1 * 0.9)
        self.assertEqual(caught.exception.phase, "wait")
        self.assertEqual(runner.stats()["queued"], 0)
        self.assertEqual(runner.stats()["active"], 1)
        self.assertEqual(runner.stats()["timed_out"], 1)
        self.assertEqual(runner.stats()["abandoned_running"], 0)
        release.set()
        self.assertEqual(await first_task, "first")
        self.assertEqual(second_calls, [])  # queued timeout removed the job
        self.assertEqual(runner.stats()["accepted"], 2)
        self.assertEqual(runner.stats()["succeeded"], 1)

    async def test_cancel_running_query_marks_abandoned_and_worker_recovers(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()
        finished = []

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            finished.append("done")
            return "slow"

        task = self.track(asyncio.create_task(runner.run(slow_query)))
        await wait_until(started.is_set, message="slow query start")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        snapshot = runner.stats()
        self.assertEqual(snapshot["cancelled"], 1)
        self.assertEqual(snapshot["abandoned_running"], 1)
        self.assertEqual(snapshot["timed_out"], 0)
        self.assertEqual(snapshot["active"], 1)
        release.set()
        await wait_until(lambda: runner.stats()["active"] == 0 and bool(finished),
                         message="cancelled query cleanup")
        self.assertEqual(await runner.run(lambda **kwargs: "next"), "next")

    async def test_cancel_queued_query_never_runs_and_frees_capacity(self):
        runner = self.make_runner(max_workers=1, max_queue=1)
        started = threading.Event()
        release = self.block()
        ran = []

        def query(*, tag, **kwargs):
            ran.append(tag)
            if tag == "running":
                started.set()
                release.wait(3.0)
            return tag

        first = self.track(asyncio.create_task(runner.run(query, tag="running")))
        await wait_until(started.is_set, message="running query start")
        cancelled = self.track(asyncio.create_task(runner.run(query, tag="q1")))
        await wait_until(lambda: runner.stats()["queued"] == 1,
                         message="q1 queued")
        with self.assertRaises(HistoryQueryQueueFull):
            await runner.run(query, tag="overflow")
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        await wait_until(lambda: runner.stats()["queued"] == 0,
                         message="cancelled queued job removed")
        replacement = self.track(asyncio.create_task(runner.run(query, tag="q2")))
        await wait_until(lambda: runner.stats()["queued"] == 1,
                         message="replacement queued")
        release.set()
        self.assertEqual(await first, "running")
        self.assertEqual(await replacement, "q2")
        self.assertEqual(ran, ["running", "q2"])
        snapshot = runner.stats()
        self.assertEqual(snapshot["cancelled"], 1)
        self.assertEqual(snapshot["rejected_queue_full"], 1)


class BudgetTests(RunnerAsyncTests):
    async def test_result_budget_exceeded_is_structured_and_input_is_untouched(self):
        runner = self.make_runner()
        payload = {
            "samples": [{"v": 1}, {"v": 2}, {"v": 3}],
            "total": 3, "raw_total": 6, "page": 1, "page_size": 500,
            "has_more": False,
        }
        before = copy.deepcopy(payload)

        def query(**kwargs):
            return payload

        with self.assertRaises(QueryBudgetExceeded) as caught:
            await runner.run(query, max_query_samples=5)
        exc = caught.exception
        self.assertEqual(exc.budget, "max_query_samples")
        self.assertEqual(exc.limit, 5)
        self.assertEqual(exc.observed, 6)
        self.assertEqual(exc.phase, "result")
        self.assertEqual(exc.field, "raw_total")
        self.assertIn("query", exc.operation or "")
        data = exc.to_dict()
        self.assertEqual(data["code"], "query_budget_exceeded")
        self.assertEqual(data["budget"], "max_query_samples")
        self.assertEqual((data["limit"], data["observed"], data["field"],
                          data["phase"]), (5, 6, "raw_total", "result"))
        self.assertIn("message", data)
        self.assertEqual(payload, before)  # never mutated / truncated
        snapshot = runner.stats()
        self.assertEqual(snapshot["budget_exceeded"], 1)
        self.assertEqual(snapshot["failed"], 1)
        self.assertEqual(snapshot["succeeded"], 0)

    async def test_result_budget_within_limit_returns_original_object(self):
        runner = self.make_runner()
        payload = {"samples": [1, 2], "total": 2, "raw_total": 5, "page": 1}
        result = await runner.run(lambda **kwargs: payload, max_query_samples=5)
        self.assertIs(result, payload)
        self.assertEqual(runner.stats()["succeeded"], 1)
        self.assertEqual(runner.stats()["budget_exceeded"], 0)

    async def test_result_budget_extracts_history_sample_counts(self):
        runner = self.make_runner()
        cases = (
            ({"raw_total": 9, "samples": []}, 8, "raw_total", 9),
            ({"samples": {"count": 8}, "sessions": {}}, 7, "samples.count", 8),
            ({"samples": [1, 2, 3]}, 2, "samples", 3),
            ([1, 2, 3, 4], 3, "result", 4),
        )
        for payload, limit, field, observed in cases:
            with self.subTest(field=field):
                with self.assertRaises(QueryBudgetExceeded) as caught:
                    await runner.run(lambda **kwargs: payload,
                                     max_query_samples=limit)
                exc = caught.exception
                self.assertEqual((exc.phase, exc.field, exc.observed, exc.limit),
                                 ("result", field, observed, limit))
        self.assertEqual(runner.stats()["budget_exceeded"], 4)

    async def test_preflight_rejects_before_query_runs(self):
        runner = self.make_runner()
        query_calls = []
        probe_calls = []

        def query(**kwargs):
            query_calls.append(kwargs)
            return {"raw_total": 999, "samples": []}

        def probe(**kwargs):
            probe_calls.append(kwargs)
            return 25

        with self.assertRaises(QueryBudgetExceeded) as caught:
            await runner.run(query, session_id="s", var_key="v1",
                             max_query_samples=10, sample_probe=probe)
        exc = caught.exception
        self.assertEqual(exc.phase, "preflight")
        self.assertEqual(exc.budget, "max_query_samples")
        self.assertEqual((exc.limit, exc.observed, exc.field),
                         (10, 25, "segments.samples"))
        self.assertEqual(query_calls, [])  # the expensive function never ran
        self.assertEqual(probe_calls, [{"session_id": "s", "var_key": "v1"}])
        snapshot = runner.stats()
        self.assertEqual(snapshot["budget_exceeded"], 1)
        self.assertEqual(snapshot["failed"], 1)
        self.assertEqual(snapshot["succeeded"], 0)

    async def test_preflight_under_budget_falls_back_to_result_check(self):
        runner = self.make_runner()
        calls = []
        payload = {"raw_total": 12, "samples": []}

        def query(**kwargs):
            calls.append(kwargs)
            return payload

        with self.assertRaises(QueryBudgetExceeded) as caught:
            await runner.run(query, session_id="s", max_query_samples=10,
                             sample_probe=lambda **kwargs: 2)
        exc = caught.exception
        self.assertEqual((exc.phase, exc.field, exc.observed),
                         ("result", "raw_total", 12))
        self.assertEqual(calls, [{"session_id": "s"}])

        calls.clear()
        result = await runner.run(query, session_id="s", max_query_samples=12,
                                  sample_probe=lambda **kwargs: 2)
        self.assertIs(result, payload)
        self.assertEqual(len(calls), 1)

    async def test_probe_failure_falls_back_to_result_check(self):
        runner = self.make_runner()
        calls = []

        def broken_probe(**kwargs):
            raise RuntimeError("probe cannot read the index")

        def small_query(**kwargs):
            calls.append("small")
            return {"raw_total": 5, "samples": []}

        def big_query(**kwargs):
            calls.append("big")
            return {"raw_total": 50, "samples": []}

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            result = await runner.run(small_query, session_id="s",
                                      max_query_samples=10,
                                      sample_probe=broken_probe)
        self.assertEqual(result["raw_total"], 5)
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            with self.assertRaises(QueryBudgetExceeded) as caught:
                await runner.run(big_query, session_id="s",
                                 max_query_samples=10,
                                 sample_probe=broken_probe)
        self.assertEqual(caught.exception.phase, "result")
        self.assertEqual(caught.exception.observed, 50)
        self.assertEqual(calls, ["small", "big"])
        self.assertEqual(runner.stats()["succeeded"], 1)
        self.assertEqual(runner.stats()["budget_exceeded"], 1)

    async def test_probe_invalid_return_value_is_ignored(self):
        runner = self.make_runner()
        calls = []

        def query(**kwargs):
            calls.append(kwargs)
            return {"raw_total": 3, "samples": []}

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            result = await runner.run(query, max_query_samples=10,
                                      sample_probe=lambda **kwargs: True)
        self.assertEqual(result["raw_total"], 3)
        self.assertEqual(len(calls), 1)
        # A probe returning None simply skips preflight, without a warning.
        result = await runner.run(query, max_query_samples=10,
                                  sample_probe=lambda **kwargs: None)
        self.assertEqual(result["raw_total"], 3)

    async def test_sample_budget_is_not_applied_when_not_configured(self):
        runner = self.make_runner()
        payload = {"raw_total": 10 ** 9, "samples": [], "total": 10 ** 9}
        result = await runner.run(lambda **kwargs: payload, session_id="s")
        self.assertIs(result, payload)
        self.assertEqual(runner.stats()["succeeded"], 1)
        self.assertEqual(runner.stats()["budget_exceeded"], 0)


class ShutdownTests(RunnerAsyncTests):
    async def test_close_rejects_new_queries_and_is_idempotent(self):
        runner = self.make_runner(max_workers=1, max_queue=1)
        self.assertTrue(runner.close())
        self.assertTrue(runner.closed)
        self.assertTrue(runner.close())  # idempotent
        self.assertTrue(await runner.aclose(wait=True, timeout=1.0))
        self.assertEqual(runner.stats()["workers_alive"], 0)
        with self.assertRaises(HistoryQueryClosed) as caught:
            await runner.run(lambda **kwargs: "never")
        exc = caught.exception
        self.assertEqual(exc.to_dict()["code"], "history_query_closed")
        self.assertIn("lambda", exc.operation or "")
        self.assertIn("已关闭", str(exc))
        snapshot = runner.stats()
        self.assertEqual(snapshot["rejected_closed"], 1)
        self.assertEqual(snapshot["accepted"], 0)
        self.assertTrue(snapshot["closed"])

    async def test_aclose_fails_queued_but_lets_running_finish(self):
        runner = self.make_runner(max_workers=1, max_queue=1)
        started = threading.Event()
        release = self.block()
        queued_ran = []

        def running(**kwargs):
            started.set()
            release.wait(3.0)
            return "running-result"

        def queued(**kwargs):
            queued_ran.append(kwargs)
            return "queued-result"

        running_task = self.track(asyncio.create_task(runner.run(running)))
        await wait_until(started.is_set, message="running query start")
        queued_task = self.track(asyncio.create_task(runner.run(queued)))
        await wait_until(lambda: runner.stats()["queued"] == 1,
                         message="queued query")
        close_task = self.track(asyncio.create_task(
            runner.aclose(wait=True, timeout=2.0)))
        await wait_until(lambda: runner.closed, message="runner closed")
        with self.assertRaises(HistoryQueryClosed) as caught:
            await queued_task
        self.assertEqual(caught.exception.to_dict()["code"],
                         "history_query_closed")
        with self.assertRaises(HistoryQueryClosed):
            await runner.run(queued)
        self.assertFalse(close_task.done())  # waiting for the running query
        release.set()
        self.assertEqual(await running_task, "running-result")
        self.assertTrue(await close_task)
        self.assertEqual(queued_ran, [])
        snapshot = runner.stats()
        self.assertEqual(snapshot["closed_queued"], 1)
        self.assertEqual(snapshot["active"], 0)
        self.assertEqual(snapshot["workers_alive"], 0)
        self.assertTrue(snapshot["closed"])

    async def test_aclose_does_not_block_event_loop_while_waiting(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()
        ticks = 0

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            return "done"

        query_task = self.track(asyncio.create_task(runner.run(slow_query)))
        await wait_until(started.is_set, message="slow query start")
        close_task = self.track(asyncio.create_task(
            runner.aclose(wait=True, timeout=2.0)))

        async def ticker():
            nonlocal ticks
            while not close_task.done():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = self.track(asyncio.create_task(ticker()))
        await asyncio.sleep(0.08)
        self.assertFalse(close_task.done())
        self.assertTrue(runner.closed)
        self.assertGreaterEqual(ticks, 3)
        release.set()
        self.assertTrue(await close_task)
        self.assertEqual(await query_task, "done")
        await ticker_task
        self.assertEqual(runner.stats()["workers_alive"], 0)

    async def test_aclose_grace_timeout_returns_false_then_can_wait_again(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            return "eventually"

        query_task = self.track(asyncio.create_task(runner.run(slow_query)))
        await wait_until(started.is_set, message="slow query start")
        self.assertFalse(await runner.aclose(wait=True, timeout=0.05))
        self.assertTrue(runner.closed)
        with self.assertRaises(HistoryQueryClosed):
            await runner.run(lambda **kwargs: "never")
        release.set()
        # A running query admitted before close still delivers to its awaiter.
        self.assertEqual(await query_task, "eventually")
        self.assertTrue(await runner.aclose(wait=True, timeout=2.0))
        self.assertEqual(runner.stats()["workers_alive"], 0)

    async def test_aclose_wait_false_returns_without_killing_running_query(self):
        runner = self.make_runner(max_workers=1)
        started = threading.Event()
        release = self.block()

        def slow_query(**kwargs):
            started.set()
            release.wait(3.0)
            return "late-but-delivered"

        query_task = self.track(asyncio.create_task(runner.run(slow_query)))
        await wait_until(started.is_set, message="slow query start")
        self.assertFalse(await runner.aclose(wait=False))
        self.assertTrue(runner.closed)
        with self.assertRaises(HistoryQueryClosed):
            await runner.run(lambda **kwargs: "never")
        release.set()
        self.assertEqual(await query_task, "late-but-delivered")
        self.assertTrue(await runner.aclose(wait=True, timeout=2.0))
        self.assertEqual(runner.stats()["workers_alive"], 0)

    async def test_async_context_manager_closes_and_rejects_new_queries(self):
        runner = self.make_runner(max_workers=1)
        async with runner as active:
            self.assertIs(active, runner)
            self.assertFalse(runner.closed)
            self.assertEqual(await runner.run(lambda **kwargs: 7), 7)
        self.assertTrue(runner.closed)
        self.assertEqual(runner.stats()["workers_alive"], 0)
        with self.assertRaises(HistoryQueryClosed):
            await runner.run(lambda **kwargs: 8)


if __name__ == "__main__":
    unittest.main()
