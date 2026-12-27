"""Build or check the three-directory SmartCar release. No checkout-wide globbing."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = "gateway/smartcar_debug/"
EXTENSION = "vscode-extension/"
CORE = "E18/code/core/"
PORT = "E18/code/port/stream/"
ASSETS = "tools/release/"
CONFIGS = ("host", "edge", "uart", "spi", "local", "two-devices")
SERVICES = ("smartcar-debug.service", "smartcar-local.service")
LINUX = ("Makefile", "demo.c", "run_demo.py", "smartcar_linux.h", "smartcar_linux.c")
LINUX_CORE = ("agent.c", "agent.h", "agent_config.h", "agent_hooks.h", "agent_codec.h")
BUILD_TOOLS = ("pyproject.toml", "deploy/linux/package_edge.py", EXTENSION + "package_vsix.py",
               EXTENSION + ".vscodeignore")
ARCHIVE_LIMIT = 32 * 1024 * 1024


def source(relative: str) -> bytes:
    """Read an explicit regular input, never follow a link into private files."""
    path = ROOT / relative
    if path.resolve() != path or not path.is_relative_to(ROOT) or not path.is_file():
        raise ValueError(f"Missing or redirected release input: {relative}")
    return path.read_bytes().replace(b"\r\n", b"\n")


def text(relative: str) -> str:
    return source(relative).decode("utf-8-sig")


def runtime_files() -> dict[str, bytes]:
    files = {}
    for line in text(ASSETS + "runtime.txt").splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        if name in files or not re.fullmatch(
            r"gateway/smartcar_debug/(?:[a-z0-9_]+\.py|web/[a-z0-9-]+\.(?:html|css|js))"
            r"|vscode-extension/(?:[a-z0-9-]+\.js|package\.json|(?:mcp-launch|offline-index)\.py"
            r"|ui/[a-z0-9-]+\.(?:js|css)|resources/[a-z0-9-]+\.svg)", name
        ):
            raise ValueError(f"Invalid or duplicate runtime input: {name}")
        files[name] = source(name)
    return files


def release_names(files: dict[str, bytes]) -> tuple[str, str, str]:
    project = tomllib.loads(text("pyproject.toml"))["project"]
    package = json.loads(files[EXTENSION + "package.json"])
    version = project["version"]
    if (project["name"] != "smartcar-debug" or package["name"] != "elf-address-viewer" or
            not all(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", v) for v in (version, package["version"]))):
        raise ValueError("Unexpected project identity or non-release version")
    if not re.search(rf"""(?m)^__version__\s*=\s*["']{re.escape(version)}["']\s*$""",
                     files[GATEWAY + "__init__.py"].decode("utf-8")):
        raise ValueError("Gateway __version__ and pyproject.toml disagree")
    return (f"smartcar-debug-{version}.zip", f"smartcar_debug-{version}-py3-none-any.whl",
            f"{package['name']}-{package['version']}.vsix")


# Only remove exact, disabled leaf blocks. A new branch or dependency requires
# an explicit packaging decision instead of silently changing firmware logic.
OMIT = {"#if AGENT_ENABLE_LOG", "#if AGENT_ENABLE_IMAGE", "#if AGENT_ENABLE_PARAM_FLASH"}


def section(path: str, included: set[str]) -> str:
    name = Path(path).name
    lines = [f"/* ---- {name} ---- */"]
    omit = False
    for line in text(path).splitlines():
        directive = line.strip()
        if omit:
            if directive == "#endif":
                omit = False
            elif re.match(r"#\s*(?:if|else|elif|endif)", directive):
                raise ValueError(f"Unexpected nested optional block: {path}")
            continue
        if directive in OMIT:
            omit = True
            continue
        match = re.fullmatch(r'#\s*include\s*"([^"]+)"(?:\s*//.*)?', directive)
        if match:
            if match[1] not in included:
                raise ValueError(f"Unresolved local include {match[1]} in {path}")
            continue
        if line or lines[-1]:
            lines.append(line)
    if omit:
        raise ValueError(f"Unclosed optional block: {path}")
    included.add(name)
    return "\n".join(lines).rstrip()


