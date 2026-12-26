"""Real-app integration tests for the wired variable-annotation HTTP API.

Every case below starts the real ``create_app(Settings(...))`` against a
temporary data directory and talks HTTP through ``TestClient``.  No serial
port, real data directory, network socket, E18 firmware or external model is
touched.  Host loopback, Host cross-origin rejection, Edge pairing (as in
``tests/test_p0_gateway.py``: ``TestClient`` with an ``https`` base URL and a
non-loopback peer) and Edge loopback are covered; a real TLS socket is not.

Windows cleanup: SQLite companion connections opened by ``TestClient``/anyio
worker threads keep the temporary database files locked until those threads
have ended and the connections are collected.  ``GatewayCase`` therefore
closes the client first, runs ``gc.collect()`` and only then removes the
temporary directory.
"""

from __future__ import annotations

import gc
from hashlib import sha256
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

warnings.filterwarnings(
    "ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*",
)
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.annotations import (  # noqa: E402
    META_TABLE,
    RECORD_KEYS,
    REVISION_TABLE,
    TABLE,
    TAG_TABLE,
    VariableAnnotations,
)
from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.mock import demo_index  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402

PREFIX = "/api/v1/annotations"
PAIR_NAME = "pc"
PAIR_TOKEN = "annotation-integration-pair-token"
PAIR_HASH = sha256(PAIR_TOKEN.encode("utf-8")).hexdigest()
AUTH = {"Authorization": f"Bearer {PAIR_TOKEN}"}
REMOTE_CLIENT = {"base_url": "https://testserver", "client": ("203.0.113.10", 50000)}

# Demo indexes created by the real host app in demo mode (two builds).  The
# tests use real variable keys from those indexes so search/file/variable
# metadata goes through the Store's idx table exactly as in production.
DEMO_A = demo_index("demo-a")
DEMO_B = demo_index("demo-b")
BUILD_A = DEMO_A["build_id"]
BUILD_B = DEMO_B["build_id"]
_VARS_A = {row["name"]: row for row in DEMO_A["variables"]}
SPEED = _VARS_A["speed"]
KP = _VARS_A["speed_pid.kp"]
TAPS = _VARS_A["s_fir.numTaps"]
SPEED_KEY = SPEED["key"]
KP_KEY = KP["key"]
TAPS_KEY = TAPS["key"]
ORPHAN_KEY = "f" * 32
ALL_ANNOTATED = {
    (BUILD_A, SPEED_KEY), (BUILD_A, KP_KEY), (BUILD_A, TAPS_KEY), (BUILD_B, SPEED_KEY),
}

SUGGEST_VAR = {
    "key": SPEED_KEY,
    "name": "speed",
    "file": "demo.c",
    "type_name": "unsigned",
    "line": 4,
    "build_id": BUILD_A,
}
SUGGEST_SOURCE = (
    "// 左轮实际速度\n"
    "// 单位: m/s\n"
    "// 范围: -5~5\n"
    "float speed = 0.0f;\n"
)


def annotation_url(build_id, var_key, suffix=""):
    return f"{PREFIX}/{build_id}/{var_key}{suffix}"


def table_counts(db_path):
    """Read the four annotation tables through a short-lived connection."""

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (TABLE, TAG_TABLE, REVISION_TABLE, META_TABLE)
        }
    finally:
        conn.close()


def core_snapshot(db_path):
    """State + index metadata that annotation traffic must never modify."""

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        state = conn.execute("SELECT key, value FROM state ORDER BY key").fetchall()
        indexes = conn.execute(
            "SELECT digest, artifact, parser, build_id, body, source FROM idx ORDER BY digest"
        ).fetchall()
        return state, indexes
    finally:
        conn.close()


def edge_settings(data_dir, *, demo=False):
    return Settings(
        mode="edge",
        listen="127.0.0.1",
        port=8877,
        data_dir=data_dir,
        name="annotation-edge",
        edge_id="annotation-edge",
        demo=demo,
        serial_port="",
        pairing={PAIR_NAME: PAIR_HASH},
    )


class GatewayCase(unittest.TestCase):
    """Starts real apps on private temporary directories and cleans them up."""

    maxDiff = None

    def start_gateway(self, settings_factory, **client_options):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        settings = settings_factory(Path(temporary.name))
        app = create_app(settings)
        client = TestClient(app, raise_server_exceptions=False, **client_options)
        client.__enter__()
        self.addCleanup(self._release_gateway, client, app)
        return app, client, Path(settings.data_dir)

    def _release_gateway(self, client, app):
        try:
            client.__exit__(None, None, None)
        finally:
            for name, value in (("client", client), ("app", app)):
                if getattr(self, name, None) is value:
                    setattr(self, name, None)
            del app, client
            # Windows: collect SQLite companion connections left by the
            # TestClient/anyio worker threads before TemporaryDirectory cleanup.
            for _ in range(3):
                gc.collect()
                time.sleep(0.05)

    def record_body(self, **overrides):
        record = {
            "display_name": "左轮实际速度",
            "description": "左侧编码器测量的实际轮速，前进为正",
            "unit": "m/s",
            "range": {"min": -5, "max": 5},
            "enum_labels": {"0": "IDLE", "1": "RUN"},
            "tags": ["速度", "左轮", "编码器"],
        }
        record.update(overrides)
        return record

    def put_record(self, client, var_key=SPEED_KEY, *, build_id=BUILD_A,
                   expected_revision=0, headers=None, **overrides):
        body = self.record_body(**overrides)
        if expected_revision is not None:
            body["expected_revision"] = expected_revision
        return client.put(annotation_url(build_id, var_key), json=body, headers=headers)


class HostGatewayCase(GatewayCase):
    """Real host app with two demo devices/indexes and a loopback TestClient."""

    def setUp(self):
        self.app, self.client, self.data_dir = self.start_gateway(
            lambda root: Settings(mode="host", data_dir=root / "host", demo=True),
        )
        self.db_path = self.data_dir / "gateway.sqlite3"

    def create(self, var_key=SPEED_KEY, *, build_id=BUILD_A, expected_revision=0, **overrides):
        return self.put_record(
            self.client, var_key, build_id=build_id, expected_revision=expected_revision,
            **overrides,
        )

    def get_record(self, var_key=SPEED_KEY, *, build_id=BUILD_A):
        return self.client.get(annotation_url(build_id, var_key))

    def history(self, var_key=SPEED_KEY, *, build_id=BUILD_A):
        response = self.client.get(annotation_url(build_id, var_key, "/revisions"))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["items"]

    def keys_for(self, **params):
        response = self.client.get(PREFIX, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"items", "total", "limit", "offset", "has_more"})
        pairs = {
            (item["annotation"]["build_id"], item["annotation"]["var_key"])
            for item in body["items"]
        }
        return body, pairs


# ---------------------------------------------------------------------------
# Registration before startup + health/list wiring
# ---------------------------------------------------------------------------

class RouteRegistrationTests(GatewayCase):
    def test_annotations_routes_are_registered_before_lifespan(self):
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / "not-created"
            app = create_app(Settings(mode="host", data_dir=data_dir, demo=False))
            paths = app.openapi()["paths"]
            self.assertEqual(
                {path: set(methods) for path, methods in paths.items()
                 if path.startswith(PREFIX)},
                {
                    "/api/v1/annotations": {"get"},
                    "/api/v1/annotations/{build_id}/{var_key}": {"get", "put", "post", "delete"},
                    "/api/v1/annotations/{build_id}/{var_key}/revisions": {"get"},
                    "/api/v1/annotations/{build_id}/{var_key}/restore": {"post"},
                    "/api/v1/annotations/suggestions": {"post"},
                    "/api/v1/annotations/suggest": {"post"},
                },
            )
            self.assertEqual(
                sum(len(methods) for path, methods in paths.items() if path.startswith(PREFIX)),
                9,
            )
            # create_app only wires routes/closure; Store and the shared
            # annotations service are created lazily by the lifespan.
            self.assertFalse(data_dir.exists())


