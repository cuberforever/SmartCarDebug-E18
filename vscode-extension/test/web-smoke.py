"""Run the Web smoke test against a private, disposable demo Host only.

Requires gateway dependencies, Node.js, Playwright and installed Microsoft Edge.
Run from the repository root. No external device URL is accepted.
"""
import gc
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "gateway"))
from smartcar_debug.app import create_app
from smartcar_debug.settings import Settings
from smartcar_debug.store import Store
from smartcar_debug.history import History


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        folder = Path(root) / "recordings"
        folder.mkdir()
        store = Store(Path(root))
        history = History(store, folder)
        sid = "a" * 32
        name = sid + "-0000.mcap.incomplete"
        history.start_session(sid, device_id="demo-a", build_id="demo")
        (folder / name).write_bytes(b"unfinished")
        history.register_segment(sid, 0, name, size_bytes=10)
        history.finish_session(sid, incomplete=True)
        history.close()
        store.db.close()
        app = create_app(Settings(mode="host", data_dir=Path(root), demo=True))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            if not server.started:
                raise RuntimeError("demo Host startup failed")
            script = Path(__file__).with_name("web-smoke.js")
            return subprocess.run(["node", str(script), f"http://127.0.0.1:{port}"], timeout=150).returncode
        finally:
            server.should_exit = True
            thread.join(15)
            del server, app, thread
            gc.collect()


if __name__ == "__main__":
    raise SystemExit(main())