def mcu_files() -> dict[str, bytes]:
    included = set()
    banner = "/* SmartCar Agent v2 | Portable stream port | Generated from the release sources. */"
    header = [banner, "#ifndef SMARTCAR_RELEASE_H\n#define SMARTCAR_RELEASE_H"]
    for name in ("agent_config.h", "agent_hooks.h", "agent.h", "agent_port.h", "agent_memory.h"):
        header.append(section(CORE + name, included))
    header += [
        '#if AGENT_ENABLE_LOG || AGENT_ENABLE_PARAM_FLASH || AGENT_ENABLE_IMAGE\n'
        '#error "LOG, Flash and image support require the full source tree"\n#endif',
        section(PORT + "smartcar_port.h", included),
        "#endif /* SMARTCAR_RELEASE_H */",
    ]
    body = [banner, '#include "smartcar_port.h"', section(CORE + "agent_codec.h", included),
            section(CORE + "agent.c", included), section(PORT + "smartcar_port.c", included)]
    return {"MCU/smartcar_port.h": ("\n\n".join(header) + "\n").encode(),
            "MCU/smartcar_port.c": ("\n\n".join(body) + "\n").encode()}


def supplements(wheel: str, vsix: str) -> dict[str, bytes]:
    files = mcu_files()
    for folder in ("MCU", "Gateway", "VSIX"):
        template = text(ASSETS + folder + ".md")
        files[f"{folder}/README.md"] = template.replace("@WHEEL@", wheel).replace("@VSIX@", vsix).encode()
    for name in (*SERVICES, *(f"{item}.toml.example" for item in CONFIGS)):
        relative = f"deploy/linux/{name}"
        data = source(relative)
        if name.endswith(".example"):
            config = tomllib.loads(data.decode("utf-8"))
            if config.get("trigger_enabled", False) is not False or config.get("pairing"):
                raise ValueError(f"Unsafe deployment example: {name}")
        files["Gateway/" + relative] = data
    # Keep the Linux demo standalone without copying an E18 project. Its
    # Linux port implements the core hooks directly, unlike the MCU adapter.
    for name in LINUX:
        data = source("examples/linux/" + name)
        if name == "Makefile":
            original = b"AGENT_DIR ?= ../../E18/code/core"
            if data.count(original) != 1:
                raise ValueError("Check the Linux example's core path")
            data = data.replace(original, b"AGENT_DIR ?= core")
        files["Gateway/examples/linux/" + name] = data
    for name in LINUX_CORE:
        files["Gateway/examples/linux/core/" + name] = source(CORE + name)
    return files


