"""Discover LOG call sites from C source selected on the Host."""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re


_TOKEN = re.compile(
    r"(?P<directive>^[ \t]*\#[^\n]*)|(?P<comment>/\*.*?(?:\*/|\Z)|//[^\n]*)|"
    r'''(?P<string>(?:u8|u|U|L)?"(?:\\.|[^"\\\n])*")|'''
    r"(?P<char>(?:u|U|L)?'(?:\\.|[^'\\\n])*')|"
    r"(?P<word>[A-Za-z_]\w*|\d[\w.]*)|(?P<sign>[^\s])",
    re.MULTILINE | re.DOTALL,
)
_DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(\w+)")
_ESCAPE = re.compile(r"\\(?:x[\da-fA-F]+|[0-7]{1,3}|u[\da-fA-F]{4}|U[\da-fA-F]{8}|.)")
_SIMPLE_ESCAPE = dict(zip("abfnrtv\\'\"?", b"\a\b\f\n\r\t\v\\'\"?"))
_EVENT_NUMBER = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)[uUlL]*")
_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_SOURCE_SUFFIX = {".c", ".h"}


@dataclass(frozen=True)
class Token:
    value: str
    kind: str
    line: int
    conditional: bool


@dataclass
class Site:
    source: str
    line: int
    function: str | None
    format: str | None
    file_key: int
    binding_key: str
    issues: list[str] = field(default_factory=list)


def file_key(source: str) -> int:
    """FNV-1a over the UTF-8 basename with ASCII A–Z folded to a–z."""
    name = source.replace("\\", "/").rsplit("/", 1)[-1].encode("utf-8")
    value = 2166136261
    for byte in name:
        value ^= byte + 32 if 65 <= byte <= 90 else byte
        value = (value * 16777619) & 0xFFFFFFFF
    return value


def _tokens(source: str) -> list[Token]:
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    breaks = [match.end() for match in re.finditer("\n", source)]
    splices = [match.start() - 2 * i for i, match in enumerate(re.finditer(r"\\\n", source))]
    depth = 0
    result = []
    for match in _TOKEN.finditer(source.replace("\\\n", "")):
        token, kind = match.group(), match.lastgroup
        if kind == "directive":
            directive = _DIRECTIVE.match(token)
            name = directive.group(1) if directive else ""
            if name in {"if", "ifdef", "ifndef"}:
                depth += 1
            elif name == "endif":
                depth = max(0, depth - 1)
        elif kind != "comment":
            offset = match.start() + 2 * bisect_right(splices, match.start())
            result.append(Token(token, kind, 1 + bisect_right(breaks, offset), depth > 0))
    return result


def _call(tokens: list[Token], start: int) -> tuple[int, int, int] | None:
    endings = [")"]
    commas = []
    for index in range(start + 1, len(tokens)):
        value = tokens[index].value
        if value in _BRACKETS:
            endings.append(_BRACKETS[value])
        elif value in _BRACKETS.values():
            if value != endings.pop():
                return None
            if not endings:
                return commas[0] if commas else index, index, len(commas)
        elif value == "," and len(endings) == 1:
            commas.append(index)
        elif value == ";" and len(endings) == 1:
            return None
    return None


def _escape_bytes(escape: str) -> bytes:
    kind = escape[0]
    if kind in _SIMPLE_ESCAPE:
        return bytes([_SIMPLE_ESCAPE[kind]])
    if kind == "x":
        return bytes([int(escape[1:], 16)])
    if kind in "01234567":
        return bytes([int(escape, 8)])
    if kind in "uU":
        return chr(int(escape[1:], 16)).encode("utf-8")
    raise ValueError("unknown C escape")


def _template(tokens: list[Token]) -> str | None:
    if not tokens or any(t.kind != "string" or not t.value.startswith(('"', 'u8"')) for t in tokens):
        return None
    data = bytearray()
    for token in tokens:
        text = token.value.removeprefix("u8")[1:-1]
        offset = 0
        try:
            for match in _ESCAPE.finditer(text):
                data.extend(text[offset:match.start()].encode("utf-8"))
                data.extend(_escape_bytes(match[0][1:]))
                offset = match.end()
            data.extend(text[offset:].encode("utf-8"))
        except (UnicodeError, ValueError):
            return None
    try:
        return data.decode("utf-8")
    except UnicodeError:
        return None


