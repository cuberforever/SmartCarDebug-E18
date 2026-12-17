"""VS Code / Codex stdio launcher for the repository's unmodified MCP server."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def main():
    root, disabled = map(Path, sys.argv[1:3])
    if disabled.exists():
        print("SmartCar MCP disabled in VS Code", file=sys.stderr)
        return 1
    env = dict(os.environ, PYTHONPATH=str(root / "gateway"), PYTHONUTF8="1")
    child = subprocess.Popen(
        [sys.executable, "-B", "-P", "-m", "smartcar_debug.mcp_server", *sys.argv[3:]],
        stdin=subprocess.PIPE, env=env, cwd=root, bufsize=0,
    )

    def relay():
        try:
            while line := os.read(sys.stdin.fileno(), 65536):
                if disabled.exists():
                    break
                while line:
                    line = line[child.stdin.write(line):]
        except (BrokenPipeError, ValueError, OSError):
            pass
        finally:
            child.stdin.close()

    threading.Thread(target=relay, daemon=True).start()
    try:
        while child.poll() is None:
            if disabled.exists():
                child.stdin.close()  # normal EOF runs the toolkit's subscription cleanup
                break
            time.sleep(0.25)
        return child.wait()
    finally:
        child.stdin.close()


if __name__ == "__main__":
    sys.exit(main())
