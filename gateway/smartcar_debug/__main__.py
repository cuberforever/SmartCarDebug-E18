"""Run Host and Edge with one entry point."""

import argparse
import json
import socket
import sys
from urllib.error import URLError
from urllib.request import urlopen

import uvicorn

from .app import SERVICE, create_app
from .settings import Settings


def serve(app, settings):
    options = dict(host=settings.listen, port=settings.port, proxy_headers=False,
                   ssl_certfile=settings.tls_cert or None, ssl_keyfile=settings.tls_key or None)
    if settings.web_ui != "panel" or settings.listen in {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}:
        return uvicorn.run(app, **options)
    # A board can bind its LAN interface without exposing every interface.
    # The touchscreen then has a same-port, same-TLS loopback listener. Both
    # listeners must share the same ASGI lifetime, device and unlock state.
    family = socket.AF_INET6 if ":" in settings.listen else socket.AF_INET
    with socket.create_server((settings.listen, settings.port), family=family) as network:
        with socket.create_server(("127.0.0.1", settings.port)) as panel:
            return uvicorn.Server(uvicorn.Config(app, **options)).run(sockets=[network, panel])


def main():
    args = argparse.ArgumentParser(prog="smartcar_debug")
    args.add_argument("--mode", choices=["host", "edge"])
    args.add_argument("--config")
    args.add_argument("--listen")
    args.add_argument("--port", type=int)
    args.add_argument("--name")
    args.add_argument("--edge-id")
    args.add_argument("--edge-web", choices=["panel", "off", "full"],
                      help="Edge 网页入口，默认仅本机触屏，off 关闭网页，full 兼容旧工作台")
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
        serve(app, settings)
    except OSError as exc:
        args.error(f"无法监听 {url} 或同端口的本机触屏，请核对网卡和端口：{exc}")
    except SystemExit:
        print(f"无法监听 {url}，请检查现有网关或端口占用。", file=sys.stderr)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
