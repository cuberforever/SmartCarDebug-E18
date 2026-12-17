"""Build the extension VSIX without the vsce CLI.

Usage: python vscode-extension/package_vsix.py
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import re
import zipfile


ROOT = Path(__file__).resolve().parent
MANIFEST_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
\t<Metadata>
\t\t<Identity Language="en-US" Id="{name}" Version="{version}" Publisher="{publisher}" />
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
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension=".css" ContentType="text/css"/><Default Extension=".js" ContentType="application/javascript"/><Default Extension=".json" ContentType="application/json"/><Default Extension=".py" ContentType="application/octet-stream"/><Default Extension=".svg" ContentType="image/svg+xml"/><Default Extension=".txt" ContentType="text/plain"/><Default Extension=".vsixmanifest" ContentType="text/xml"/></Types>
"""


def ignored(relative: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(f"/{relative}", pattern):
            return True
        # **/prefix/** style patterns also match the directory itself.
        if pattern.endswith("/**") and fnmatch.fnmatch(relative, pattern[:-3]):
            return True
    return False


def main() -> int:
    manifest = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    ignore_file = ROOT / ".vscodeignore"
    patterns = [
        line.strip()
        for line in ignore_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ] if ignore_file.exists() else []

    output = ROOT / f"{manifest['name']}-{manifest['version']}.vsix"
    files: list[Path] = []
    for candidate in sorted(ROOT.rglob("*")):
        if not candidate.is_file():
            continue
        relative = candidate.relative_to(ROOT).as_posix()
        if ignored(relative, patterns):
            continue
        files.append(candidate)

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "extension.vsixmanifest",
            MANIFEST_TEMPLATE.format(
                name=manifest["name"],
                version=manifest["version"],
                publisher=manifest["publisher"],
                display_name=manifest["displayName"],
                description=manifest["description"],
                engine=manifest["engines"]["vscode"],
            ),
        )
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.write(ROOT.parent / "gateway/smartcar_debug/web/watch-plans.js", "extension/watch-plans.js")
        for candidate in files:
            relative = candidate.relative_to(ROOT).as_posix()
            archive.write(candidate, f"extension/{relative}")

    print(f"{output.name}: {len(files)+1} files, {output.stat().st_size} bytes")
    for candidate in files:
        relative = candidate.relative_to(ROOT).as_posix()
        print(f"  {relative}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
