"""Host-side limits for a serial Agent. The board also checks every access."""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class SerialTarget:
    arch: str
    ram: tuple[tuple[int, int], ...]
    wake_cdc: bool = True
    build_id: str | None = None

    @classmethod
    def from_config(cls, value):
        if (not isinstance(value, dict) or not {"arch", "ram"} <= value.keys()
                or set(value) - {"arch", "ram", "wake_cdc", "build_id"}):
            raise ValueError("[serial_target] 需要 arch 和 ram，可选 wake_cdc、build_id")
        if type(value.get("wake_cdc", True)) is not bool:
            raise ValueError("serial_target.wake_cdc 必须是布尔值")
        build = value.get("build_id")
        if "build_id" in value and (not isinstance(build, str) or not re.fullmatch(r"[0-9a-f]{32}", build)
                                    or not int(build, 16)):
            raise ValueError("serial_target.build_id 须为非零的 32 位小写十六进制字符串")
        arch, ranges = value["arch"], value["ram"]
        if not isinstance(arch, str) or not re.fullmatch(r"EM_[A-Z0-9_]{1,30}", arch):
            raise ValueError("serial_target.arch 需要与 ELF 的 e_machine 一致")
        if not isinstance(ranges, list) or not 1 <= len(ranges) <= 32:
            raise ValueError("serial_target.ram 需要 1 至 32 个内存区间")
        checked = []
        for pair in ranges:
            if (not isinstance(pair, list) or len(pair) != 2 or any(type(x) is not int for x in pair)
                    or not 0 < pair[0] < pair[1] <= 1 << 32):
                raise ValueError("serial_target.ram 各区间必须为 [非零起始地址, 结束地址上界)")
            checked.append(tuple(pair))
        checked.sort()
        if any(a[1] > b[0] for a, b in zip(checked, checked[1:])):
            raise ValueError("serial_target.ram 区间不能重叠")
        return cls(arch, tuple(checked), value.get("wake_cdc", True), build)

    def allows(self, address, size):
        return (type(address) is int and type(size) is int and size in (1, 2, 4)
                and address > 0 and address % size == 0 and address + size <= 0xFFFFFFFF
                and any(lo <= address < address + size <= hi for lo, hi in self.ram))


RT1064 = SerialTarget("EM_ARM", ((0x20000000, 0x20070000), (0x20200000, 0x20280000)))