def _sites(path: str, source: str) -> list[Site]:
    tokens = _tokens(source)
    group = []
    function = None
    brace_depth = 0
    parens = []
    last_parens = None
    key = file_key(path)
    for index, token in enumerate(tokens):
        value = token.value
        if value == "(":
            parens.append(index)
        elif value == ")" and parens:
            last_parens = (parens.pop(), index)
        elif value == "{":
            if brace_depth == 0 and last_parens and last_parens[1] == index - 1:
                name = tokens[last_parens[0] - 1] if last_parens[0] else None
                function = name.value if name and name.kind == "word" else None
            brace_depth += 1
        elif value == "}" and brace_depth:
            brace_depth -= 1
            if brace_depth == 0:
                function = None
        elif value == "LOG" and brace_depth and index + 1 < len(tokens) and tokens[index + 1].value == "(":
            call = _call(tokens, index + 1)
            if call is None:
                continue
            first_end, end, comma_count = call
            first_arg = tokens[index + 2:first_end]
            template = _template(first_arg)
            if comma_count == 2 and len(first_arg) == 1 and _EVENT_NUMBER.fullmatch(first_arg[0].value):
                template = "event=%lu a=%lu b=%lu"
            expression = [t.value for t in tokens[index + 2:end]]
            identity = json.dumps([path, function, template, expression], ensure_ascii=False, separators=(",", ":"))
            site = Site(path, token.line, function, template, key, sha256(identity.encode("utf-8")).hexdigest())
            if token.conditional:
                site.issues.append("conditional_compilation")
            if path.lower().endswith(".h"):
                site.issues.append("header_expansion")
            if template is None:
                site.issues.append("format_unverified")
            group.append(site)
    return group


def discover(sources: dict[str, str | bytes]) -> dict:
    sites = []
    seen_paths = set()
    paths_by_key = defaultdict(set)
    for raw_path, source in sorted(sources.items()):
        path = PurePosixPath(raw_path.replace("\\", "/"))
        if path.is_absolute() or ":" in str(path) or ".." in path.parts or path.suffix.lower() not in _SOURCE_SUFFIX:
            raise ValueError(f"需要项目相对 C 源码路径：{raw_path}")
        if path in seen_paths:
            raise ValueError(f"源码路径重复：{path}")
        seen_paths.add(path)
        paths_by_key[file_key(str(path))].add(str(path))
        text = source.decode("utf-8-sig") if isinstance(source, bytes) else source
        sites.extend(_sites(str(path), text))
    runtime = Counter((site.file_key, site.line) for site in sites)
    stable = Counter(site.binding_key for site in sites)
    for site in sites:
        if len(paths_by_key[site.file_key]) != 1:
            site.issues.append("ambiguous_file_key")
        if runtime[site.file_key, site.line] != 1:
            site.issues.append("ambiguous_runtime_location")
        if stable[site.binding_key] != 1:
            site.issues.append("ambiguous_stable_binding")
    return {"format": "smartcar-log-candidates", "version": 1, "binding": "source_only",
            "sites": [asdict(site) for site in sites]}


def compile_units(root: Path, database: Path) -> set[Path]:
    rows = json.loads(database.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("编译清单必须是 compile_commands.json 数组")
    units = set()
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k] for k in ("directory", "file")):
            raise ValueError("编译清单缺少编译目录或文件")
        directory = database.parent / row["directory"]
        path = (directory / row["file"]).resolve()
        if path.is_relative_to(root) and path.suffix.lower() == ".c":
            units.add(path)
    return units


def read_sources(root: Path, selected: list[Path], units: set[Path] | None = None) -> dict[str, bytes]:
    sources = {}
    if not selected:
        entries = sorted(units or ())
    else:
        entries = [(root / selection).resolve(strict=True) for selection in selected]
    for entry in entries:
        entry.relative_to(root)
        files = entry.rglob("*") if entry.is_dir() else (entry,)
        for path in files:
            if not path.is_file() or path.suffix.lower() not in _SOURCE_SUFFIX:
                continue
            resolved = path.resolve()
            relative = resolved.relative_to(root).as_posix()
            if units is not None and path.suffix.lower() == ".c" and resolved not in units:
                continue
            sources[relative] = path.read_bytes()
    return sources


def main() -> None:
    parser = argparse.ArgumentParser(description="扫描源码中的 LOG 候选点")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, help="使用已链接 ELF/AXF 校验调用点")
    parser.add_argument("--compile-db", type=Path, help="限制为当前 compile_commands.json 的 C 编译单元")
    parser.add_argument("sources", nargs="*", type=Path, help="项目相对 C 文件或目录")
    args = parser.parse_args()
    if not args.sources and not args.compile_db:
        parser.error("请指定源码位置或编译清单")
    try:
        root = args.root.resolve(strict=True)
        database = (root / args.compile_db).resolve(strict=True) if args.compile_db else None
        units = compile_units(root, database) if database else None
        sources = read_sources(root, args.sources, units)
        if args.artifact:
            from .index import MAX_ARTIFACT
            from .log_binding import bind

            with (root / args.artifact).open("rb") as stream:
                index = bind(root, sources, stream.read(MAX_ARTIFACT + 1))
        else:
            index = discover(sources)
        index["selection"] = "compile_database" if database else "explicit_sources"
        print(json.dumps(index, ensure_ascii=True, indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
