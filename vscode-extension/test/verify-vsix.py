"""Check the release archive and run extension tests against the extracted package."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "build-artifacts", "build-import", "build-watcher",
    "annotation-ai", "annotation-commands", "annotations", "dashboard", "dashboard-flash",
    "gateway-api", "gateway-log", "host-runtime", "mcp-runtime", "remote-index-sync", "watch-plans", "workbench",
)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def main() -> None:
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    archive = ROOT / f"{pkg['name']}-{pkg['version']}.vsix"
    with tempfile.TemporaryDirectory(prefix="smartcar-vsix-") as directory:
        stage = Path(directory) / "extension"
        with zipfile.ZipFile(archive) as source:
            names = source.namelist()
            check(source.testzip() is None, "Invalid CRC")
            check(len(set(names)) == len(names), "Duplicate file in VSIX")
            ET.fromstring(source.read("[Content_Types].xml"))
            root = ET.fromstring(source.read("extension.vsixmanifest"))
            info = root.find(".//{*}Identity")
            for key in ("Id", "Publisher", "Version"):
                check(info.get(key) == pkg["name" if key == "Id" else key.lower()], key)
            for name in names:
                if name in {"[Content_Types].xml", "extension.vsixmanifest"}:
                    continue
                rel = Path(name.removeprefix("extension/"))
                check(name.startswith("extension/") and not rel.is_absolute() and ".." not in rel.parts, name)
                check(rel.suffix in {".js", ".json", ".svg", ".css", ".py"}
                      and rel.parts[0] not in {"test", "python", "node_modules"}
                      and rel.name not in {"agent-watch.js", "agent-core.js", "package_vsix.py"}, name)
                original = (ROOT.parent / "gateway/smartcar_debug/web/watch-plans.js"
                            if rel.as_posix() == "watch-plans.js" else ROOT / rel)
                data = source.read(name)
                check(data == original.read_bytes(), f"Stale packaged source: {name}")
                if rel.suffix == ".py":
                    compile(data, name, "exec")
                destination = stage / rel
                destination.parent.mkdir(exist_ok=True, parents=True)
                destination.write_bytes(data)

        check((stage / "watch-plans.js").is_file(), "Missing shared watch model")
        for module in ("build-artifacts", "build-import", "build-watcher"):
            check((stage / f"{module}.js").is_file(), f"Missing build import module: {module}")
        tests = stage / "test"
        tests.mkdir()
        files = [f"test/{test}.test.js" for test in TESTS]
        for name in files:
            shutil.copyfile(ROOT / name, stage / name)
        # The artifact reader test opens a real CMSIS solution relative to
        # its test file. Keep this fixture outside the installed extension.
        solution = Path("E18", "E18.csolution.yml")
        (stage.parent / solution.parent).mkdir()
        shutil.copyfile(ROOT.parent / solution, stage.parent / solution)
        # There is deliberately no adjacent gateway tree. Requiring Dashboard
        # here proves the package is self-contained.
        subprocess.run(["node", "--test", "--test-reporter=spec", *files], cwd=stage, check=True)
    print(f"{archive.name}, {len(names)-2} runtime files, SHA256 {hashlib.sha256(archive.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