class WiringAndHealthTests(HostGatewayCase):
    def test_shared_service_health_capability_and_empty_list(self):
        self.assertIsInstance(self.app.state.annotations, VariableAnnotations)
        self.assertIs(self.app.state.annotations.store, self.app.state.store)
        service = self.app.state.annotations
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(table_counts(self.db_path), {
            TABLE: 0, TAG_TABLE: 0, REVISION_TABLE: 0, META_TABLE: 1,
        })

        health = self.client.get("/api/v1/health")
        self.assertEqual(health.status_code, 200, health.text)
        payload = health.json()
        self.assertEqual(payload["capabilities"], [
            "indexes", "mock", "workbench", "workspace", "schemes", "groups", "demand",
            "flash_records", "flash_boot_list", "scheme_export", "scheme_import", "reconnect",
            "vofa_selection", "managed_recover", "log_groups", "annotations", "triggers", "annotation_ai",
        ])
        for field in ("service", "api_version", "instance_id", "mode", "edge_id", "name",
                      "demo", "parses", "paired", "mcu_handshake", "watch_schemes",
                      "version", "config_path", "tls", "remote_ca", "managed"):
            self.assertIn(field, payload)
        self.assertEqual(payload["service"], "smartcar-debug")
        self.assertEqual(payload["mode"], "host")
        self.assertEqual(payload["api_version"], 1)

        listed = self.client.get(PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
        })

        # The lifespan-created instance is shared by every request, not rebuilt.
        self.client.get("/api/v1/devices")
        self.client.get(PREFIX)
        self.assertIs(self.app.state.annotations, service)
        self.assertIs(self.app.state.annotations.store, self.app.state.store)


# ---------------------------------------------------------------------------
# Local CRUD, upsert alias, optimistic lock and revisions
# ---------------------------------------------------------------------------

class LocalCrudTests(HostGatewayCase):
    def test_local_create_get_update_conflict_and_revisions(self):
        core_before = core_snapshot(self.db_path)
        created = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            **self.record_body(), "author": "mallory", "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        record = created.json()
        self.assertEqual(set(record), set(RECORD_KEYS))
        self.assertEqual(record["build_id"], BUILD_A)
        self.assertEqual(record["var_key"], SPEED_KEY)
        self.assertEqual(record["display_name"], "左轮实际速度")
        self.assertEqual(record["description"], "左侧编码器测量的实际轮速，前进为正")
        self.assertEqual(record["unit"], "m/s")
        self.assertEqual(record["range"], {"min": -5, "max": 5})
        self.assertEqual(record["enum_labels"], {"0": "IDLE", "1": "RUN"})
        self.assertEqual(record["tags"], ["速度", "左轮", "编码器"])
        self.assertEqual(record["provenance"], "manual")
        self.assertIsNone(record["confidence"])
        # Body-supplied author is ignored; the local actor is stored.
        self.assertEqual(record["author"], "local")
        self.assertEqual(record["revision"], 1)
        self.assertIsInstance(record["created_at"], int)
        self.assertEqual(record["created_at"], record["updated_at"])

        # Rows live in the existing single authoritative Store database, and
        # state/idx are untouched.
        self.assertEqual(table_counts(self.db_path), {
            TABLE: 1, TAG_TABLE: 3, REVISION_TABLE: 1, META_TABLE: 1,
        })
        self.assertEqual(core_snapshot(self.db_path), core_before)

        fetched = self.get_record()
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json(), record)

        # Partial update: only the provided field changes.
        time.sleep(0.02)
        updated = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "km/h", "expected_revision": 1, "author": "mallory",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        current = updated.json()
        self.assertEqual(current["revision"], 2)
        self.assertEqual(current["unit"], "km/h")
        self.assertEqual(current["author"], "local")
        self.assertEqual(current["created_at"], record["created_at"])
        self.assertGreaterEqual(current["updated_at"], record["updated_at"])
        for field in ("display_name", "description", "range", "enum_labels", "tags",
                      "provenance", "confidence"):
            self.assertEqual(current[field], record[field], field)
        self.assertEqual(self.get_record().json(), current)

        # Stale expected_revision -> 409 with the current record, no write.
        stale = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "过期的更新", "expected_revision": 1,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        conflict = stale.json()
        self.assertEqual(set(conflict), {"detail", "code", "existing"})
        self.assertEqual(conflict["code"], "revision_mismatch")
        self.assertEqual(conflict["existing"], current)
        self.assertIn("期望版本 1", conflict["detail"])
        self.assertIn("当前版本 2", conflict["detail"])
        self.assertEqual(self.get_record().json(), current)

        # expected_revision 0 also conflicts once the annotation exists.
        duplicate = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "重复创建", "expected_revision": 0,
        })
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        self.assertEqual(duplicate.json()["code"], "revision_mismatch")
        self.assertEqual(duplicate.json()["existing"], current)

        # Append-only revision log: newest first, full snapshots, local actor.
        entries = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in entries],
            [(2, "update"), (1, "create")],
        )
        for entry in entries:
            self.assertEqual(
                set(entry), {"revision", "action", "snapshot", "actor", "recorded_at"},
            )
            self.assertEqual(entry["actor"], "local")
        self.assertEqual(entries[0]["snapshot"], current)
        self.assertEqual(entries[1]["snapshot"], record)
        revisions = [entry["revision"] for entry in entries]
        self.assertEqual(revisions, sorted(revisions, reverse=True))
        self.assertEqual(len(revisions), len(set(revisions)))
        self.assertEqual(table_counts(self.db_path), {
            TABLE: 1, TAG_TABLE: 3, REVISION_TABLE: 2, META_TABLE: 1,
        })

    def test_post_is_upsert_alias_and_unknown_annotation_is_404(self):
        missing = self.get_record(KP_KEY)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"detail": "标注不存在"})
        self.assertEqual(self.history(KP_KEY), [])

        posted = self.client.post(annotation_url(BUILD_A, KP_KEY), json={
            "display_name": "速度环比例增益",
            "description": "PID 速度环比例系数",
            "unit": "1",
            "tags": ["PID"],
            "author": "mallory",
            "expected_revision": 0,
        })
        self.assertEqual(posted.status_code, 200, posted.text)
        first = posted.json()
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["author"], "local")
        self.assertEqual(first["provenance"], "manual")
        self.assertEqual(first["tags"], ["PID"])

        # POST on an existing annotation merges and bumps the revision too.
        reposted = self.client.post(annotation_url(BUILD_A, KP_KEY), json={
            "unit": "V", "expected_revision": 1,
        })
        self.assertEqual(reposted.status_code, 200, reposted.text)
        second = reposted.json()
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["display_name"], "速度环比例增益")
        self.assertEqual(second["unit"], "V")
        self.assertEqual(self.get_record(KP_KEY).json(), second)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in self.history(KP_KEY)],
            [(2, "update"), (1, "create")],
        )


# ---------------------------------------------------------------------------
# Search / filters / native var_key pagination
# ---------------------------------------------------------------------------

