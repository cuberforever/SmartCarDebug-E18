"""Scheme/group helpers shared by Host and Edge workbenches.

Groups own persistent variable and LOG subscriptions.
"""

from __future__ import annotations

from copy import deepcopy
from uuid import uuid4


SCHEME_FORMAT = "smartcar-scheme"
SCHEME_VERSION = 1
GROUP_FIELDS = ("id", "name", "order", "enabled", "default_enabled", "log_enabled", "default_log_enabled", "build_id", "variables", "log_sites",
                "log_period_ms", "log_alarm")


SCHEME_SECTIONS = ("watch", "plots", "favorites")
SCHEME_ACTIONS = ("scheme_save", "scheme_create", "scheme_copy", "scheme_rename",
                  "scheme_load", "scheme_delete")


class Conflict(ValueError):
    """A concurrent or conflicting edit requires a fresh workspace snapshot."""


def new_id(prefix: str) -> str:
    return prefix + uuid4().hex


def empty_vofa() -> dict:
    return {
        "wave": {"keys": [], "period_ms": 20, "port": 9871},
        "log": {"sites": [], "port": 9872},
    }


def new_scheme(name: str) -> dict:
    return {
        "id": new_id("sch_"),
        "name": name,
        "groups": {},
        "watch": {},
        "plots": {},
        "favorites": {},
        "vofa": empty_vofa(),
    }


def normalize_scheme(scheme: dict, name: str, default_build: str = "") -> dict:
    """Normalize group metadata without importing flat watches."""
    if not isinstance(scheme, dict):
        scheme = {}
    scheme.setdefault("id", new_id("sch_"))
    scheme["name"] = name
    scheme.pop("logs", None)
    for section in ("watch", "plots", "favorites"):
        if not isinstance(scheme.get(section), dict):
            scheme[section] = {}
    if not isinstance(scheme.get("groups"), dict):
        scheme["groups"] = {}
    if not isinstance(scheme.get("vofa"), dict):
        scheme["vofa"] = empty_vofa()
    else:
        wave = scheme["vofa"].setdefault("wave", {})
        log = scheme["vofa"].setdefault("log", {})
        wave.setdefault("keys", [])
        wave.setdefault("period_ms", 20)
        wave.setdefault("port", 9871)
        log.setdefault("sites", [])
        log.setdefault("port", 9872)

    for device_id, groups in list(scheme["groups"].items()):
        if not isinstance(groups, list):
            scheme["groups"][device_id] = []
            continue
        for index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            group.setdefault("id", new_id("grp_"))
            group.setdefault("name", f"组 {index + 1}")
            group.setdefault("order", index)
            group.setdefault("enabled", True)
            group.setdefault("default_enabled", group["enabled"])
            group.setdefault("log_enabled", group["enabled"])
            group.setdefault("default_log_enabled", group["log_enabled"])
            group.setdefault("build_id", default_build)
            if not isinstance(group.get("variables"), dict):
                group["variables"] = {}
            if not isinstance(group.get("log_sites"), list):
                group["log_sites"] = []
            group.setdefault("log_period_ms", 100)
            group.setdefault("log_alarm", False)
    return scheme


def find_scheme(config: dict, reference: str):
    """Return (name, scheme) for a scheme id or legacy scheme name."""
    schemes = config.get("schemes", {})
    if not isinstance(reference, str) or not reference:
        return None, None
    if reference in schemes:
        return reference, schemes[reference]
    for name, scheme in schemes.items():
        if isinstance(scheme, dict) and scheme.get("id") == reference:
            return name, scheme
    return None, None


def groups_for_build(scheme: dict, device_id: str, build_id: str | None = None) -> list[dict]:
    groups = scheme.get("groups", {}).get(device_id, [])
    if build_id is None:
        return list(groups)
    return [group for group in groups if group.get("build_id") in (build_id, "")]


def mirror_watch(scheme: dict, device_id: str) -> None:
    """Recompute the legacy flat watch from enabled groups (old clients)."""
    watch = {}
    for group in scheme.get("groups", {}).get(device_id, []):
        if not group.get("enabled", True):
            continue
        for key, period in (group.get("variables") or {}).items():
            if type(period) is int and 1 <= period <= 65535:
                watch[key] = min(watch.get(key, 65535), period)
    if watch:
        scheme.setdefault("watch", {})[device_id] = watch
    else:
        scheme.setdefault("watch", {}).pop(device_id, None)


def export_scheme(scheme: dict, name: str | None = None) -> dict:
    """Build a portable scheme document without addresses or credentials."""
    data = deepcopy(scheme)
    for device_id, groups in data.get("groups", {}).items():
        for group in groups:
            group["log_enabled"] = group.get("default_log_enabled", group.get("log_enabled", group.get("enabled", True)))
            group["enabled"] = group.get("default_enabled", group.get("enabled", True))
        mirror_watch(data, device_id)
    data["name"] = name or data.get("name", "")
    return {
        "format": SCHEME_FORMAT,
        "version": SCHEME_VERSION,
        "scheme": data,
    }


