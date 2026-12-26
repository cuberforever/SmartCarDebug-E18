"""Cloud annotation contracts. All models and hardware are simulated."""

import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))

from smartcar_debug.annotation_model import (
    AnnotationModel, ModelError, ModelSettings, candidate, model_variable, parse_reply,
)
from smartcar_debug.app import create_app
from smartcar_debug.index import Variable
from smartcar_debug.mock import demo_index
from smartcar_debug.preflight import check_settings
from smartcar_debug.settings import Settings

BASE = "/api/v1/annotation-ai"
JOBS = BASE + "/jobs"
CLOUD = ModelSettings(enabled=True, base_url="https://model.invalid/v1", model="test-only",
                      api_key_env="SMARTCAR_TEST_MODEL_KEY", batch_size=2)
SECRET = "sk-unit-credential"
SAMPLE = dict(display_name="目标车速", description="速度控制器的输入", unit="", tags=["速度"], confidence=0.84)


def reply(rows):
    body = json.dumps({"annotations": rows}, ensure_ascii=False)
    return json.dumps({"choices": [{"message": {"content": body}, "finish_reason": "stop"}]}).encode()


class CloudTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {CLOUD.api_key_env: SECRET}))

    def test_config_file_env_precedence_and_redaction(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "host.toml"
            path.write_text('[annotation_ai]\nenabled=true\nmodel="test-only"\n'
                            'base_url="https://model.invalid/v1"\napi_key_env="SMARTCAR_TEST_MODEL_KEY"\n'
                            'batch_size=2\n', encoding="utf-8")
            with patch.dict(os.environ, SMARTCAR_AI_MODEL="ignored", SMARTCAR_AI_BASE_URL="https://env.invalid"):
                settings = Settings.load(path, data_dir=Path(d))
                self.assertEqual(settings.annotation_ai, CLOUD)
                self.assertEqual(Settings().annotation_ai.model, "ignored")
            report = json.dumps(check_settings(settings))
            self.assertIn("model.invalid", report)
            self.assertNotIn(SECRET, report + repr(settings))
            with patch.dict(os.environ, {CLOUD.api_key_env: ""}):
                self.assertTrue(CLOUD.unavailable())
                self.assertTrue(check_settings(settings)["ok"])
            path.write_text('[annotation_ai]\napi_key="do-not-store"', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "api_key_env"):
                Settings.load(path)

    def test_only_https_or_explicit_loopback_and_bounded_config(self):
        for url in ("http://model.invalid", "http://127.0.0.1.invalid", "https://example.com/#x",
                    "https://example.com?token=x", "https://key@example.com/v1", "https://host:99999",
                    "http://192.168.9.2:1234", "https://host\\@other", "file:///test"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                replace(CLOUD, base_url=url)
        for args in (dict(batch_size=True), dict(batch_size=25), dict(timeout_seconds=181),
                     dict(allow_source="yes"), dict(api_key_env="literal-key"), dict(model="")):
            with self.assertRaises(ValueError):
                replace(CLOUD, **args)
        for url in ("http://127.0.0.1", "http://localhost:8080", "http://[::1]:1234/v1"):
            self.assertTrue(replace(CLOUD, base_url=url).local)
        local = ModelSettings(enabled=True, base_url="http://127.0.0.1:10001/v1", model="test")
        with patch.dict(os.environ, SMARTCAR_AI_API_KEY=SECRET, SMARTCAR_AI_LOCAL_API_KEY=""):
            self.assertEqual(local.key(), "")
        with patch.dict(os.environ, SMARTCAR_AI_LOCAL_API_KEY="test-local"):
            self.assertEqual(local.key(), "test-local")
        self.assertEqual(replace(CLOUD, base_url=CLOUD.endpoint + "/").endpoint, CLOUD.endpoint)

    def test_edge_ignores_inherited_cloud_config_and_only_syncs_annotations(self):
        with patch.dict(os.environ, SMARTCAR_AI_API_KEY=SECRET, SMARTCAR_AI_MODEL="cloud",
                        SMARTCAR_AI_BASE_URL="https://model.invalid/v1"):
            self.assertFalse(Settings(mode="edge").annotation_ai.enabled)
            self.assertTrue(Settings(mode="host").annotation_ai.enabled)
        with self.assertRaisesRegex(ValueError, "电脑 Host"):
            Settings(mode="edge", annotation_ai=CLOUD)

    async def test_request_metadata_only_and_strict_id_mapping(self):
        variable = Variable(**demo_index("demo-a")["variables"][0])
        variable = replace(variable, file=r"D:\project\private\main.c", address=0x123456)
        outgoing = [model_variable(1, variable), model_variable(2, variable)]

        def handle(request):
            self.assertEqual(str(request.url), CLOUD.endpoint)
            self.assertEqual(request.headers["authorization"], f"Bearer {SECRET}")
            body = json.loads(request.content)
            self.assertFalse(body["stream"])
            self.assertEqual(body["response_format"], {"type": "json_object"})
            payload = body["messages"][-1]["content"]
            self.assertNotIn(SECRET, payload)
            self.assertNotIn(variable.key, payload)
            self.assertNotIn("private", payload)
            self.assertNotIn(str(variable.address), payload)
            self.assertEqual(json.loads(payload), {"variables": outgoing})
            self.assertEqual(outgoing[0]["file"], "main.c")
            self.assertEqual(set(outgoing[0]), {"id", "name", "type", "file", "line"})
            return httpx.Response(200, content=reply([dict(id=2, **SAMPLE), dict(id=1, unknown=True)]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            rows = await AnnotationModel(CLOUD).generate(client, outgoing)
        self.assertEqual(rows[0]["state"], "skipped")
        self.assertEqual(rows[1], candidate(SAMPLE))

    async def test_failures_do_not_expose_secrets_or_retry(self):
        for status in (301, 400, 401, 403, 404, 429, 502, 200):
            calls = []
            def handle(request):
                calls.append(request)
                return httpx.Response(status, headers={"Location": "https://other.invalid"},
                                      content=(SECRET * 15000 if status == 200 else SECRET).encode())
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                with self.assertRaises(ModelError) as caught:
                    await AnnotationModel(CLOUD).generate(client, [{"id": 1}])
            self.assertEqual(len(calls), 1)
            self.assertNotIn(SECRET, str(caught.exception))

    def test_never_guess_missing_duplicate_or_unknown_ids(self):
        rows = parse_reply(reply([dict(id=2, **SAMPLE)]), 2)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[1], candidate(SAMPLE))
        for bad in ([], [dict(id=0)], [dict(id=3)], [dict(id=True)], [None],
                    [dict(id=1, **SAMPLE), dict(id=1, unknown=True)]):
            with self.assertRaises(ModelError):
                parse_reply(reply(bad), 2)
        for override in ({"confidence": True}, {"confidence": 1.5}, {"address": 0}, {"tags": ["x"] * 9},
                         {"unit": "a\nb"}, {"provenance": "manual"}, {"display_name": " "}):
            row = parse_reply(reply([dict(SAMPLE, id=1, **override)]), 1)[0]
            self.assertEqual(row["state"], "failed")


class JobTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {CLOUD.api_key_env: SECRET}))
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = create_app(Settings(data_dir=self.temp / "host", demo=True,
                                       retention_enabled=False, annotation_ai=CLOUD))
        self.client = self.enterContext(TestClient(self.app))
        self.jobs = self.app.state.annotation_jobs
        self.unit = self.app.state.bench.devices["demo-a"]
        self.keys = list(self.unit.variables)[:5]
        self.scope = self.scope_for(self.unit)
        self.calls = []

        async def generate(client, variables):
            self.calls.append(variables)
            return [candidate(dict(SAMPLE, display_name="含义 " + v["name"])) for v in variables]
        self.jobs.model.generate = generate

    @staticmethod
    def scope_for(unit):
        return dict(device_id=unit.key, session_id=unit.backend.session, build_id=unit.backend.build_id,
                    index_digest=unit.index["digest"])

    def start(self, keys=None, **args):
        r = self.client.post(JOBS, json=dict(self.scope, var_keys=keys or self.keys, **args))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")
        return JOBS + "/" + r.json()["job_id"]

    def wait(self, url):
        until = time.monotonic() + 6
        while time.monotonic() < until:
            result = self.client.get(url, params={"limit": 50}).json()
            if result["state"] not in ("running", "applying", "undoing"):
                return result
            time.sleep(.015)
        self.fail("job did not finish")

    def action(self, url, action, **args):
        r = self.client.post(url + "/" + action, json=args)
        self.assertEqual(r.status_code, 200, r.text)
        return self.wait(url)

    def annotation(self, key):
        return "/api/v1/annotations/" + self.scope["build_id"] + "/" + key

    def put(self, key, revision=0, **fields):
        data = dict(display_name="人工", expected_revision=revision, provenance="manual")
        data.update(fields)
        result = self.client.put(self.annotation(key), json=data)
        self.assertEqual(result.status_code, 200, result.text)

    def test_fill_preserves_every_existing_record_and_changed_revisions(self):
        a, b, c, d, e = self.keys
        self.put(a)
        self.put(b, provenance="imported")
        self.put(c, provenance="code-ai", confidence=0.9)
        before = [self.client.get(self.annotation(k)).json() for k in (a, b, c)]
        url = self.start()
        job = self.wait(url)
        self.assertEqual((job["state"], job["saved"], job["skipped"]), ("done", 2, 3), job)
        self.assertTrue(job["can_undo"])
        self.assertEqual([v["name"] for v in self.calls[0]], [self.unit.variables[k].name for k in (d, e)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.wait(self.start())["skipped"], 5)
        self.assertEqual(len(self.calls), 1)
        self.put(d, revision=job["items"][3]["revision"])
        undo = self.action(url, "undo")
        self.assertEqual((undo["undone"], undo["skipped"]), (1, 4))
        self.assertFalse(undo["can_undo"])
        self.assertEqual(self.client.get(self.annotation(e)).status_code, 404)
        self.assertIn("人工", self.client.get(self.annotation(d)).text)
        self.assertEqual(before, [self.client.get(self.annotation(k)).json() for k in (a, b, c)])
        self.assertEqual(self.client.post(url + "/undo", json={}).status_code, 409)

    def test_preview_subset_pagination_recent_and_compare_and_set(self):
        url = self.start(mode="preview", model=CLOUD.model, endpoint_host=CLOUD.endpoint_host)
        job = self.wait(url)
        self.assertEqual((job["ready"], job["processed"], job["saved"]), (5, 5, 0))
        self.assertEqual([len(batch) for batch in self.calls], [2, 2, 1])
        self.assertEqual(self.client.get(url + "?offset=1&limit=2").json()["items"], job["items"][1:3])
        self.assertNotIn("items", self.client.get(url).json())
        self.assertEqual(self.client.get(url + "?limit=501").status_code, 422)
        recent = self.client.get(JOBS, params=self.scope).json()["jobs"]
        self.assertEqual([j["job_id"] for j in recent], [job["job_id"]])
        self.assertFalse(self.client.get(JOBS, params=dict(self.scope, session_id="other")).json()["jobs"])
        self.put(self.keys[1])
        saved = self.action(url, "apply", var_keys=self.keys[:2])
        self.assertEqual((saved["saved"], saved["skipped"], saved["ready"]), (1, 1, 3))
        self.assertEqual(self.action(url, "apply", all=True)["saved"], 4)
        self.assertEqual(self.action(url, "undo")["undone"], 4)
        self.assertIn("人工", self.client.get(self.annotation(self.keys[1])).text)

    def test_in_flight_manual_edit_and_release_on_cancel(self):
        entered, release = threading.Event(), threading.Event()
        normal = self.jobs.model.generate

        async def slow(client, variables):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(.005)
            return await normal(client, variables)
        self.jobs.model.generate = slow
        url = self.start()
        self.assertTrue(entered.wait(3))
        self.assertEqual(self.client.post(JOBS, json=dict(self.scope, var_keys=self.keys)).status_code, 409)
        self.put(self.keys[0])
        self.put(self.keys[-1])
        release.set()
        result = self.wait(url)
        self.assertEqual((result["saved"], result["skipped"]), (3, 2))
        self.assertEqual(len(self.calls), 2)  # Last batch was edited before dispatch.
        self.assertEqual(self.action(url, "undo")["undone"], 3)
        entered.clear()
        release.clear()
        url = self.start()
        self.assertTrue(entered.wait(3))
        cancelled = self.action(url, "cancel")
        self.assertEqual((cancelled["state"], cancelled["saved"]), ("cancelled", 0))
        self.assertEqual(self.client.get(self.annotation(self.keys[1])).status_code, 404)

    def test_partial_failure_preserves_prior_batch_and_undo(self):
        normal = self.jobs.model.generate

        async def second_fails(client, variables):
            if self.calls:
                raise ModelError("限流")
            return await normal(client, variables)
        self.jobs.model.generate = second_fails
        url = self.start()
        result = self.wait(url)
        self.assertEqual((result["state"], result["saved"], result["failed"]), ("failed", 2, 3))
        self.assertEqual(self.action(url, "undo")["undone"], 2)

    def test_stale_preview_cannot_follow_selection_away_and_back(self):
        url = self.start(mode="preview")
        self.assertEqual(self.wait(url)["ready"], 5)
        bench = self.app.state.bench
        for key in ("demo-b", "demo-a"):
            r = self.client.post("/api/v1/workspace", json=dict(
                request_id="switch-" + key, client_id="test", action="select",
                device_id=key, base_revision=bench.config["revision"]))
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.post(url + "/apply", json={"all": True}).status_code, 409)
        summary = self.client.get(url).json()
        self.assertFalse(summary["actionable"])
        self.assertTrue(summary["inactive_reason"])
        self.assertFalse(self.client.get(JOBS, params=self.scope).json()["jobs"][0]["actionable"])
        self.assertEqual(self.client.get(self.annotation(self.keys[0])).status_code, 404)

    def test_only_local_direct_post_and_strict_target_can_start(self):
        self.assertEqual(self.client.get(BASE, headers={"Sec-Fetch-Site": "none"}).status_code, 200)
        payload = dict(self.scope, var_keys=self.keys)
        for headers in ({"Origin": "https://other.invalid"}, {"Via": "proxy"},
                        {"X-Forwarded-Host": "local"}, {"Authorization": "Bearer paired"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Host": "other.invalid"}):
            self.assertEqual(self.client.post(JOBS, json=payload, headers=headers).status_code, 403)
            self.assertEqual(self.client.get(BASE, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(BASE + "/edge", json=payload).status_code, 403)
        self.assertEqual(self.client.post(JOBS, content=json.dumps(payload)).status_code, 415)
        self.assertEqual(self.client.post(JOBS, content=b"x" * (2 * 1024 * 1024 + 1),
                                         headers={"content-type": "application/json"}).status_code, 413)
        for key in (*self.scope, "model", "endpoint_host"):
            self.assertEqual(self.client.post(JOBS, json=dict(payload, **{key: "changed"})).status_code, 409)
        for bad in ({"mode": "overwrite"}, {"api_key": "x"}, {"file": "c:/data"}, {"model_url": "x"},
                    {"var_keys": []}, {"var_keys": ["a" * 32]}, {"var_keys": self.keys * 2},
                    {"source_snippets": {"missing": "x"}}, {"source_snippets": None}):
            self.assertEqual(self.client.post(JOBS, json=dict(payload, **bad)).status_code, 422, bad)
        self.assertFalse(self.calls)
        with patch.dict(os.environ, {CLOUD.api_key_env: ""}):
            self.assertFalse(self.client.get(BASE).json()["configured"])
            self.assertEqual(self.client.post(JOBS, json=payload).status_code, 503)
        self.assertNotIn(SECRET, self.client.get(BASE).text)

    def test_source_requires_both_switches_and_is_not_retained(self):
        snippets = {self.keys[0]: "float speed; // TEST_SNIPPET"}
        data = dict(self.scope, var_keys=self.keys, source_snippets=snippets)
        self.assertEqual(self.client.post(JOBS, json=data).status_code, 403)
        self.jobs.config = replace(CLOUD, allow_source=True)
        bad = dict(data, source_snippets={self.keys[0]: "x" * 1501})
        self.assertEqual(self.client.post(JOBS, json=bad).status_code, 422)
        url = self.start(source_snippets=snippets)
        result = self.wait(url)
        self.assertEqual(self.calls[0][0]["source"], snippets[self.keys[0]])
        self.assertNotIn("source", self.calls[0][1])
        self.assertNotIn("TEST_SNIPPET", repr(self.jobs.jobs))
        self.assertNotIn("TEST_SNIPPET", repr(result))
        self.assertNotIn(SECRET, repr(result))
        self.assertFalse(self.app.state.bench.config["watch"])

    def test_expired_job_evicted_but_saved_entries_remain(self):
        url = self.start()
        job = self.wait(url)
        self.jobs.jobs[job["job_id"]].finished -= 3601
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(self.annotation(self.keys[0])).status_code, 200)

    def test_paired_edge_can_sync_but_never_initiate_model_job(self):
        app = create_app(Settings(data_dir=self.temp / "edge", mode="edge", edge_id="vehicle", demo=True,
                                  pairing={"pc": sha256(b"test-pair").hexdigest()}, retention_enabled=False,
                                  annotation_ai=ModelSettings()))
        headers = {"Authorization": "Bearer test-pair"}
        path = BASE + "/edge"
        with TestClient(app, base_url="https://testserver", client=("192.0.2.4", 9000)) as edge:
            unit = next(iter(app.state.bench.devices.values()))
            scope = self.scope_for(unit)
            key = next(iter(unit.variables))
            data = dict(scope, var_keys=[key])
            self.assertEqual(edge.post(JOBS, json=data, headers=headers).status_code, 403)
            self.assertEqual(edge.post(path, json=data).status_code, 403)
            self.assertEqual(edge.post(path, json=dict(data, action="generate"), headers=headers).status_code, 422)
            existing = dict(data, action="existing")
            self.assertEqual(edge.post(path, json=existing, headers=headers).json(), {"existing": []})
            apply = dict(scope, action="apply", job_id="3" * 32, items=[dict(var_key=key, **candidate(SAMPLE))])
            invalid = dict(apply, items=[dict(apply["items"][0], force=True)])
            self.assertEqual(edge.post(path, json=invalid, headers=headers).status_code, 422)
            result = edge.post(path, json=apply, headers=headers).json()["results"][0]
            self.assertEqual(result["state"], "saved")
            self.assertEqual(edge.post(path, json=existing, headers=headers).json(), {"existing": [key]})
            again = edge.post(path, json=apply, headers=headers).json()["results"][0]
            self.assertEqual(again["state"], "skipped")
            undo = dict(scope, action="undo", job_id="4" * 32, items=[dict(var_key=key, revision=result["revision"])])
            self.assertEqual(edge.post(path, json=undo, headers=headers).json()["results"][0]["state"], "skipped")
            undo["job_id"] = apply["job_id"]
            self.assertEqual(edge.post(path, json=undo, headers=headers).json()["results"][0]["state"], "undone")
            self.assertFalse(app.state.annotation_jobs.jobs)


if __name__ == "__main__":
    unittest.main()