class SearchAndFilterTests(HostGatewayCase):
    def setUp(self):
        super().setUp()
        created = [
            self.create(SPEED_KEY),
            self.create(
                KP_KEY, display_name="速度环比例增益", description="PID 速度环比例系数",
                unit="1", range={"min": 0, "max": 100}, enum_labels={},
                tags=["PID"], provenance="code-ai", confidence=0.8,
            ),
            self.create(
                TAPS_KEY, display_name="FIR 抽头数",
                description="有限冲激响应滤波器抽头个数", unit="个",
                range={"min": 1, "max": 64}, enum_labels={}, tags=["滤波"],
                provenance="imported",
            ),
            self.create(
                SPEED_KEY, build_id=BUILD_B, display_name="旧版轮速标注",
                description="用于验证构建隔离的轮速记录", unit="rpm",
                range=None, enum_labels={}, tags=["速度", "旧版"],
            ),
        ]
        for response in created:
            self.assertEqual(response.status_code, 200, response.text)

    def test_query_filters_and_index_metadata(self):
        cases = [
            ("左轮", {(BUILD_A, SPEED_KEY)}),
            ("编码器", {(BUILD_A, SPEED_KEY)}),
            ("pid", {(BUILD_A, KP_KEY)}),
            ("PID", {(BUILD_A, KP_KEY)}),
            ("滤波器", {(BUILD_A, TAPS_KEY)}),
            ("速度 环", {(BUILD_A, KP_KEY)}),
            ("速度", {(BUILD_A, SPEED_KEY), (BUILD_A, KP_KEY), (BUILD_B, SPEED_KEY)}),
            # Index (idx) metadata participates in the haystack: a variable
            # name and the indexed file path are searchable without any
            # annotation containing them.
            ("numTaps", {(BUILD_A, TAPS_KEY)}),
            ("demo.c", ALL_ANNOTATED),
            ("左轮 不存在", set()),
            ("no-such-word", set()),
        ]
        before_counts = table_counts(self.db_path)
        before_core = core_snapshot(self.db_path)
        for query, expected in cases:
            with self.subTest(query=query):
                body, pairs = self.keys_for(query=query)
                self.assertEqual(pairs, expected)
                self.assertEqual(body["total"], len(expected))
        # q is the documented alias of query.
        self.assertEqual(self.keys_for(q="编码器")[1], {(BUILD_A, SPEED_KEY)})
        self.assertEqual(self.keys_for(query="左轮", q="左轮")[1], {(BUILD_A, SPEED_KEY)})
        conflict = self.client.get(PREFIX, params={"query": "左轮", "q": "编码器"})
        self.assertEqual(conflict.status_code, 422, conflict.text)
        # Reads never write annotations or touch state/idx.
        self.assertEqual(table_counts(self.db_path), before_counts)
        self.assertEqual(core_snapshot(self.db_path), before_core)

    def test_tag_provenance_build_and_file_filters(self):
        cases = [
            ({"tag": "速度"}, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)}),
            ({"tag": "pid"}, {(BUILD_A, KP_KEY)}),
            ({"tag": "滤波"}, {(BUILD_A, TAPS_KEY)}),
            ({"tag": " 速度 "}, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)}),
            ({"tag": "不存在"}, set()),
            ({"provenance": "manual"}, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)}),
            ({"provenance": "code-ai"}, {(BUILD_A, KP_KEY)}),
            ({"provenance": "imported"}, {(BUILD_A, TAPS_KEY)}),
            ({"build_id": BUILD_A}, {(BUILD_A, SPEED_KEY), (BUILD_A, KP_KEY), (BUILD_A, TAPS_KEY)}),
            ({"build_id": BUILD_B}, {(BUILD_B, SPEED_KEY)}),
            ({"file": "DEMO.C"}, ALL_ANNOTATED),
            ({"file": "demo"}, ALL_ANNOTATED),
            ({"file": "missing.c"}, set()),
            ({"file": "demo", "provenance": "code-ai"}, {(BUILD_A, KP_KEY)}),
            ({"file": "demo", "tag": "旧版"}, {(BUILD_B, SPEED_KEY)}),
            ({"build_id": BUILD_A, "query": "速度"},
             {(BUILD_A, SPEED_KEY), (BUILD_A, KP_KEY)}),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                body, pairs = self.keys_for(**params)
                self.assertEqual(pairs, expected)
                self.assertEqual(body["total"], len(expected))

    def test_var_key_filter_and_native_pagination(self):
        expected_variable = {
            "key": SPEED_KEY, "name": "speed", "file": "demo.c",
            "type_name": "unsigned", "scope": "global", "line": 4,
        }

        body, pairs = self.keys_for(var_key=SPEED_KEY)
        self.assertEqual(pairs, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)})
        self.assertEqual(body["total"], 2)
        self.assertFalse(body["has_more"])
        for item in body["items"]:
            self.assertEqual(set(item), {"annotation", "variable"})
            self.assertEqual(item["variable"], expected_variable)
            self.assertEqual(item["annotation"]["var_key"], SPEED_KEY)

        # Leading/trailing whitespace is stripped like every other key.
        _body, trimmed = self.keys_for(var_key=f"  {SPEED_KEY}  ")
        self.assertEqual(trimmed, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)})

        # var_key composes with the other filters before paging.
        _body, scoped = self.keys_for(var_key=SPEED_KEY, build_id=BUILD_B)
        self.assertEqual(scoped, {(BUILD_B, SPEED_KEY)})
        _body, queried = self.keys_for(var_key=SPEED_KEY, query="左轮")
        self.assertEqual(queried, {(BUILD_A, SPEED_KEY)})
        _body, tagged = self.keys_for(var_key=SPEED_KEY, tag="旧版")
        self.assertEqual(tagged, {(BUILD_B, SPEED_KEY)})
        _body, none = self.keys_for(var_key=KP_KEY, query="左轮")
        self.assertEqual(none, set())
        _body, unknown = self.keys_for(var_key="0" * 32)
        self.assertEqual(unknown, set())

        # Paging a native var_key filter: total/has_more describe the filtered
        # set, and the two pages are disjoint and complete.
        first = self.client.get(PREFIX, params={"var_key": SPEED_KEY, "limit": 1})
        second = self.client.get(PREFIX, params={"var_key": SPEED_KEY, "limit": 1, "offset": 1})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        first_body, second_body = first.json(), second.json()
        self.assertEqual(first_body["total"], 2)
        self.assertEqual(second_body["total"], 2)
        self.assertEqual(len(first_body["items"]), 1)
        self.assertEqual(len(second_body["items"]), 1)
        self.assertTrue(first_body["has_more"])
        self.assertFalse(second_body["has_more"])
        self.assertEqual(first_body["offset"], 0)
        self.assertEqual(second_body["offset"], 1)
        page_one = {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                    for item in first_body["items"]}
        page_two = {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                    for item in second_body["items"]}
        self.assertEqual(page_one | page_two, {(BUILD_A, SPEED_KEY), (BUILD_B, SPEED_KEY)})
        self.assertFalse(page_one & page_two)

        # Unfiltered paging over all four annotations is complete and disjoint.
        page_a = self.client.get(PREFIX, params={"limit": 2, "offset": 0})
        page_b = self.client.get(PREFIX, params={"limit": 2, "offset": 2})
        self.assertEqual(page_a.status_code, 200, page_a.text)
        self.assertEqual(page_b.status_code, 200, page_b.text)
        body_a, body_b = page_a.json(), page_b.json()
        self.assertEqual((body_a["total"], body_b["total"]), (4, 4))
        self.assertEqual((len(body_a["items"]), len(body_b["items"])), (2, 2))
        self.assertTrue(body_a["has_more"])
        self.assertFalse(body_b["has_more"])
        pairs_a = {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                   for item in body_a["items"]}
        pairs_b = {(item["annotation"]["build_id"], item["annotation"]["var_key"])
                   for item in body_b["items"]}
        self.assertEqual(pairs_a | pairs_b, ALL_ANNOTATED)
        self.assertFalse(pairs_a & pairs_b)

    def test_orphan_annotation_has_null_variable_and_file_filter_excludes_it(self):
        created = self.create(ORPHAN_KEY, display_name="孤儿标注", description="不在索引中的变量",
                              unit="", range=None, enum_labels={}, tags=["孤儿"])
        self.assertEqual(created.status_code, 200, created.text)
        record = created.json()

        body, pairs = self.keys_for(var_key=ORPHAN_KEY)
        self.assertEqual(pairs, {(BUILD_A, ORPHAN_KEY)})
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["annotation"], record)
        self.assertIsNone(body["items"][0]["variable"])

        # Free-text search still finds the annotation; the index-only file
        # filter cannot match an orphan (no variable metadata).
        self.assertEqual(self.keys_for(query="孤儿")[1], {(BUILD_A, ORPHAN_KEY)})
        self.assertEqual(self.keys_for(var_key=ORPHAN_KEY, file="demo")[1], set())
        self.assertEqual(self.keys_for(var_key=ORPHAN_KEY, file="demo.c")[1], set())
        self.assertEqual(self.keys_for(var_key=ORPHAN_KEY, build_id=BUILD_B)[1], set())
        self.assertEqual(self.get_record(ORPHAN_KEY).json(), record)


