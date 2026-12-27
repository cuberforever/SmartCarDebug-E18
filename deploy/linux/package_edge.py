"""Build a clean, verified Linux bundle from Windows, Linux or WSL."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "gateway/smartcar_debug"
EPOCH = 946684800  # 2000-01-01, reproducible wheel and archive timestamps.
BUNDLE_FILES = (
    "deploy/linux/edge.toml.example", "deploy/linux/local.toml.example",
    "deploy/linux/uart.toml.example", "deploy/linux/spi.toml.example",
    "deploy/linux/host.toml.example", "deploy/linux/two-devices.toml.example",
    "deploy/linux/smartcar-debug.service", "deploy/linux/smartcar-local.service",
    "docs/porting/orangepi-deploy-checklist.md", "docs/porting/orangepi.txt",
    "protocol/agent-v2.txt",
    "E18/code/core/agent.c", "E18/code/core/agent.h", "E18/code/core/agent_config.h",
    "E18/code/core/agent_port.h", "E18/code/core/agent_codec.h", "E18/code/core/agent_hooks.h",
    "examples/linux/Makefile", "examples/linux/demo.c", "examples/linux/run_demo.py",
    "examples/linux/smartcar_linux.h", "examples/linux/smartcar_linux.c",
)
REQUIRED_WEB = {
    "index.html", "entry.js", "workbench.js", "workbench.css", "watch-plans.js",
    "logs.html", "logs.js", "annotations.js", "annotations.css", "triggers.js", "drive.css",
    "drive.html", "drive-entry.js", "annotation-ai.js", "annotation-ai-model.js", "annotation-ai.css",
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_files():
    files = sorted(PACKAGE.glob("*.py"))
    web = sorted(p for p in (PACKAGE / "web").iterdir() if p.suffix in (".html", ".css", ".js"))
    missing = REQUIRED_WEB - {p.name for p in web}
    if missing or not files:
        raise ValueError(f"Missing gateway modules or web assets: {sorted(missing)}")
    return {path.relative_to(PACKAGE.parent).as_posix(): path for path in files + web}


def copy_file(source, destination):
    if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(ROOT):
        raise ValueError(f"Expected a regular repository file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def verify_wheel(wheel, version, expected):
    metadata = f"smartcar_debug-{version}.dist-info/"
    allowed = {metadata + part for part in ("METADATA", "WHEEL", "RECORD", "top_level.txt", "entry_points.txt")}
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or set(names) - expected.keys() - allowed:
            raise ValueError("Wheel contains a duplicate or unexpected entry")
        if not {metadata + part for part in ("METADATA", "WHEEL", "RECORD")} <= set(names):
            raise ValueError("Missing wheel metadata")
        for name, source in expected.items():
            if name not in names or archive.read(name) != source.read_bytes():
                raise ValueError(f"Missing or changed wheel payload: {name}")
        if archive.testzip() is not None:
            raise ValueError("Wheel CRC verification failed")


def build_wheel(work, destination, version):
    files = source_files()
    src = work / "src"
    copy_file(ROOT / "pyproject.toml", src / "pyproject.toml")
    for name, source in files.items():
        copy_file(source, src / "gateway" / name)
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--disable-pip-version-check", "--no-index",
         "--no-deps", "--no-build-isolation", "--wheel-dir", str(destination), "."],
        cwd=src, check=True, env=dict(os.environ, SOURCE_DATE_EPOCH=str(EPOCH)),
    )
    wheel = destination / f"smartcar_debug-{version}-py3-none-any.whl"
    if list(destination.iterdir()) != [wheel]:
        raise ValueError(f"Expected one pure-Python wheel named {wheel.name}")
    verify_wheel(wheel, version, files)
    print(f"Verified {len(files)} source files, including {sum('/web/' in f for f in files)} web assets")
    return wheel


def create_archive(folder, output, names):
    with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=EPOCH) as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name in sorted(names):
                path = folder / name
                info = tarfile.TarInfo(f"{folder.name}/{name}")
                info.size, info.mode, info.mtime = path.stat().st_size, 0o644, EPOCH
                with path.open("rb") as data:
                    archive.addfile(info, data)
    expected = {f"{folder.name}/{name}": folder / name for name in names}
    with tarfile.open(output, "r:gz") as archive:
        for entry in archive:
            original = expected.pop(entry.name, None)
            if not original or not entry.isfile() or archive.extractfile(entry).read() != original.read_bytes():
                raise ValueError(f"Unexpected or changed archive member: {entry.name}")
        if expected:
            raise ValueError(f"Archive missing {sorted(expected)}")


def publish(work, items, *, overwrite):
    """Swap only these two generated paths, restoring both on a failed swap."""
    output = work.parent.resolve()
    backups, published = [], []
    try:
        for item in items:
            dest = output / item.name
            if dest.is_symlink() or dest.resolve().parent != output:
                raise ValueError(f"Unsafe output path: {dest}")
            if dest.exists():
                if not overwrite:
                    raise FileExistsError(f"Use --overwrite to replace {dest}")
                if dest.is_dir() != item.is_dir() or (dest.is_dir() and not (dest / "SHA256SUMS.txt").is_file()):
                    raise ValueError(f"Not a generated bundle: {dest}")
                backup = work / ("previous-" + item.name)
                dest.rename(backup)
                backups.append((backup, dest))
            item.rename(dest)
            published.append((dest, item))
    except BaseException:
        for dest, item in reversed(published):
            dest.rename(item)
        for backup, dest in reversed(backups):
            backup.rename(dest)
        raise


def build(output, *, overwrite=False):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"Unsupported release version: {version!r}")
    name = f"smartcar-edge-{version}"
    output = (ROOT / output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output, prefix=".edge-build-") as td:
        work = Path(td)
        folder, archive = work / name, work / f"{name}.tar.gz"
        folder.mkdir()
        wheel = build_wheel(work, folder, version)
        for relative in BUNDLE_FILES:
            copy_file(ROOT / relative, folder / relative)
        names = sorted([*BUNDLE_FILES, wheel.name])
        sums = "".join(f"{sha(folder / file)}  {file}\n" for file in names)
        (folder / "SHA256SUMS.txt").write_bytes(sums.encode("ascii"))
        create_archive(folder, archive, [*names, "SHA256SUMS.txt"])
        publish(work, (folder, archive), overwrite=overwrite)
    for path in (output / name / wheel.name, output / archive.name):
        print(f"{sha(path)}  {path}")
    return output / archive.name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist/edge"), help="Relative to the project root")
    parser.add_argument("--overwrite", action="store_true", help="Replace only this version's generated outputs")
    options = parser.parse_args()
    try:
        build(options.output_dir, overwrite=options.overwrite)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
