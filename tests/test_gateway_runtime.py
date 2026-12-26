"""Service lifetime, bounded recording queries and hot-path responsiveness."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))

from smartcar_debug.app import create_app
from smartcar_debug.history_query_runner import HistoryQueryRunner
from smartcar_debug.settings import Settings


class GatewayLifetimeTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.app = create_app(Settings(data_dir=Path(tmp), demo=True, retention_enabled=False))

    def test_startup_error_closes_owner_connection(self):
        with patch("smartcar_debug.runtime.recover_deletions", side_effect=ValueError("injected error")):
            with self.assertRaisesRegex(ValueError, "injected error"), TestClient(self.app):
                self.fail("startup must fail")
        with self.assertRaises(sqlite3.ProgrammingError):
            self.app.state.store.db.execute("SELECT 1")
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/api/v1/health").status_code, 200)

    def test_slow_query_does_not_block_status_or_grow_an_unbounded_queue(self):
        entered, release = threading.Event(), threading.Event()
        connections = []
        with TestClient(self.app) as client:
            state = self.app.state
            history = state.bench.history
            release_db = history.release_thread_connection
            self.assertIsNone(state.history_queries)
            state.history_queries = HistoryQueryRunner(max_workers=1, max_queue=0, default_timeout=None)
            runner = state.history_queries

            def slow_query(**kwargs):
                history._conn().execute("SELECT 1")
                entered.set()
                if not release.wait(6):
                    raise AssertionError("Event loop blocked on a history query")
                return {"samples": [], "total": 0}

            def cleanup():
                connections.append((threading.get_ident(), getattr(history._local, "connection", None)))
                release_db()

            with patch.object(history, "query_samples", slow_query), \
                    patch.object(history, "release_thread_connection", cleanup), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(client.get, "/api/v1/history/samples")
                try:
                    self.assertTrue(entered.wait(4))
                    latest = pool.submit(client.get, "/api/v1/latest").result(timeout=3)
                    self.assertEqual(latest.status_code, 200)
                    overloaded = client.get("/api/v1/history/stats")
                    self.assertEqual(overloaded.status_code, 503)
                    self.assertEqual(overloaded.headers["retry-after"], "1")
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                self.assertEqual(pending.result(timeout=4).json(), {"samples": [], "total": 0})
            self.assertEqual(len(connections), 1)
            self.assertNotEqual(connections[0][0], history._owner)
            self.assertIsInstance(connections[0][1], sqlite3.Connection)
            self.assertEqual(client.get("/api/v1/history/sessions").status_code, 200)
        self.assertTrue(runner.close(timeout=0))

    def test_failed_worker_query_preserves_error_mapping_and_recovers(self):
        with TestClient(self.app) as client:
            bad = client.get("/api/v1/history/samples?page=0")
            self.assertEqual(bad.status_code, 422)
            self.assertEqual(client.get("/api/v1/history/sessions").status_code, 200)
            self.assertEqual(client.get("/api/v1/history/sessions/missing").status_code, 404)


if __name__ == "__main__":
    unittest.main()