# ---------------------------------------------------------------------------
# Provenance protection and explicit force (front-end confirmation flow)
# ---------------------------------------------------------------------------

class ProvenanceAndForceTests(HostGatewayCase):
    def test_manual_is_protected_from_code_ai_until_force_in_body(self):
        created = self.create(SPEED_KEY)
        self.assertEqual(created.status_code, 200, created.text)
        manual = created.json()
        self.assertEqual(manual["provenance"], "manual")

        ai_body = {
            "display_name": "AI 建议名称",
            "description": "AI 推断的描述",
            "unit": "m/s",
            "tags": ["AI", "speed"],
            "provenance": "code-ai",
            "confidence": 0.8,
            "expected_revision": 1,
            "author": "mallory",
        }
        # force in the query string is never honoured.
        queried = self.client.put(annotation_url(BUILD_A, SPEED_KEY) + "?force=true", json=ai_body)
        self.assertEqual(queried.status_code, 409, queried.text)
        blocked = queried.json()
        self.assertEqual(set(blocked), {"detail", "code", "existing"})
        self.assertEqual(blocked["code"], "provenance_protected")
        self.assertEqual(blocked["existing"], manual)
        self.assertEqual(blocked["existing"]["provenance"], "manual")
        self.assertIn("force=true", blocked["detail"])

        # Explicit force:false behaves like an omitted force.
        explicit_false = self.client.put(
            annotation_url(BUILD_A, SPEED_KEY), json={**ai_body, "force": False},
        )
        self.assertEqual(explicit_false.status_code, 409, explicit_false.text)
        self.assertEqual(explicit_false.json()["code"], "provenance_protected")
        self.assertEqual(explicit_false.json()["existing"], manual)

        # Neither attempt wrote anything.
        self.assertEqual(self.get_record().json(), manual)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in self.history()],
            [(1, "create")],
        )

        # The user confirms in the front-end dialog; the client resends the
        # same patch with force:true in the JSON body.
        confirmed = self.client.put(
            annotation_url(BUILD_A, SPEED_KEY), json={**ai_body, "force": True},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        adopted = confirmed.json()
        self.assertEqual(adopted["revision"], 2)
        self.assertEqual(adopted["provenance"], "code-ai")
        self.assertEqual(adopted["confidence"], 0.8)
        self.assertEqual(adopted["display_name"], "AI 建议名称")
        self.assertEqual(adopted["description"], "AI 推断的描述")
        self.assertEqual(adopted["tags"], ["AI", "speed"])
        self.assertEqual(adopted["author"], "local")
        self.assertEqual(adopted["created_at"], manual["created_at"])
        self.assertGreaterEqual(adopted["updated_at"], manual["updated_at"])
        self.assertEqual(self.get_record().json(), adopted)
        history = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in history],
            [(2, "update"), (1, "create")],
        )
        self.assertEqual(history[0]["snapshot"], adopted)

        # force must be a real boolean; a string is a validation error and
        # leaves the annotation unchanged.
        bad_force = self.client.put(
            annotation_url(BUILD_A, SPEED_KEY),
            json={**ai_body, "expected_revision": 2, "force": "true"},
        )
        self.assertEqual(bad_force.status_code, 422, bad_force.text)
        self.assertEqual(bad_force.json()["detail"], "force 必须是布尔值")
        self.assertEqual(self.get_record().json(), adopted)

        # A manual write may overwrite code-ai without force; switching away
        # from code-ai clears the AI confidence.
        back = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "人工恢复", "provenance": "manual", "expected_revision": 2,
        })
        self.assertEqual(back.status_code, 200, back.text)
        restored = back.json()
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["provenance"], "manual")
        self.assertIsNone(restored["confidence"])
        self.assertEqual(restored["author"], "local")

    def test_force_does_not_bypass_optimistic_lock(self):
        created = self.create(SPEED_KEY)
        self.assertEqual(created.status_code, 200, created.text)
        manual = created.json()
        stale = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "AI 覆盖", "provenance": "code-ai", "confidence": 0.5,
            "expected_revision": 0, "force": True,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "revision_mismatch")
        self.assertEqual(stale.json()["existing"], manual)
        self.assertEqual(self.get_record().json(), manual)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in self.history()],
            [(1, "create")],
        )

        # force + the correct current revision succeeds.
        confirmed = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "AI 覆盖", "provenance": "code-ai", "confidence": 0.5,
            "expected_revision": 1, "force": True,
        })
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["revision"], 2)
        self.assertEqual(confirmed.json()["provenance"], "code-ai")

    def test_imported_is_protected_from_code_ai_until_force(self):
        created = self.create(SPEED_KEY, provenance="imported")
        self.assertEqual(created.status_code, 200, created.text)
        imported = created.json()
        self.assertEqual(imported["provenance"], "imported")

        payload = {
            "display_name": "AI 覆盖导入", "provenance": "code-ai", "confidence": 0.6,
            "expected_revision": 1,
        }
        blocked = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json=payload)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["code"], "provenance_protected")
        self.assertEqual(blocked.json()["existing"], imported)
        self.assertEqual(self.get_record().json(), imported)

        forced = self.client.put(
            annotation_url(BUILD_A, SPEED_KEY), json={**payload, "force": True},
        )
        self.assertEqual(forced.status_code, 200, forced.text)
        changed = forced.json()
        self.assertEqual(changed["revision"], 2)
        self.assertEqual(changed["provenance"], "code-ai")
        self.assertEqual(changed["confidence"], 0.6)
        self.assertEqual(self.get_record().json(), changed)


# ---------------------------------------------------------------------------
# AI suggestions never persist; explicit adoption is a normal upsert
# ---------------------------------------------------------------------------

