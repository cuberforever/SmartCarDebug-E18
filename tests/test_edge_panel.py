"""Static routing and direct-operator isolation for a one-target Edge."""

from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.__main__ import serve
from smartcar_debug.app import create_app
from smartcar_debug.preflight import check_settings
from smartcar_debug.settings import Settings


class EdgeWebTests(unittest.TestCase):
    def gateway(self, mode="edge", **kwargs):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = Settings(mode=mode, data_dir=folder, edge_id="unit", demo=True, retention_enabled=False, **kwargs)
        app = create_app(settings)
        return self.enterContext(TestClient(app))

    def test_default_edge_is_local_minimal_touchscreen(self):
        client = self.gateway()
        self.assertEqual(client.get("/api/v1/health").json()["web_ui"], "panel")
        html = client.get("/", headers={"Sec-Fetch-Site": "none"})
        self.assertEqual(html.status_code, 200)
        self.assertIn("frame-ancestors 'none'", html.headers["content-security-policy"])
        self.assertIn("drive-entry.js", html.text)
        self.assertNotIn("workbench.js", html.text)
        for path in ("/index.html", "/drive.html", "/?asset=workbench.js"):
            self.assertEqual(client.get(path).content, html.content)
        for path in ("/drive-entry.js", "/drive.css", "/triggers.js"):
            self.assertEqual(client.get(path + "?v=1").status_code, 200)
            self.assertEqual(client.head(path).status_code, 200)
        for path in ("/annotation-ai.js", "/logs.html", "/workbench.js", "/annotations.css", "/nested/drive.html"):
            self.assertEqual(client.get(path).status_code, 404)
        for headers in ({"Host": "vehicle.invalid"}, {"Origin": "https://evil.invalid"},
                        {"Via": "proxy"}, {"X-Forwarded-For": "127.0.0.1"},
                        {"Authorization": "Bearer paired"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(client.get("/", headers=headers).status_code, 403)
            self.assertEqual(client.get("/drive-entry.js", headers=headers).status_code, 403)
        self.assertEqual(client.get("/api/v1/health", headers={"Host": "vehicle.invalid"}).status_code, 200)

    def test_no_display_and_compatibility_workbench(self):
        client = self.gateway(edge_web="off")
        self.assertEqual(client.get("/api/v1/health").json()["web_ui"], "off")
        self.assertEqual(client.get("/api/v1/workspace").status_code, 200)
        for path in ("/", "/index.html", "/drive.html", "/drive.css", "/workbench.js"):
            self.assertEqual(client.get(path).status_code, 404)
        for mode in ("edge", "host"):
            client = self.gateway(mode, edge_web="full" if mode == "edge" else "off")
            self.assertEqual(client.get("/api/v1/health").json()["web_ui"], "full")
            self.assertEqual(client.get("/workbench.js").status_code, 200)
            self.assertIn("entry.js", client.get("/").text)
        with self.assertRaises(ValueError):
            Settings(edge_web="wrong")

    def test_lan_panel_shares_a_server_and_tls_with_loopback(self):
        cfg = Settings(mode="edge", edge_id="test", listen="192.0.2.22", port=18765,
                       tls_cert="public.crt", tls_key="private.key")
        # No network is bound. Verify that serving a LAN-only address does
        # not make the local operator use a non-loopback Host header.
        with patch("smartcar_debug.__main__.socket.create_server") as bind, \
                patch("smartcar_debug.__main__.uvicorn.Server") as server:
            serve(create_app(cfg), cfg)
            self.assertEqual([c.args[0] for c in bind.call_args_list],
                             [(cfg.listen, cfg.port), ("127.0.0.1", cfg.port)])
            self.assertEqual(bind.call_args_list[0].kwargs["family"], socket.AF_INET)
            self.assertEqual(len(server.return_value.run.call_args.kwargs["sockets"]), 2)
            config = server.call_args.args[0]
            self.assertEqual((config.ssl_certfile, config.ssl_keyfile), (cfg.tls_cert, cfg.tls_key))
            self.assertFalse(config.proxy_headers)

    def test_project_templates_have_exactly_one_owner(self):
        base = ROOT / "deploy/linux"
        relay = Settings.load(base / "edge.toml.example")
        local = Settings.load(base / "local.toml.example")
        self.assertTrue(relay.serial_port and not relay.local_socket)
        self.assertTrue(local.local_socket and not local.serial_port)
        self.assertEqual((relay.web_ui, local.web_ui), ("off", "panel"))
        self.assertFalse(relay.trigger_enabled or local.trigger_enabled)
        self.assertTrue(any(row["name"] == "web_ui" and "127.0.0.1" in row["detail"]
                            for row in check_settings(local)["checks"]))
        with self.assertRaises(ValueError):
            Settings.load(base / "local.toml.example", serial_port="occupied")


if __name__ == "__main__":
    unittest.main()
