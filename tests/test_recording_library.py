from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import ExitStack

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))
from smartcar_debug.app import create_app
from smartcar_debug.settings import Settings
from smartcar_debug.recording import Segment
from smartcar_debug.remote import RemoteTransport
from smartcar_debug.mock import demo_index
from smartcar_debug.store import Store


class LibraryTests(unittest.TestCase):
    def test_local_and_proxied_library(self):
        for remote in (False, True):
            with self.subTest(remote=remote), ExitStack() as stack:
                def gateway():
                    root = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
                    app = create_app(Settings(mode="host", demo=True, data_dir=root))
                    return stack.enter_context(TestClient(app)), root

                edge, root = gateway()
                d = next(x for x in edge.get("/api/v1/workspace").json()["devices"]
                         if x["device_id"] == "demo-a")
                session = d["session_id"]
                key = "demo-a"
                client = edge
                if remote:
                    client, _ = gateway()
                    key = "remote-test"
                    backend = RemoteTransport("http://edge.test", "test", "edge-test", "", "")
                    client.portal.call(backend.http.aclose)
                    def forward(req):
                        res = edge.request(req.method, req.url.raw_path.decode(), content=req.content,
                                           headers={"content-type": "application/json"})
                        return httpx.Response(res.status_code, content=res.content)
                    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(forward),
                                                     base_url="http://edge.test/api/v1/")
                    backend.remote = dict(device_id="demo-a", session_id=session)
                    backend.session = session
                    client.app.state.bench.add_device(key, "test", backend)
                params = dict(device_id=key)
                auth = dict(**params, session_id=session)
                base = "/api/v1/history/"
                sid = "e"*32
                path = root / "recordings" / (sid+"-0000.mcap.incomplete")
                path.parent.mkdir(exist_ok=True)
                var = SimpleNamespace(key="v", file="demo.c", name="v", type_name="int", size=4)
                seg = Segment(path, {"v":var}, dict(recording_session_id=sid, ordinal=0,
                    device="old-board", build_id="old-fw", started_at_ms=1000))
                seg.sample("v", 1, 100, 42, 1)
                path = seg.close(True)
                original = path.read_bytes()
                info = client.get(base+"storage", params=params).json()
                self.assertEqual(info["current"], 0)
                file, = info["unindexed"]
                body = {**auth, **file}
                for patch in (dict(session_id="stale"),dict(mtime="0"),dict(name="../"+file["name"])):
                    self.assertEqual(client.post(base+"recover", json={**body, **patch}).status_code,409)
                res = client.post(base+"recover", json=body)
                self.assertEqual(res.status_code,200,res.text)
                self.assertEqual(client.post(base+"recover", json=body).status_code,409)
                self.assertEqual(client.get(base+"storage",params=params).json()["other"],1)
                self.assertEqual(client.get(base+"sessions",params=params).json()["total"],0)
                library = dict(**params,scope="library")
                self.assertEqual(client.get(base+"sessions",params=library).json()["sessions"][0]["device_id"],"old-board")
                for resource in ("segments","samples","events","params","stats"):
                    res = client.get(base+resource,params=dict(**library,session_id=sid))
                    self.assertEqual(res.status_code,200,res.text)
                    if resource=="samples":
                        self.assertEqual(res.json()["samples"][0]["value"],42)
                self.assertEqual(client.get("/api/v1/recordings/"+path.name,params=params).content,original)
                self.assertEqual(client.post(base+"remove-segment",json=body).status_code,409)
                res = client.post(base+"remove-segment",json=dict(**body, recorded_device="old-board"))
                self.assertEqual(res.status_code,200,res.text)
                self.assertFalse(path.exists())
                store = Store(root)
                unused = demo_index("unused")
                store.insert(unused, "demo")
                store.db.close()
                indexes = client.get(base+"firmware",params=params).json()
                active = next(row["digest"] for row in indexes if row["active"])
                self.assertEqual(client.post(base+"remove-index",json=dict(**auth,digest=active)).status_code,409)
                self.assertEqual(client.get(base+"firmware",params=dict(**params,digest=active)).status_code,200)
                remove = dict(**auth,digest=unused["digest"])
                self.assertEqual(client.post(base+"remove-index",json=remove).status_code,200)
                self.assertEqual(client.post(base+"remove-index",json=remove).status_code,409)

