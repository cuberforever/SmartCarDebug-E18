from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))
from fastapi.testclient import TestClient
from smartcar_debug.app import create_app
from smartcar_debug.settings import Settings
from smartcar_debug.history import History
from smartcar_debug.store import Store


class RecordingStorageTests(unittest.TestCase):
    def test_delete_only_matching_closed_segment(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            folder = root / "recordings"
            folder.mkdir()
            store = Store(root)
            history = History(store, folder)
            sid = "f" * 32
            history.start_session(sid, device_id="demo-a", build_id="abc")
            names = [f"{sid}-{i:04d}.mcap" for i in range(2)]
            for i, name in enumerate(names):
                (folder / name).write_bytes(b"test")
                history.register_segment(sid, i, name, size_bytes=4, complete=True, samples=3)
            history.finish_session(sid, samples=6, incomplete=False)
            history.close()
            store.db.close()
            staged = folder / (".deleting-" + names[0])
            (folder / names[0]).rename(staged)
            with TestClient(create_app(Settings(mode="host", demo=True, data_dir=root))) as client:
                devices = client.get("/api/v1/workspace").json()["devices"]
                d = next(x for x in devices if x["device_id"] == "demo-a")
                url = "/api/v1/history/remove-segment"
                command = dict(device_id="demo-a",session_id=d["session_id"],name=names[0],size_bytes=4)
                info = client.get("/api/v1/history/storage?device_id=demo-a").json()
                self.assertEqual(info["used"],8)
                for bad in (dict(name="../"+names[0]),dict(session_id="old"),dict(size_bytes=3),
                            dict(device_id="demo-b",session_id=devices[1]["session_id"])):
                    self.assertEqual(client.post(url,json={**command,**bad}).status_code,409)
                self.assertTrue((folder / names[0]).exists())
                self.assertFalse(client.post(url,json=command).json()["session_removed"])
                self.assertFalse((folder / names[0]).exists())
                self.assertTrue((folder / names[1]).exists())
                self.assertEqual(client.post(url,json=command).status_code,409)
                self.assertTrue(client.post(url,json={**command,"name":names[1]}).json()["session_removed"])
                self.assertFalse((folder / names[1]).exists())
                self.assertEqual(client.get("/api/v1/history/sessions?device_id=demo-a").json()["total"],0)


if __name__ == "__main__":
    unittest.main()
