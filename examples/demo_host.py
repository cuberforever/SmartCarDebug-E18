"""Open a disposable, loopback-only SmartCar Host with two simulated devices."""

import argparse
import asyncio
from pathlib import Path
import socket
import sys
import tempfile
import webbrowser
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def demo_code(directory):
    """Prefer this checkout or its packaged wheel over a separately installed Host."""
    source = ROOT / "gateway"
    if (source / "smartcar_debug" / "__init__.py").is_file():
        return source
    wheels = list(ROOT.glob("smartcar_debug-*-py3-none-any.whl"))
    if len(wheels) != 1:
        raise RuntimeError("请从项目根目录或解压后的完整交付目录运行演示。")
    with zipfile.ZipFile(wheels[0]) as archive:
        archive.extractall(directory)
    return directory


async def run(folder, listener, args):
    import httpx
    import uvicorn
    from smartcar_debug.app import create_app
    from smartcar_debug.settings import Settings

    host, port = listener.getsockname()
    url = f"http://{host}:{port}/"
    settings = Settings(mode="host", demo=True, listen=host, port=port, data_dir=folder / "data",
                        retention_enabled=False)
    server = uvicorn.Server(uvicorn.Config(create_app(settings), host=host, port=port,
                                          access_log=False, log_level="warning", proxy_headers=False))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        while not server.started:
            if serving.done():
                await serving
                raise RuntimeError("模拟工作台启动失败")
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=5) as client:
            status = (await client.get("api/v1/health")).raise_for_status().json()
            if status.get("mode") != "host" or not status.get("demo"):
                raise RuntimeError("无法确认当前是模拟工作台。")
            (await client.get("")).raise_for_status()
        print(f"SmartCar {status['version']}  模拟工作台\n{url}\n{url}#drive", flush=True)
        if args.check:
            return
        print("演示使用独立临时目录。按 Ctrl+C 退出并清理演示数据。", flush=True)
        if not args.no_browser:
            await asyncio.to_thread(webbrowser.open, url + ("#drive" if args.drive else ""))
        await serving
    finally:
        server.should_exit = True
        await serving


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drive", action="store_true", help="先打开发车面板")
    parser.add_argument("--no-browser", action="store_true", help="只显示本机地址")
    parser.add_argument("--check", action="store_true", help="启动并检查模拟工作台后退出")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="smartcar-host-") as tmp, socket.socket() as listener:
        folder = Path(tmp)
        sys.path.insert(0, str(demo_code(folder / "wheel")))
        listener.bind(("127.0.0.1", 0))
        asyncio.run(run(folder, listener, args))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
