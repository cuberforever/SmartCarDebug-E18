"""Read firmware locally using the gateway package's portable DWARF parser."""

from __future__ import annotations

import json
from pathlib import Path
import sys


def main() -> int:
    try:
        from smartcar_debug.index import MAX_ARTIFACT, parse_artifact

        with Path(sys.argv[1]).open("rb") as stream:
            data = stream.read(MAX_ARTIFACT + 1)
        document = parse_artifact(data)
    except Exception as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    json.dump(document, sys.stdout, ensure_ascii=False, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