def validate_group(group: dict, order: int) -> dict:
    """Validate and normalize one client-supplied group."""
    if not isinstance(group, dict):
        raise ValueError("订阅组必须是对象")
    group_id = group.get("id")
    if group_id is None:
        group_id = new_id("grp_")
    if not isinstance(group_id, str) or not 1 <= len(group_id) <= 80:
        raise ValueError("订阅组 id 无效")
    name = group.get("name", "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
        raise ValueError("订阅组名称须为 1–64 个字符")
    enabled = group.get("enabled", True)
    log_enabled = group.get("log_enabled", enabled)
    default_log_enabled = group.get("default_log_enabled", log_enabled)
    if type(log_enabled) is not bool or type(default_log_enabled) is not bool:
        raise ValueError("日志开关须为布尔值")
    default_enabled = group.get("default_enabled", enabled)
    if type(default_enabled) is not bool:
        raise ValueError("订阅组 default_enabled 须为布尔值")
    if type(enabled) is not bool:
        raise ValueError("订阅组 enabled 须为布尔值")
    build_id = group.get("build_id", "")
    if not isinstance(build_id, str) or len(build_id) > 64:
        raise ValueError("订阅组 build_id 无效")
    variables = group.get("variables", {})
    if not isinstance(variables, dict) or len(variables) > 32:
        raise ValueError("订阅组变量表无效或超过 32 项")
    clean_vars = {}
    for key, period in variables.items():
        if not isinstance(key, str) or not key or len(key) > 80:
            raise ValueError("变量 key 无效")
        if type(period) is not int or not 1 <= period <= 65535:
            raise ValueError("采样周期须为 1–65535 ms")
        clean_vars[key] = period
    sites = group.get("log_sites", [])
    if not isinstance(sites, list) or len(sites) > 48 or not all(isinstance(site, str) and site for site in sites):
        raise ValueError("LOG 调用点列表无效或超过 48 项")
    period = group.get("log_period_ms", 100)
    if type(period) is not int or not 1 <= period <= 65535:
        raise ValueError("LOG 间隔须为 1–65535 ms")
    alarm = group.get("log_alarm", False)
    if type(alarm) is not bool:
        raise ValueError("LOG 告警标记无效")
    return {
        "id": group_id,
        "name": name.strip(),
        "order": order,
        "enabled": enabled,
        "default_enabled": default_enabled,
        "log_enabled": log_enabled,
        "default_log_enabled": default_log_enabled,
        "build_id": build_id,
        "variables": clean_vars,
        "log_sites": list(dict.fromkeys(sites)),
        "log_period_ms": period,
        "log_alarm": alarm,
    }


def edit_scheme(config: dict, command: dict, build_id: str) -> bool:
    """Edit a staged workspace. Return whether local sampling must be reapplied."""
    action = command["action"]
    title = command.get("name")
    source_ref = command.get("source") or command.get("copy_from")
    ref = command.get("scheme_id") or source_ref or title
    if action in {"scheme_save", "scheme_create", "scheme_copy", "scheme_rename"}:
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 64:
            raise ValueError("请输入有效的方案名")
        title = title.strip()
    schemes = config["schemes"]
    if action == "scheme_save":
        old = schemes.get(title)
        target = old if isinstance(old, dict) else new_scheme(title)
        target.update(deepcopy({k: config[k] for k in SCHEME_SECTIONS}))
        target = normalize_scheme(target, title, build_id)
        for device_id in target.get("groups", {}):
            mirror_watch(target, device_id)
        schemes[title] = target
        return False
    if action in {"scheme_create", "scheme_copy"}:
        if title in schemes:
            raise Conflict("方案已存在")
        if action == "scheme_copy" and not source_ref:
            raise ValueError("复制方案需要 source")
        if not source_ref:
            schemes[title] = new_scheme(title)
            return False
        _, source = find_scheme(config, source_ref)
        if source is None:
            raise ValueError("找不到要复制的方案")
        target = deepcopy(source)
        target.update(id=new_id("sch_"), name=title)
        for groups in target.get("groups", {}).values():
            for group in groups:
                group["id"] = new_id("grp_")
        schemes[title] = normalize_scheme(target, title)
        config["groups_revision"] = config.get("groups_revision", 0) + 1
        return False

    name, target = find_scheme(config, ref)
    if target is None:
        raise ValueError("找不到方案")
    if action == "scheme_rename":
        if title != name and title in schemes:
            raise Conflict("方案名已存在")
        target["name"] = title
        config["schemes"] = {(title if k == name else k): v for k, v in schemes.items()}
        if config.get("active_scheme") == name:
            config["active_scheme"] = title
        return False
    if action == "scheme_delete":
        del schemes[name]
        if config.get("active_scheme") != name:
            return False
        # Preserve the legacy top-level mirrors and fall back to their demand.
        config["active_scheme"] = None
        return True
    if action != "scheme_load":
        raise ValueError("未知方案操作")
    target = schemes[name] = normalize_scheme(target, name, build_id)
    config.update({k: deepcopy(target.get(k, {})) for k in SCHEME_SECTIONS})
    config["active_scheme"] = name
    return True