class SuggestAndAdoptTests(HostGatewayCase):
    def test_suggestions_return_candidates_without_persisting(self):
        counts_before = table_counts(self.db_path)
        core_before = core_snapshot(self.db_path)
        body = {"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE}

        response = self.client.post(PREFIX + "/suggestions", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        envelope = response.json()
        self.assertEqual(set(envelope), {
            "build_id", "var_key", "var", "generator", "provenance",
            "persisted", "requires_confirmation", "candidates", "warnings",
        })
        self.assertEqual(envelope["build_id"], BUILD_A)
        self.assertEqual(envelope["var_key"], SPEED_KEY)
        self.assertEqual(envelope["generator"], "heuristic-v1")
        self.assertEqual(envelope["provenance"], "code-ai")
        self.assertIs(envelope["persisted"], False)
        self.assertIs(envelope["requires_confirmation"], True)
        self.assertEqual(len(envelope["candidates"]), 1)
        candidate = envelope["candidates"][0]
        self.assertEqual(set(candidate), {
            "fields", "confidence", "field_confidence", "evidence", "notes",
        })
        self.assertEqual(candidate["fields"]["unit"], "m/s")
        self.assertEqual(candidate["fields"]["range"], {"min": -5, "max": 5})
        self.assertIn("speed", candidate["fields"]["tags"])
        self.assertTrue(set(candidate["fields"]) <= {
            "display_name", "description", "unit", "range", "enum_labels", "tags",
        })
        self.assertGreaterEqual(candidate["confidence"], 0.0)
        self.assertLessEqual(candidate["confidence"], 1.0)
        self.assertTrue(candidate["evidence"])
        self.assertTrue(any("未写入数据库" in warning for warning in envelope["warnings"]))

        # Nothing persisted: table rows, idx/state, list and GET are unchanged.
        self.assertEqual(table_counts(self.db_path), counts_before)
        self.assertEqual(core_snapshot(self.db_path), core_before)
        listed = self.client.get(PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
        })
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(self.history(), [])

        # /suggest is an exact alias and still persists nothing.
        alias = self.client.post(PREFIX + "/suggest", json=body)
        self.assertEqual(alias.status_code, 200, alias.text)
        self.assertEqual(alias.json(), envelope)
        self.assertEqual(table_counts(self.db_path), counts_before)
        self.assertEqual(self.get_record().status_code, 404)

    def test_explicit_adoption_persists_candidate_as_code_ai(self):
        suggested = self.client.post(PREFIX + "/suggestions", json={
            "var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE,
        })
        self.assertEqual(suggested.status_code, 200, suggested.text)
        candidate = suggested.json()["candidates"][0]
        self.assertEqual(self.get_record().status_code, 404)
        counts_before = table_counts(self.db_path)

        # Human clicked "adopt": the client copies the candidate fields and
        # sends an explicit upsert with provenance/confidence.
        adoption = dict(candidate["fields"])
        adoption.update({
            "provenance": "code-ai",
            "confidence": candidate["confidence"],
            "expected_revision": 0,
            "author": "mallory",  # ignored
        })
        stored = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json=adoption)
        self.assertEqual(stored.status_code, 200, stored.text)
        record = stored.json()
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["provenance"], "code-ai")
        self.assertEqual(record["confidence"], candidate["confidence"])
        self.assertEqual(record["author"], "local")
        for field, value in candidate["fields"].items():
            self.assertEqual(record[field], value, field)
        self.assertEqual(self.get_record().json(), record)

        # Searchable by provenance/var_key, revision log records the create.
        found = self.client.get(PREFIX, params={"provenance": "code-ai", "var_key": SPEED_KEY})
        self.assertEqual(found.status_code, 200, found.text)
        self.assertEqual(found.json()["total"], 1)
        self.assertEqual(found.json()["items"][0]["annotation"], record)
        self.assertEqual(found.json()["items"][0]["variable"]["name"], "speed")
        entries = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"], entry["actor"]) for entry in entries],
            [(1, "create", "local")],
        )
        self.assertEqual(entries[0]["snapshot"], record)

        counts_after = table_counts(self.db_path)
        self.assertEqual(counts_after[TABLE], counts_before[TABLE] + 1)
        self.assertEqual(counts_after[REVISION_TABLE], counts_before[REVISION_TABLE] + 1)
        self.assertEqual(
            counts_after[TAG_TABLE],
            counts_before[TAG_TABLE] + len(candidate["fields"].get("tags", [])),
        )
        self.assertEqual(counts_after[META_TABLE], counts_before[META_TABLE])

    def test_adopting_candidate_over_manual_requires_force(self):
        manual = self.create(SPEED_KEY, display_name="人工填写", provenance="manual")
        self.assertEqual(manual.status_code, 200, manual.text)
        manual_record = manual.json()
        suggested = self.client.post(PREFIX + "/suggestions", json={
            "var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE,
        })
        self.assertEqual(suggested.status_code, 200, suggested.text)
        candidate = suggested.json()["candidates"][0]
        adoption = dict(candidate["fields"])
        adoption.update({
            "provenance": "code-ai",
            "confidence": candidate["confidence"],
            "expected_revision": 1,
        })
        # Without force the manual annotation stays protected.
        blocked = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json=adoption)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["code"], "provenance_protected")
        self.assertEqual(blocked.json()["existing"], manual_record)
        self.assertEqual(self.get_record().json(), manual_record)

        # The UI asks the user to confirm, then resends with force:true.
        confirmed = self.client.put(
            annotation_url(BUILD_A, SPEED_KEY), json={**adoption, "force": True},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        adopted = confirmed.json()
        self.assertEqual(adopted["revision"], 2)
        self.assertEqual(adopted["provenance"], "code-ai")
        self.assertEqual(adopted["confidence"], candidate["confidence"])
        self.assertEqual(adopted["author"], "local")
        for field, value in candidate["fields"].items():
            self.assertEqual(adopted[field], value, field)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in self.history()],
            [(2, "update"), (1, "create")],
        )


# ---------------------------------------------------------------------------
# Delete, retained revisions and restore
# ---------------------------------------------------------------------------

