"""Create one polling port without editing the core or existing board projects."""
import argparse
from pathlib import Path
import re
import shutil


def create_port(root: Path, name: str) -> Path:
    if not re.fullmatch("[a-z][a-z0-9_]{0,47}", name):
        raise ValueError("Use lowercase ASCII letters, digits and underscores, starting with a letter")
    target = root / name
    if target.exists():
        raise FileExistsError(target)
    shutil.copytree(root / "template", target)
    (target / "board.c.example").rename(target / "board.c")
    with (target / "port.cmake").open("a", encoding="utf8") as out:
        out.write('target_sources(smartcar_agent PRIVATE "${CMAKE_CURRENT_LIST_DIR}/board.c")\n')
    return target


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("name")
    args = cli.parse_args()
    try:
        print(create_port(Path(__file__).resolve().parents[1] / "code/port", args.name))
    except (ValueError, OSError) as error:
        cli.error(str(error))
