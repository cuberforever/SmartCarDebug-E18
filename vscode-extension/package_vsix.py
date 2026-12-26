"""Build the extension VSIX without the vsce CLI.

Usage: python vscode-extension/package_vsix.py
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
from pathlib import Path
import tempfile
from xml.sax.saxutils import escape
import zipfile


ROOT = Path(__file__).resolve().parent
MANIFEST_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
\t<Metadata>
\t\t<Identity Language="zh-CN" Id="{name}" Version="{version}" Publisher="{publisher}" />
\t\t<DisplayName>{display_name}</DisplayName>
\t\t<Description xml:space="preserve">{description}</Description>
\t\t<Tags>c,cpp</Tags>
\t\t<Categories>Other</Categories>
\t\t<GalleryFlags>Public</GalleryFlags>
\t\t<Properties>
\t\t\t<Property Id="Microsoft.VisualStudio.Code.Engine" Value="{engine}" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value="" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value="" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.LocalizedLanguages" Value="" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.EnabledApiProposals" Value="" />
\t\t\t<Property Id="Microsoft.VisualStudio.Code.ExecutesCode" Value="true" />
\t\t\t<Property Id="Microsoft.VisualStudio.Services.GitHubFlavoredMarkdown" Value="true" />
\t\t\t<Property Id="Microsoft.VisualStudio.Services.Content.Pricing" Value="Free"/>
\t\t</Properties>
\t</Metadata>
\t<Installation>
\t\t<InstallationTarget Id="Microsoft.VisualStudio.Code"/>
\t</Installation>
\t<Dependencies/>
\t<Assets>
\t\t<Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
\t</Assets>
</PackageManifest>
"""

CONTENT_TYPES = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="css" ContentType="text/css"/><Default Extension="js" ContentType="application/javascript"/><Default Extension="json" ContentType="application/json"/><Default Extension="py" ContentType="application/octet-stream"/><Default Extension="svg" ContentType="image/svg+xml"/><Default Extension="txt" ContentType="text/plain"/><Default Extension="vsixmanifest" ContentType="text/xml"/></Types>
"""


def ignored(relative: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(f"/{relative}", pattern):
            return True
        # **/prefix/** style patterns also match the directory itself.
        if pattern.endswith("/**") and fnmatch.fnmatch(relative, pattern[:-3]):
            return True
    return False


def runtime_files() -> dict[str, bytes]:
    patterns = [
        line.strip() for line in (ROOT / ".vscodeignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    # Only executable extension sources, Webview assets and declared helpers
    # belong in this package. Test screenshots, old builds, docs and arbitrary
    # working files elsewhere in the tree never become part of the VSIX.
    files = {}
    for pattern in ("package.json", "mcp-launch.py", "offline-index.py",
                    "*.js", "ui/*.js", "ui/*.css", "resources/*.svg"):
        for source in ROOT.glob(pattern):
            name = source.relative_to(ROOT).as_posix()
            if not ignored(name, patterns) and name != "watch-plans.js":
                files["extension/" + name] = source.read_bytes()
    shared = ROOT.parent / "gateway/smartcar_debug/web/watch-plans.js"
    files["extension/watch-plans.js"] = shared.read_bytes()
    return files


def main() -> int:
    files = runtime_files()
    manifest = json.loads(files["extension/package.json"])
    output = ROOT / f"{manifest['name']}-{manifest['version']}.vsix"
    required = {
        manifest["main"].removeprefix("./"), "mcp-launch.py", "offline-index.py",
        "ui/workbench.js", "ui/controls.js", "ui/workbench.css",
        "ui/annotation-editor.js", "ui/annotation-editor.css",
        "annotation-ai.js", "annotation-input.js", "annotation-jobs.js",
        "build-artifacts.js", "build-import.js", "build-watcher.js",
        *(view["icon"] for views in manifest["contributes"]["viewsContainers"].values()
          for view in views),
    }
    missing = sorted(name for name in required if "extension/" + name not in files)
    if missing:
        raise ValueError(f"Missing runtime files: {missing}")
    metadata = dict(name=manifest["name"], version=manifest["version"], publisher=manifest["publisher"],
                    display_name=manifest["displayName"], description=manifest["description"],
                    engine=manifest["engines"]["vscode"])
    files["extension.vsixmanifest"] = MANIFEST_TEMPLATE.format(**{
        key: escape(value, {'"': "&quot;"}) for key, value in metadata.items()
    }).encode()
    files["[Content_Types].xml"] = CONTENT_TYPES.encode()

    # Rebuilding the same sources yields the same bytes, including on Windows.
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in sorted(files.items()):
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(data) as archive:
        if (bad := archive.testzip()) is not None:
            raise ValueError(f"Corrupt entry: {bad}")

    with tempfile.TemporaryDirectory(dir=ROOT) as staging:
        temporary = Path(staging) / output.name
        temporary.write_bytes(data.getbuffer())
        os.replace(temporary, output)

    print(f"{output.name}: {len(files)-2} runtime files, {output.stat().st_size} bytes")
    for name in sorted(files):
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