class DeleteRevisionRestoreTests(HostGatewayCase):
    def test_delete_retains_revisions_and_restore_after_delete(self):
        core_before = core_snapshot(self.db_path)
        first_response = self.create(SPEED_KEY)
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()
        updated_response = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "km/h", "tags": ["速度", "修改"], "expected_revision": 1,
        })
        self.assertEqual(updated_response.status_code, 200, updated_response.text)
        updated = updated_response.json()
        self.assertEqual(updated["revision"], 2)

        deleted = self.client.request("DELETE", annotation_url(BUILD_A, SPEED_KEY), json={
            "expected_revision": 2, "author": "mallory",
        })
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {
            "deleted": True, "build_id": BUILD_A, "var_key": SPEED_KEY,
        })

        # The current annotation is gone; its history is retained.
        missing = self.get_record()
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json(), {"detail": "标注不存在"})
        entries = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"], entry["actor"]) for entry in entries],
            [(3, "delete", "local"), (2, "update", "local"), (1, "create", "local")],
        )
        self.assertEqual(entries[0]["snapshot"], updated)
        self.assertEqual(entries[0]["snapshot"]["revision"], 2)
        self.assertEqual(entries[0]["snapshot"]["unit"], "km/h")
        self.assertEqual(entries[1]["snapshot"], updated)
        self.assertEqual(entries[2]["snapshot"], first)

        # Current row and tag index rows are removed; revision log, idx and
        # state remain.
        counts = table_counts(self.db_path)
        self.assertEqual((counts[TABLE], counts[TAG_TABLE], counts[REVISION_TABLE]), (0, 0, 3))
        self.assertEqual(core_snapshot(self.db_path), core_before)

        # Repeating DELETE is idempotent and appends no revision.
        again = self.client.delete(annotation_url(BUILD_A, SPEED_KEY))
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), {
            "deleted": False, "build_id": BUILD_A, "var_key": SPEED_KEY,
        })
        self.assertEqual(len(self.history()), 3)

        # Restore revision 1 after the delete: expected_revision 0 for the
        # absent row; the new revision continues after the tombstone (4).
        restored = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 1, "expected_revision": 0,
        })
        self.assertEqual(restored.status_code, 200, restored.text)
        back = restored.json()
        self.assertEqual(back["revision"], 4)
        self.assertEqual(back["display_name"], first["display_name"])
        self.assertEqual(back["description"], first["description"])
        self.assertEqual(back["unit"], "m/s")
        self.assertEqual(back["range"], first["range"])
        self.assertEqual(back["tags"], first["tags"])
        self.assertEqual(back["provenance"], "manual")
        self.assertEqual(back["author"], "local")
        self.assertEqual(self.get_record().json(), back)
        entries = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in entries],
            [(4, "restore"), (3, "delete"), (2, "update"), (1, "create")],
        )
        self.assertEqual(entries[0]["snapshot"], back)
        self.assertEqual(entries[0]["actor"], "local")
        self.assertEqual(
            table_counts(self.db_path),
            {TABLE: 1, TAG_TABLE: 3, REVISION_TABLE: 4, META_TABLE: 1},
        )

        # Continue editing, then an ordinary restore to revision 2 -> r6.
        edited = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "mm/s", "expected_revision": 4,
        })
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["revision"], 5)
        ordinary = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 2, "expected_revision": 5,
        })
        self.assertEqual(ordinary.status_code, 200, ordinary.text)
        rolled = ordinary.json()
        self.assertEqual(rolled["revision"], 6)
        self.assertEqual(rolled["unit"], "km/h")
        self.assertEqual(rolled["tags"], updated["tags"])
        self.assertEqual(rolled["provenance"], "manual")
        self.assertEqual(rolled["author"], "local")
        self.assertEqual(rolled["created_at"], edited.json()["created_at"])
        self.assertGreaterEqual(rolled["updated_at"], rolled["created_at"])
        self.assertEqual(self.get_record().json(), rolled)

        final_entries = self.history()
        self.assertEqual([entry["revision"] for entry in final_entries], [6, 5, 4, 3, 2, 1])
        self.assertEqual(
            [entry["action"] for entry in final_entries],
            ["restore", "update", "restore", "delete", "update", "create"],
        )
        revisions = [entry["revision"] for entry in final_entries]
        self.assertTrue(all(a > b for a, b in zip(revisions, revisions[1:])))
        self.assertEqual(final_entries[0]["snapshot"], rolled)

    def test_recreate_after_delete_and_restore_errors(self):
        created = self.create(SPEED_KEY)
        self.assertEqual(created.status_code, 200, created.text)
        first = created.json()

        # A stale delete does not remove anything and returns the current row.
        stale_delete = self.client.delete(
            annotation_url(BUILD_A, SPEED_KEY), params={"expected_revision": 0},
        )
        self.assertEqual(stale_delete.status_code, 409, stale_delete.text)
        self.assertEqual(stale_delete.json()["code"], "revision_mismatch")
        self.assertEqual(stale_delete.json()["existing"], first)
        self.assertEqual(self.get_record().json(), first)

        gone = self.client.delete(
            annotation_url(BUILD_A, SPEED_KEY), params={"expected_revision": 1},
        )
        self.assertEqual(gone.status_code, 200, gone.text)
        self.assertIs(gone.json()["deleted"], True)

        # Unknown target revision -> 404; the tombstone -> 422; missing
        # revision -> 422.  None of them revives or mutates the annotation.
        unknown = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 99, "expected_revision": 0,
        })
        self.assertEqual(unknown.status_code, 404, unknown.text)
        self.assertEqual(unknown.json(), {"detail": "找不到修订版本：99"})
        tombstone = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 2, "expected_revision": 0,
        })
        self.assertEqual(tombstone.status_code, 422, tombstone.text)
        self.assertIn("不能恢复到删除版本", tombstone.json()["detail"])
        missing = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "expected_revision": 0,
        })
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertIn("缺少 revision", missing.json()["detail"])
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in self.history()],
            [(2, "delete"), (1, "create")],
        )

        # Recreating after a delete (expected_revision 0) continues the
        # revision sequence after the tombstone and keeps the whole log.
        recreated = self.client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "display_name": "删除后重建", "expected_revision": 0,
        })
        self.assertEqual(recreated.status_code, 200, recreated.text)
        record = recreated.json()
        self.assertEqual(record["revision"], 3)
        self.assertEqual(record["display_name"], "删除后重建")
        self.assertEqual(record["author"], "local")
        entries = self.history()
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in entries],
            [(3, "create"), (2, "delete"), (1, "create")],
        )
        self.assertEqual(entries[0]["snapshot"], record)
        self.assertEqual(self.get_record().json(), record)

        # Stale expected_revision on restore -> 409 with current row.
        stale_restore = self.client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 1, "expected_revision": 2,
        })
        self.assertEqual(stale_restore.status_code, 409, stale_restore.text)
        self.assertEqual(stale_restore.json()["code"], "revision_mismatch")
        self.assertEqual(stale_restore.json()["existing"], record)
        self.assertEqual(self.get_record().json(), record)


# ---------------------------------------------------------------------------
# Validation / malformed writes leave no trace
# ---------------------------------------------------------------------------

