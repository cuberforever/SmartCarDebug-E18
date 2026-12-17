"""Trusted serial-owner configuration. Never accept RAM ranges from the wire."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re


@dataclass(frozen=True)
class ChipProfile:
    arch: str
    ram: tuple[tuple[int, int], ...]
    build_id: str | None = None

    def allows(self, address: int, size: int) -> bool:
        return (size in (1, 2, 4) and address > 0 and address % size == 0
                and address + size <= 0xffffffff
                and any(lo <= address < address + size <= hi for lo, hi in self.ram))


RT1064 = ChipProfile("EM_ARM", ((0x20000000, 0x20070000), (0x20200000, 0x20280000)))


def serial_profile() -> ChipProfile:
    path = os.environ.get("SMARTCAR_PORT_PROFILE")
    if path is None:
        return RT1064
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取 SMARTCAR_PORT_PROFILE") from exc
    if not isinstance(data, dict) or set(data) != {"arch", "build_id", "ram"}:
        raise ValueError("端口配置仅接受 arch、build_id 和 ram")
    arch, build, ram = data["arch"], data["build_id"], data["ram"]
    if not isinstance(arch, str) or not re.fullmatch(r"EM_[A-Z0-9_]+", arch):
        raise ValueError("arch 必须为 ELF 机器类型")
    if not isinstance(build, str) or not re.fullmatch(r"[0-9a-f]{32}", build) or not int(build, 16):
        raise ValueError("build_id 必须为非零的 32 位小写十六进制字符串")
    if not isinstance(ram, list) or not ram:
        raise ValueError("ram 必须包含可访问的区间")
    ranges = []
    for pair in ram:
        if not isinstance(pair, list) or len(pair) != 2 or not all(
                isinstance(x, str) and re.fullmatch(r"0x[0-9a-fA-F]{1,8}", x) for x in pair):
            raise ValueError("RAM 地址须为十六进制字符串")
        lo, hi = (int(x, 16) for x in pair)
        if not 0 < lo < hi or any(lo < end and start < hi for start, end in ranges):
            raise ValueError("RAM 区间无效或重叠")
        ranges.append((lo, hi))
    return ChipProfile(arch, tuple(ranges), build)
