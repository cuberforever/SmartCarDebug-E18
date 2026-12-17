from pathlib import Path
import os
import xml.etree.ElementTree as ET
import yaml

root = Path(__file__).resolve().parents[1]
mdk = root / "mdk"
tree = ET.parse(mdk / "rt1064.uvprojx").getroot()
target = tree.find("Targets/Target")
include = target.findtext("TargetOption/TargetArmAds/Cads/VariousControls/IncludePath") or ""
defines = target.findtext("TargetOption/TargetArmAds/Cads/VariousControls/Define") or ""


def rel(path: str) -> str:
    resolved = (mdk / path.replace("\\", "/")).resolve()
    return Path(os.path.relpath(resolved, root.resolve())).as_posix()


paths = []
for item in include.split(";"):
    if item.strip():
        paths.append(rel(item.strip()))
for item in (
    "freertos/FreeRTOS-Kernel/include",
    "freertos/FreeRTOS-Kernel/portable/GCC/ARM_CM7/r0p1",
    "source",
):
    if item not in paths:
        paths.append(item)

category_by_suffix = {
    ".c": "sourceC",
    ".s": "sourceAsm",
    ".h": "header",
    ".lib": "library",
    ".a": "library",
}
groups = []
for group in target.findall("Groups/Group"):
    name = group.findtext("GroupName") or "group"
    files = []
    for file_node in group.findall("Files/File"):
        path = file_node.findtext("FilePath") or ""
        category = category_by_suffix.get(Path(path).suffix.lower())
        if category:
            files.append({"file": rel(path), "category": category})
    if files:
        groups.append({"group": name, "files": files})

defs = []
for item in defines.split(","):
    item = item.strip()
    if not item:
        continue
    if "=" in item:
        key, value = item.split("=", 1)
        defs.append({key.strip(): value.strip()})
    else:
        defs.append(item)
project = {
    "project": {
        "packs": [{"pack": "NXP::MIMXRT1064_DFP@15.1.0"}],
        "setups": [
            {
                "setup": "E18 FreeRTOS USB CDC",
                "add-path": paths,
                "debug": "on",
                "define": defs,
                "misc": [
                    {
                        "C": ["-std=c99"],
                        "C-CPP": [
                            "-fno-rtti",
                            "-funsigned-char",
                            "-fshort-enums",
                            "-fshort-wchar",
                            "-ffunction-sections",
                            "-fdata-sections",
                            "-fno-common",
                            "-fno-builtin",
                            "-mthumb",
                        ],
                        "ASM": ["-masm=auto"],
                        "Link": [
                            "--library_type=microlib",
                            "--remove --entry=Reset_Handler",
                            "--info=totals",
                        ],
                    }
                ],
            }
        ],
        "linker": [
            {"script": "mdk/scf/MIMXRT1064xxxxx_flexspi_nor.scf"}
        ],
        "groups": groups,
    }
}
solution = {
    "solution": {
        "compiler": "AC6",
        "target-types": [
            {
                "type": "e18_freertos_debug",
                "device": "MIMXRT1064DVL6A",
                "optimize": "debug",
            }
        ],
        "projects": [{"project": "E18.cproject.yml"}],
    }
}

(root / "E18.cproject.yml").write_text(
    yaml.safe_dump(project, sort_keys=False, allow_unicode=True, width=120),
    encoding="utf-8",
)
(root / "E18.csolution.yml").write_text(
    yaml.safe_dump(solution, sort_keys=False, allow_unicode=True, width=120),
    encoding="utf-8",
)
print("groups", len(groups), "files", sum(len(g["files"]) for g in groups), "paths", len(paths))