class ValidationTests(HostGatewayCase):
    def test_malformed_writes_and_empty_patches_are_rejected_without_side_effects(self):
        url = annotation_url(BUILD_A, SPEED_KEY)
        json_headers = {"Content-Type": "application/json"}
        before_counts = table_counts(self.db_path)
        before_core = core_snapshot(self.db_path)

        cases = [
            ("empty body", {"content": b"", "headers": json_headers}, "请求体必须是非空 JSON 对象"),
            ("invalid json", {"content": b"{not json", "headers": json_headers}, "请求体不是有效 JSON"),
            ("json array", {"json": [1, 2]}, "请求体必须是 JSON 对象"),
            ("empty object", {"json": {}}, "至少提供一个可编辑字段"),
            ("metadata only", {"json": {"expected_revision": 0, "author": "mallory", "force": True}},
             "至少提供一个可编辑字段"),
            ("read-only fields only", {"json": {"created_at": 1, "updated_at": 2, "revision": 9}},
             "至少提供一个可编辑字段"),
            ("unknown field", {"json": {"display_name": "x", "bogus": 1}}, "未知字段：bogus"),
            ("wrong force type", {"json": {"display_name": "x", "force": "true"}},
             "force 必须是布尔值"),
            ("bad provenance", {"json": {"display_name": "x", "provenance": "robot"}}, None),
            ("code-ai without confidence",
             {"json": {"display_name": "x", "provenance": "code-ai"}}, None),
            ("negative expected_revision",
             {"json": {"display_name": "x", "expected_revision": -1}}, None),
            ("string expected_revision",
             {"json": {"display_name": "x", "expected_revision": "0"}}, None),
            ("blank content", {"json": {"display_name": "   "}}, "标注内容不能全为空"),
            ("path/body build mismatch",
             {"json": {"build_id": BUILD_B, "display_name": "x"}},
             "请求体中的 build_id 与路径不一致"),
            ("path/body key mismatch",
             {"json": {"var_key": KP_KEY, "display_name": "x"}},
             "请求体中的 var_key 与路径不一致"),
        ]
        for label, kwargs, expected_detail in cases:
            with self.subTest(case=label):
                response = self.client.put(url, **kwargs)
                self.assertEqual(response.status_code, 422, response.text)
                detail = response.json()["detail"]
                self.assertIsInstance(detail, str)
                if expected_detail is not None:
                    if expected_detail in ("至少提供一个可编辑字段", "标注内容不能全为空"):
                        self.assertIn(expected_detail, detail)
                    else:
                        self.assertEqual(detail, expected_detail)

        # Path keys follow the same validation as the data layer.
        for path in (
            f"{PREFIX}/{BUILD_A}/bad%20key",
            f"{PREFIX}/{BUILD_A}/{'a' * 257}",
            f"{PREFIX}/{'b' * 129}/{SPEED_KEY}",
        ):
            with self.subTest(path=path[:80]):
                response = self.client.put(path, json={"display_name": "x"})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIsInstance(response.json()["detail"], str)

        # None of the rejected writes created rows, revisions or got published.
        self.assertEqual(table_counts(self.db_path), before_counts)
        self.assertEqual(core_snapshot(self.db_path), before_core)
        listed = self.client.get(PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
        })
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(self.history(), [])

    def test_bad_list_parameters_and_suggestion_shapes_are_422(self):
        before_counts = table_counts(self.db_path)
        before_core = core_snapshot(self.db_path)
        for params in (
            {"limit": 0}, {"limit": 501}, {"limit": -1}, {"offset": -1},
            {"limit": "abc"}, {"provenance": "robot"}, {"var_key": ""},
            {"var_key": "bad key"}, {"tag": "   "}, {"query": "a", "q": "b"},
        ):
            with self.subTest(params=params):
                response = self.client.get(PREFIX, params=params)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("detail", response.json())

        suggest_cases = [
            ({}, "缺少 var"),
            ({"var": SUGGEST_VAR}, "缺少 source_text"),
            ({"source_text": "x"}, "缺少 var"),
            ({"var": SUGGEST_VAR, "source_text": "x", "provider": "evil"},
             "未知字段：provider"),
            ({"var": "not-a-dict", "source_text": "x"}, "var 必须是变量元数据映射"),
            ({"var": SUGGEST_VAR, "source_text": 5}, "source_text 必须是字符串"),
            ({"var": {}, "source_text": "x"}, None),
        ]
        for payload, expected_detail in suggest_cases:
            with self.subTest(payload=payload):
                response = self.client.post(PREFIX + "/suggestions", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                detail = response.json()["detail"]
                self.assertIsInstance(detail, str)
                if expected_detail is not None:
                    self.assertEqual(detail, expected_detail)
                alias = self.client.post(PREFIX + "/suggest", json=payload)
                self.assertEqual(alias.status_code, 422, alias.text)

        # Malformed restore/delete bodies are rejected too.
        url = annotation_url(BUILD_A, SPEED_KEY)
        for payload in ({}, {"revision": 0}, {"revision": "1"}, {"revision": 1, "force": 1},
                        {"revision": 1, "bogus": True}):
            with self.subTest(restore=payload):
                response = self.client.post(url + "/restore", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        for payload in ({"author": "x", "bogus": True}, {"expected_revision": "1"}):
            with self.subTest(delete=payload):
                response = self.client.request("DELETE", url, json=payload)
                self.assertEqual(response.status_code, 422, response.text)

        self.assertEqual(table_counts(self.db_path), before_counts)
        self.assertEqual(core_snapshot(self.db_path), before_core)
        self.assertEqual(self.get_record().status_code, 404)
        self.assertEqual(self.history(), [])


# ---------------------------------------------------------------------------
# Real app.require_edit / Origin behaviour: Host loopback + rejected callers
# ---------------------------------------------------------------------------

class HostAccessTests(GatewayCase):
    def test_host_loopback_is_allowed_and_cross_origin_is_403(self):
        app, client, data_dir = self.start_gateway(
            lambda root: Settings(mode="host", data_dir=root / "host", demo=True),
        )
        db_path = data_dir / "gateway.sqlite3"

        # Default TestClient peer is loopback ("testclient"); reads/writes work.
        self.assertEqual(client.get(PREFIX).status_code, 200)
        same_origin = {"Origin": "http://testserver"}
        written = self.put_record(
            client, SPEED_KEY, expected_revision=0, headers=same_origin,
        )
        self.assertEqual(written.status_code, 200, written.text)
        self.assertEqual(written.json()["author"], "local")
        self.assertEqual(client.get(PREFIX, headers=same_origin).json()["total"], 1)

        # A mismatching Origin is rejected on reads and writes, even locally.
        for origin in ("http://evil.example", "https://evil.example", "null",
                       "http://127.0.0.1:8765"):
            with self.subTest(origin=origin):
                denied_read = client.get(PREFIX, headers={"Origin": origin})
                self.assertEqual(denied_read.status_code, 403, denied_read.text)
                self.assertEqual(denied_read.json(), {"detail": "请求来源与网关不同"})
                denied_write = self.put_record(
                    client, KP_KEY, expected_revision=0, headers={"Origin": origin},
                )
                self.assertEqual(denied_write.status_code, 403, denied_write.text)
                denied_suggest = client.post(
                    PREFIX + "/suggestions",
                    json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
                    headers={"Origin": origin},
                )
                self.assertEqual(denied_suggest.status_code, 403, denied_suggest.text)

        self.assertEqual(table_counts(db_path)[TABLE], 1)
        self.assertEqual(table_counts(db_path)[REVISION_TABLE], 1)
        self.assertEqual(client.get(annotation_url(BUILD_A, KP_KEY)).status_code, 404)

    def test_host_mode_rejects_non_loopback_clients(self):
        app, client, data_dir = self.start_gateway(
            lambda root: Settings(mode="host", data_dir=root / "host", demo=True),
            client=("203.0.113.10", 50000),
        )
        headers_cases = [
            {},
            {"Authorization": f"Bearer {PAIR_TOKEN}"},
            {"Authorization": "Bearer anything"},
        ]
        for headers in headers_cases:
            with self.subTest(headers=sorted(headers)):
                listed = client.get(PREFIX, headers=headers)
                self.assertEqual(listed.status_code, 403, listed.text)
                self.assertEqual(listed.json(), {"detail": "当前连接只允许查看"})
                written = self.put_record(
                    client, SPEED_KEY, expected_revision=0, headers=headers,
                )
                self.assertEqual(written.status_code, 403, written.text)
                suggested = client.post(
                    PREFIX + "/suggestions",
                    json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
                    headers=headers,
                )
                self.assertEqual(suggested.status_code, 403, suggested.text)

        self.assertEqual(table_counts(data_dir / "gateway.sqlite3"), {
            TABLE: 0, TAG_TABLE: 0, REVISION_TABLE: 0, META_TABLE: 1,
        })
        self.assertEqual(client.get(annotation_url(BUILD_A, SPEED_KEY)).status_code, 403)


# ---------------------------------------------------------------------------
# Edge mode: paired remote caller, unpaired/wrong token, Origin, loopback
# ---------------------------------------------------------------------------

class EdgePairingTests(GatewayCase):
    def test_unpaired_and_wrong_tokens_are_rejected(self):
        app, client, data_dir = self.start_gateway(
            lambda root: edge_settings(root / "edge"), **REMOTE_CLIENT,
        )
        self.assertIsInstance(app.state.annotations, VariableAnnotations)
        self.assertIn("annotations", client.get("/api/v1/health").json()["capabilities"])
        headers_cases = [
            ("missing token", {}),
            ("wrong token", {"Authorization": "Bearer wrong-token"}),
            ("not a bearer token", {"Authorization": PAIR_TOKEN}),
            ("empty bearer", {"Authorization": "Bearer "}),
        ]
        for label, headers in headers_cases:
            with self.subTest(case=label):
                listed = client.get(PREFIX, headers=headers)
                self.assertEqual(listed.status_code, 403, listed.text)
                self.assertEqual(listed.json(), {"detail": "当前连接只允许查看"})
                written = self.put_record(
                    client, SPEED_KEY, expected_revision=0, headers=headers,
                )
                self.assertEqual(written.status_code, 403, written.text)
                suggested = client.post(
                    PREFIX + "/suggestions",
                    json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
                    headers=headers,
                )
                self.assertEqual(suggested.status_code, 403, suggested.text)

        self.assertEqual(table_counts(data_dir / "gateway.sqlite3"), {
            TABLE: 0, TAG_TABLE: 0, REVISION_TABLE: 0, META_TABLE: 1,
        })

    def test_paired_caller_reads_and_writes_with_pairing_actor(self):
        app, client, data_dir = self.start_gateway(
            lambda root: edge_settings(root / "edge"), **REMOTE_CLIENT,
        )
        created = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            **self.record_body(), "author": "mallory", "expected_revision": 0,
        }, headers=AUTH)
        self.assertEqual(created.status_code, 200, created.text)
        record = created.json()
        self.assertEqual(record["author"], PAIR_NAME)
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["provenance"], "manual")

        fetched = client.get(annotation_url(BUILD_A, SPEED_KEY), headers=AUTH)
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json(), record)

        listed = client.get(PREFIX, headers={**AUTH, "Origin": "https://testserver"})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["total"], 1)
        self.assertEqual(listed.json()["items"][0]["annotation"], record)

        updated = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "km/h", "expected_revision": 1, "author": "mallory",
        }, headers=AUTH)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["revision"], 2)
        self.assertEqual(updated.json()["author"], PAIR_NAME)
        self.assertEqual(updated.json()["unit"], "km/h")

        # Suggestions require edit permission: a paired caller is allowed, and
        # still nothing is persisted by the suggestion call.
        before = table_counts(data_dir / "gateway.sqlite3")
        suggested = client.post(
            PREFIX + "/suggestions",
            json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
            headers=AUTH,
        )
        self.assertEqual(suggested.status_code, 200, suggested.text)
        self.assertIs(suggested.json()["persisted"], False)
        self.assertEqual(table_counts(data_dir / "gateway.sqlite3"), before)

        history = client.get(annotation_url(BUILD_A, SPEED_KEY, "/revisions"), headers=AUTH)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(
            [(entry["revision"], entry["action"], entry["actor"])
             for entry in history.json()["items"]],
            [(2, "update", PAIR_NAME), (1, "create", PAIR_NAME)],
        )

        # Delete is tombstone r3; restoring revision 1 continues at r4.
        deleted = client.request(
            "DELETE", annotation_url(BUILD_A, SPEED_KEY),
            params={"expected_revision": 2}, headers=AUTH,
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIs(deleted.json()["deleted"], True)
        restored = client.post(annotation_url(BUILD_A, SPEED_KEY, "/restore"), json={
            "revision": 1, "expected_revision": 0,
        }, headers=AUTH)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["revision"], 4)
        self.assertEqual(restored.json()["author"], PAIR_NAME)
        self.assertEqual(restored.json()["unit"], "m/s")
        entries = client.get(
            annotation_url(BUILD_A, SPEED_KEY, "/revisions"), headers=AUTH,
        ).json()["items"]
        self.assertEqual(
            [(entry["revision"], entry["action"], entry["actor"]) for entry in entries],
            [(4, "restore", PAIR_NAME), (3, "delete", PAIR_NAME),
             (2, "update", PAIR_NAME), (1, "create", PAIR_NAME)],
        )

    def test_paired_caller_cross_origin_is_403_and_changes_nothing(self):
        app, client, data_dir = self.start_gateway(
            lambda root: edge_settings(root / "edge"), **REMOTE_CLIENT,
        )
        ok = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            **self.record_body(), "expected_revision": 0,
        }, headers={**AUTH, "Origin": "https://testserver"})
        self.assertEqual(ok.status_code, 200, ok.text)
        before_counts = table_counts(data_dir / "gateway.sqlite3")
        before_core = core_snapshot(data_dir / "gateway.sqlite3")

        for origin in ("https://evil.example", "http://testserver", "null"):
            with self.subTest(origin=origin):
                headers = {**AUTH, "Origin": origin}
                cross_write = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
                    "unit": "km/h", "expected_revision": 1,
                }, headers=headers)
                self.assertEqual(cross_write.status_code, 403, cross_write.text)
                self.assertEqual(cross_write.json(), {"detail": "请求来源与网关不同"})
                cross_read = client.get(PREFIX, headers=headers)
                self.assertEqual(cross_read.status_code, 403, cross_read.text)
                self.assertEqual(cross_read.json(), {"detail": "请求来源与网关不同"})
                cross_detail = client.get(annotation_url(BUILD_A, SPEED_KEY), headers=headers)
                self.assertEqual(cross_detail.status_code, 403, cross_detail.text)
                cross_suggest = client.post(
                    PREFIX + "/suggestions",
                    json={"var": SUGGEST_VAR, "source_text": SUGGEST_SOURCE},
                    headers=headers,
                )
                self.assertEqual(cross_suggest.status_code, 403, cross_suggest.text)

        self.assertEqual(table_counts(data_dir / "gateway.sqlite3"), before_counts)
        self.assertEqual(core_snapshot(data_dir / "gateway.sqlite3"), before_core)
        record = client.get(annotation_url(BUILD_A, SPEED_KEY), headers=AUTH).json()
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["unit"], "m/s")
        self.assertEqual(record["author"], PAIR_NAME)

    def test_edge_local_loopback_can_read_and_write(self):
        app, client, data_dir = self.start_gateway(lambda root: edge_settings(root / "edge"))
        created = self.put_record(client, SPEED_KEY, expected_revision=0)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["author"], "local")
        self.assertEqual(created.json()["revision"], 1)
        listed = client.get(PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["total"], 1)
        updated = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "km/h", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["revision"], 2)
        self.assertEqual(updated.json()["author"], "local")

        # A local caller is still subject to the Origin check.
        cross = client.put(annotation_url(BUILD_A, SPEED_KEY), json={
            "unit": "mm/s", "expected_revision": 2,
        }, headers={"Origin": "http://evil.example"})
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(
            client.get(PREFIX, headers={"Origin": "http://evil.example"}).status_code, 403,
        )
        current = client.get(annotation_url(BUILD_A, SPEED_KEY)).json()
        self.assertEqual(current["revision"], 2)
        self.assertEqual(current["unit"], "km/h")


