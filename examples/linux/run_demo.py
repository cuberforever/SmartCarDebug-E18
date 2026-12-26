"""Run the no-actuator C example with an isolated, loopback-only Edge."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile

import uvicorn

from smartcar_debug.app import create_app
from smartcar_debug.settings import Settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port. Use 0 for a free port.")
    parser.add_argument("--edge-web", choices=("panel", "full", "off"), default="panel",
                        help="Default to the board touchscreen. Use full to inspect demo variables locally.")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("This example needs Linux or WSL 2.")
    if not 0 <= args.port <= 65535:
        parser.error("Port must be in 0–65535.")
    with tempfile.TemporaryDirectory(prefix="smartcar-demo-", dir="/tmp") as td, socket.socket() as sock:
        sock.bind(("127.0.0.1", args.port))
        port = sock.getsockname()[1]
        root = Path(td)
        example = Path(__file__).resolve().parent
        # Expand the interpreter path as a quoted shell variable. Passing the
        # path as make syntax breaks virtual environments in user directories
        # containing spaces, dollar signs or quotes.
        subprocess.run(
            ["make", "-s", "-C", str(example), f"OUT={root}", 'PYTHON="$$SMARTCAR_DEMO_PYTHON"'],
            env=dict(os.environ, SMARTCAR_DEMO_PYTHON=sys.executable), check=True,
        )
        settings = Settings(
            mode="edge", name="Linux 演示车（无电机）", edge_id="linux-demo",
            edge_web=args.edge_web,
            data_dir=root / "data", port=port, local_socket=str(root / "agent.sock"),
            trigger_enabled=True, trigger_actions={"1": "模拟发车"}, retention_enabled=False,
        )
        server = uvicorn.Server(uvicorn.Config(create_app(settings), host="127.0.0.1",
                                               port=port, access_log=False, proxy_headers=False))
        child = subprocess.Popen([root / "smartcar-demo", settings.local_socket], start_new_session=True)
        try:
            # Uvicorn temporarily installs its own handlers and can re-raise
            # SIGTERM after shutdown. Unwind the context on that path as well.
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            if args.edge_web == "full":
                print(f"工作台  http://127.0.0.1:{port}/", flush=True)
            if args.edge_web != "off":
                print(f"触屏    http://127.0.0.1:{port}/#drive", flush=True)
            else:
                print(f"网关    http://127.0.0.1:{port}/api/v1/health", flush=True)
            print("无电机演示。触发只增加 starts 计数。按 Ctrl+C 退出并清理临时数据。", flush=True)
            server.run(sockets=[sock])
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