def build_components(work: Path, runtime: dict[str, bytes], wheel: str, vsix: str) -> dict[str, bytes]:
    """Run the normal packagers on an isolated tree with no user's build outputs."""
    tree = work / "source"
    for name, data in {**runtime, **{name: source(name) for name in BUILD_TOOLS}}.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    output = work / "wheel"
    output.mkdir()
    version = wheel.split("-")[1]
    # The Edge builder installs nothing. Its pip invocation uses --no-index,
    # --no-deps and --no-build-isolation, and validates the wheel payload.
    steps = [
        ["-c", "from pathlib import Path; import runpy, sys; "
         "build = runpy.run_path('deploy/linux/package_edge.py')['build_wheel']; "
         "build(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])",
         str(work / "wheel-build"), str(output), version],
        [EXTENSION + "package_vsix.py"],
    ]
    for command in steps:
        result = subprocess.run([sys.executable, "-B", "-P", "-X", "utf8", *command],
                                cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if result.returncode:
            raise ValueError("Component build failed:\n" + result.stdout.decode("utf-8", "replace")[-3000:])
    return {"Gateway/" + wheel: (output / wheel).read_bytes(),
            "VSIX/" + vsix: (tree / EXTENSION / vsix).read_bytes()}


def pack(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in sorted(files.items()):
            member = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            archive.writestr(member, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return stream.getvalue()


def unpack(data: bytes, allowed: set[str], optional: tuple[str, ...] = ()) -> dict[str, bytes]:
    """Read by exact name, never extract an incoming path to the filesystem."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.infolist()) or not allowed <= names or names - allowed - set(optional):
            raise ValueError(f"Unexpected, duplicate or missing ZIP entries: {sorted(names ^ allowed)[:5]}")
        if sum(info.file_size for info in archive.infolist()) > ARCHIVE_LIMIT:
            raise ValueError("Uncompressed archive exceeds the release limit")
        for info in archive.infolist():
            if ((info.external_attr >> 16) & 0o170000) not in (0, 0o100000):
                raise ValueError(f"Not a regular file: {info.filename}")
        return {name: archive.read(name) for name in names}


def compare(actual: dict[str, bytes], expected: dict[str, bytes]) -> None:
    for name, content in expected.items():
        if actual.get(name) != content:
            raise ValueError(f"Missing or changed payload: {name}")


def check_record(package: dict[str, bytes], record: str) -> None:
    """Validate every wheel RECORD hash and size, including dist-info files."""
    expected = {}
    for name, body in package.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode("ascii")
        expected[name] = ["sha256=" + digest, str(len(body))] if name != record else ["", ""]
    for row in csv.reader(io.StringIO(package[record].decode("utf-8"), newline="")):
        if len(row) != 3 or expected.pop(row[0], None) != row[1:]:
            raise ValueError("Invalid or duplicate wheel RECORD entry")
    if expected:
        raise ValueError("Incomplete wheel RECORD")


def verify(data: bytes, runtime: dict[str, bytes]) -> None:
    """Check structure and compare all three components to this source revision."""
    _, wheel, vsix = release_names(runtime)
    plain = supplements(wheel, vsix)
    files = unpack(data, {*plain, "Gateway/" + wheel, "VSIX/" + vsix})
    compare(files, plain)

    py = {name.removeprefix("gateway/"): body for name, body in runtime.items() if name.startswith(GATEWAY)}
    dist = wheel.removesuffix("-py3-none-any.whl") + ".dist-info/"
    metadata = {dist + item for item in ("WHEEL", "RECORD", "METADATA")}
    package = unpack(files["Gateway/" + wheel], set(py) | metadata, (dist + "top_level.txt",))
    compare(package, py)
    check_record(package, dist + "RECORD")
    info = package[dist + "METADATA"].decode("utf-8").splitlines()
    if not {"Name: smartcar-debug", "Version: " + wheel.split("-")[1], "Provides-Extra: spi"} <= set(info):
        raise ValueError("Wheel metadata does not match pyproject.toml")

    js = {"extension/" + name.removeprefix(EXTENSION): body for name, body in runtime.items()
          if name.startswith(EXTENSION)}
    js["extension/watch-plans.js"] = runtime[GATEWAY + "web/watch-plans.js"]
    package = unpack(files["VSIX/" + vsix], {*js, "extension.vsixmanifest", "[Content_Types].xml"})
    compare(package, js)
    identity = ET.fromstring(package["extension.vsixmanifest"]).find(".//{*}Identity")
    manifest = json.loads(js["extension/package.json"])
    if identity is None or any(identity.get(key) != manifest[prop] for key, prop in (
            ("Id", "name"), ("Version", "version"), ("Publisher", "publisher"))):
        raise ValueError("VSIX metadata does not match package.json")
    ET.fromstring(package["[Content_Types].xml"])


def build(output_dir: Path = Path("dist"), *, overwrite: bool = False) -> Path:
    runtime = runtime_files()
    archive, wheel, vsix = release_names(runtime)
    folder = (ROOT / output_dir).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / archive
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError(f"Not a regular output file: {destination}")
    if destination.exists() and not overwrite:
        raise FileExistsError(f"{destination} already exists. Use --overwrite to replace this release.")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".smartcar-release-") as directory:
        work = Path(directory)
        files = supplements(wheel, vsix)
        files.update(build_components(work, runtime, wheel, vsix))
        pending = work / archive
        pending.write_bytes(pack(files))
        verify(pending.read_bytes(), runtime)
        if overwrite:
            os.replace(pending, destination)
        elif os.name == "nt":
            os.rename(pending, destination)  # Windows never replaces an existing name here.
        else:
            # Publish the complete archive atomically without clobbering a
            # concurrent build. Staging beside it keeps both on one filesystem.
            os.link(pending, destination)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--output-dir", type=Path, default=Path("dist"), help="Relative to repository root")
    group.add_argument("--verify", type=Path, help="Check an existing ZIP against this repository")
    parser.add_argument("--overwrite", action="store_true", help="Replace only the current version's archive")
    args = parser.parse_args()
    if args.verify and args.overwrite:
        parser.error("--overwrite is only available when building")
    try:
        if args.verify:
            path = ROOT / args.verify
            if path.stat().st_size > ARCHIVE_LIMIT:
                raise ValueError("Archive exceeds the release limit")
            verify(path.read_bytes(), runtime_files())
        else:
            path = build(args.output_dir, overwrite=args.overwrite)
        print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}")
    except (OSError, ValueError, KeyError, csv.Error, ET.ParseError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