# ---------------------------------------------------------------------------
# Plain host (no demo devices/indexes): annotations still work standalone
# ---------------------------------------------------------------------------

class PlainHostTests(GatewayCase):
    def test_host_without_demo_serves_orphan_annotations(self):
        app, client, data_dir = self.start_gateway(
            lambda root: Settings(mode="host", data_dir=root / "host", demo=False),
        )
        self.assertIsInstance(app.state.annotations, VariableAnnotations)
        self.assertIs(app.state.annotations.store, app.state.store)
        self.assertEqual(client.get("/api/v1/devices").json(), [])
        health = client.get("/api/v1/health").json()
        self.assertIn("annotations", health["capabilities"])
        self.assertEqual(health["demo"], False)
        self.assertIn("serial", health["capabilities"])
        self.assertNotIn("mock", health["capabilities"])
        self.assertEqual(health["parses"], 0)

        listed = client.get(PREFIX)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
        })

        created = client.put(annotation_url(BUILD_A, ORPHAN_KEY), json={
            "display_name": "无索引孤儿标注",
            "description": "不依赖 demo 设备或索引",
            "tags": ["手动"],
            "expected_revision": 0,
        })
        self.assertEqual(created.status_code, 200, created.text)
        record = created.json()
        self.assertEqual(record["author"], "local")
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["display_name"], "无索引孤儿标注")

        # No index exists for this build, so variable metadata is null and the
        # file filter cannot match; everything else works on the real Store.
        found = client.get(PREFIX, params={"var_key": ORPHAN_KEY})
        self.assertEqual(found.status_code, 200, found.text)
        body = found.json()
        self.assertEqual(body["total"], 1)
        self.assertIsNone(body["items"][0]["variable"])
        self.assertEqual(body["items"][0]["annotation"], record)
        self.assertEqual(
            client.get(PREFIX, params={"var_key": ORPHAN_KEY, "file": "demo"}).json()["total"],
            0,
        )
        self.assertEqual(client.get(annotation_url(BUILD_A, ORPHAN_KEY)).json(), record)

        updated = client.put(annotation_url(BUILD_A, ORPHAN_KEY), json={
            "unit": "rpm", "expected_revision": 1,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["revision"], 2)
        history = client.get(annotation_url(BUILD_A, ORPHAN_KEY, "/revisions")).json()["items"]
        self.assertEqual(
            [(entry["revision"], entry["action"]) for entry in history],
            [(2, "update"), (1, "create")],
        )
        self.assertEqual(table_counts(data_dir / "gateway.sqlite3"), {
            TABLE: 1, TAG_TABLE: 1, REVISION_TABLE: 2, META_TABLE: 1,
        })


if __name__ == "__main__":
    unittest.main()
