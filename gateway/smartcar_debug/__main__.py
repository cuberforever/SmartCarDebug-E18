"""Run Host and Edge with one entry point."""

import argparse
import json
import sys
from urllib.error import URLError
from urllib.request import urlopen

import uvicorn

from .app import SERVICE, create_app
from .settings import Settings


def main():
    args = argparse.ArgumentParser(prog="smartcar_debug")
    args.add_argument("--mode", choices=["host", "edge"])
    args.add_argument("--config")
    args.add_argument("--listen")
    args.add_argument("--port", type=int)
    args.add_argument("--name")
    args.add_argument("--edge-id")
    args.add_argument("--data-dir")
    args.add_argument("--demo", action="store_true", default=None)
    args.add_argument("--no-browser", action="store_true")
    args.add_argument("--check-config", action="store_true",
                      help="只执行部署配置预检并输出 JSON，不启动服务")
    cli = vars(args.parse_args())
    config = cli.pop("config")
    no_browser = cli.pop("no_browser")
    check_config = cli.pop("check_config")
    try:
        settings = Settings.load(config, **cli)
    except (TypeError, ValueError, OSError) as exc:
        args.error(str(exc))
    if check_config:
        from .preflight import check_settings

        result = check_settings(settings)
        # Keep machine-readable output ASCII-safe on Windows service consoles.
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result["ok"] else 1
    scheme = "https" if settings.tls_cert else "http"
    address = f"[{settings.listen}]" if ":" in settings.listen else settings.listen
    url = f"{scheme}://{address}:{settings.port}"
    if settings.mode == "host":
        try:
            with urlopen(f"{url}/api/v1/health", timeout=0.5) as response:
                status = json.load(response)
        except (URLError, TimeoutError, ValueError):
            status = None
        if status:
            if (status.get("service"), status.get("api_version"), status.get("mode"), status.get("mcu_handshake")) != (
                    SERVICE, 1, "host", "v2-direct"):
                args.error("已有 Host 不支持 v2 直握手，请更新 Host 或使用空闲端口")
            if not no_browser:
                import webbrowser
                webbrowser.open(url)
            return 0
    app = create_app(settings)
    if settings.mode == "host" and not no_browser:
        import threading
        import time
        import webbrowser

        def open_when_ready():
            for _ in range(30):
                try:
                    with urlopen(f"{url}/api/v1/health", timeout=0.2):
                        webbrowser.open(url)
                    return
                except (URLError, TimeoutError):
                    time.sleep(0.1)

        threading.Thread(target=open_when_ready, daemon=True).start()
    try:
        uvicorn.run(app, host=settings.listen, port=settings.port,
                    ssl_certfile=settings.tls_cert or None, ssl_keyfile=settings.tls_key or None)
    except SystemExit:
        print(f"无法监听 {url}，请检查现有网关或端口占用。", file=sys.stderr)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
