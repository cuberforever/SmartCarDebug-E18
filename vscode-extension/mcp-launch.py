"""Run the installed MCP module or an explicitly selected source checkout."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def main():
    if len(sys.argv) < 3:
        print("Expected --installed or a source root, then the disable marker", file=sys.stderr)
        return 2
    source, disabled = sys.argv[1], Path(sys.argv[2])
    if disabled.exists():
        print("SmartCar MCP disabled in VS Code", file=sys.stderr)
        return 1

    command = [sys.executable, "-I", "-B", "-X", "utf8"]
    if source == "--installed":
        root = Path(__file__).resolve().parent
        command.extend(["-m", "smartcar_debug.mcp_server"])
    else:
        # Preserve existing Codex commands. Only this explicit path may take
        # priority over site-packages, never the caller's cwd or PYTHONPATH.
        root = Path(source)
        package = root / "gateway" / "smartcar_debug"
        if not root.is_absolute() or not all(
            (package / name).is_file() for name in ("__init__.py", "mcp_server.py")
        ):
            print("Invalid SmartCar gateway source directory", file=sys.stderr)
            return 2
        command.extend([
            "-c", "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
            "runpy.run_module('smartcar_debug.mcp_server', run_name='__main__', alter_sys=True)",
            str(package.parent),
        ])
    child = subprocess.Popen(
        [*command, *sys.argv[3:]], stdin=subprocess.PIPE, cwd=root, bufsize=0,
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
