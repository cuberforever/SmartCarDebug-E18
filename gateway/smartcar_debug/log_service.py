"""Optional gateway log subscriptions, group merging and live event buffer.

A LOG call site can be requested by several independent consumers:

* an enabled subscription group of the active scheme (stable ``file_key:line``
  keys, matched against the current verified log catalog),
* a temporary subscription shared by the human UI clients (web and VS Code)
  for one device session.  ``mcp:*`` clients keep isolated temporary leases
  so AI subscriptions never overwrite or release what the UI is listening to.

They are merged per call site: the shortest period wins and alarm is OR-ed.
Only the owner gateway sends the merged rules to the MCU.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import json
import re
import secrets
import time

import httpx
from fastapi import HTTPException, Request

from .agent_protocol import FEATURE_LOG, LOG_CAPACITY
from . import schemes as scheme_util
from .log_index import file_key
from .mock import MockTransport
from .remote import RemoteTransport


GROUP_STATE_TEXT = {
    "disabled": "订阅组已停用",
    "empty": "订阅组没有 LOG 调用点",
    "missing_directory": "缺日志目录，无法映射该组 LOG 调用点",
    "missing_sites": "组内 LOG 调用点不在当前日志目录中",
    "partial": "部分 LOG 调用点不在当前日志目录中，已跳过缺失项",
    "ready": "组内 LOG 调用点均已匹配当前日志目录",
}


def site_key(site):
    """Stable key for a catalog row, shared with scheme groups."""
    return f"{site['file_key']}:{site['line']}"


def temporary_key(unit, actor):
    """Key temporary LOG demand for one device session.

    Web and VS Code share one temporary subscription per session so their
    checkboxes, records and renewal stay in sync.  MCP clients keep their own
    ``(principal, client_id)`` scope so AI subscriptions remain independent.
    """
    session = unit.backend.session
    if isinstance(actor, tuple) and len(actor) == 2:
        principal, client = actor
    else:
        principal, client = "local", str(actor)
    scope = (principal, client) if isinstance(client, str) and client.startswith("mcp:") else ("shared",)
    return unit.key, session, scope


def catalog(index, build, artifact):
    if not isinstance(index, dict) or (index.get("format"), index.get("version"), index.get("binding")) != (
            "smartcar-log-index", 1, "dwarf5"):
        raise ValueError("请导入已经过 AXF 校验的日志目录")
    checksum = index.get("artifact_sha256")
    if not build or index.get("build_id") != build or not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("日志目录的固件标识与当前设备不匹配")
    if artifact and checksum != artifact:
        raise ValueError("日志目录来自不同的 AXF")
    sites = index.get("sites")
    if not isinstance(sites, list) or len(sites) > 4096:
        raise ValueError("日志目录条目无效或过多")
    rows = []
    seen = set()
    for site in sites:
        if not isinstance(site, dict) or site.get("eligible") is not True:
            continue
        name, line, key, template = (site.get(field) for field in ("source", "line", "file_key", "format"))
        if (not isinstance(name, str) or not name or len(name) > 320 or re.search(r"[:\\\x00]", name)
                or name.startswith("/") or ".." in name.split("/") or type(line) is not int
                or not 0 < line <= 0xFFFFFFFF or not isinstance(template, str) or len(template) > 2048
                or type(key) is not int or key != file_key(name) or (key, line) in seen):
            raise ValueError("存在无效或重复的日志调用点")
        seen.add((key, line))
        rows.append(dict(id=len(rows) + 1, source=name, line=line, file_key=key, format=template))
    if not rows:
        raise ValueError("目录没有可订阅的调用点")
    return dict(artifact=checksum, sites=rows)


class LogService:
    def __init__(self, bench):
        self.bench = bench
        self.store = bench.store
        self.lock = asyncio.Lock()
        self.temporary = {}
        self.applied = {}
        self.records = defaultdict(lambda: deque(maxlen=200))
        self.errors = {}
        self.retry_after = {}

    # ------------------------------------------------------------------ catalog
    def catalog(self, unit):
        if isinstance(unit.backend, MockTransport):
            name = "demo.c"
            value = {"sites": [dict(id=1, source=name, line=1, file_key=file_key(name), format="speed=%u")]}
        else:
            stored = self.store.get("logs/index/" + str(unit.backend.build_id), {})
            value = stored if isinstance(stored, dict) else {}
        sites = []
        for site in value.get("sites", []):
            if not isinstance(site, dict) or "file_key" not in site or "line" not in site:
                continue
            sites.append(dict(site, key=site_key(site)))
        return dict(value, sites=sites)

    @staticmethod
    def _capability(unit):
        return bool(getattr(unit.backend, "features", 0) & FEATURE_LOG)

    # ------------------------------------------------------------- group helpers
    def _scheme_groups(self, unit):
        active = self.bench.config.get("active_scheme")
        if not active:
            return None, []
        name, scheme = scheme_util.find_scheme(self.bench.config, active)
        if scheme is None:
            return None, []
        return name, scheme_util.groups_for_build(scheme, unit.key, unit.backend.build_id or "")

    def _group_plan(self, unit, catalog_sites):
        """Map enabled groups' stable site keys to catalog ids and report status.

        Groups for another build/device are excluded by ``groups_for_build``;
        disabled groups are reported for the UI but never contribute requests.
        Missing sites are skipped individually and listed per group so a group
        with a partially stale catalog does not take down its matched sites.
        """
        _, groups = self._scheme_groups(unit)
        by_key = {site["key"]: site for site in catalog_sites}
        requests, summaries = [], []
        for group in groups:
            enabled = group.get("log_enabled", group.get("enabled", True)) is True
            keys = []
            for key in group.get("log_sites") or []:
                if isinstance(key, str) and key not in keys:
                    keys.append(key)
            matched, missing, ids = [], [], []
            for key in keys:
                site = by_key.get(key)
                if site is None:
                    missing.append(key)
                else:
                    matched.append(key)
                    ids.append(site["id"])
            if not enabled:
                state = "disabled"
            elif not keys:
                state = "empty"
            elif not catalog_sites:
                state = "missing_directory"
            elif not matched:
                state = "missing_sites"
            elif missing:
                state = "partial"
            else:
                state = "ready"
            period = group.get("log_period_ms", 100)
            if type(period) is not int or not 1 <= period <= 65535:
                period = 100
            alarm = group.get("log_alarm", False) is True
            summary = dict(
                id=group.get("id", ""),
                name=group.get("name", ""),
                order=group.get("order", 0),
                enabled=enabled,
                build_id=group.get("build_id", ""),
                log_sites=keys,
                matched_sites=matched,
                missing_sites=missing,
                site_ids=ids,
                period_ms=period,
                alarm=alarm,
                state=state,
                reason=GROUP_STATE_TEXT[state],
            )
            summaries.append(summary)
            if enabled and ids:
                requests.append(dict(kind="group", group_id=summary["id"], name=summary["name"],
                                     sites=ids, period_ms=period, alarm=alarm))
        return requests, summaries

    # -------------------------------------------------------------------- merge
    def _merge(self, unit, *, add=None, drop=None):
        """Merge group and temporary requests for one unit/session.

        Returns the desired merged rules; it never sends anything to the MCU.
        Only sites present in the current verified catalog are counted, so a
        missing group key cannot consume the 48-site cap.
        """
        session = unit.backend.session
        catalog_sites = self.catalog(unit).get("sites", [])
        by_id = {site["id"]: site for site in catalog_sites}

        group_requests, groups = self._group_plan(unit, catalog_sites)
        requests = list(group_requests)
        if add:
            requests.append(dict(kind="temporary", sites=add.get("sites", []),
                                 period_ms=add.get("period_ms", 100), alarm=add.get("alarm", False)))
        for identity, (_, request) in self.temporary.items():
            if identity != drop and identity[:2] == (unit.key, session):
                requests.append(dict(kind="temporary", sites=request.get("sites", []),
                                     period_ms=request.get("period_ms", 100),
                                     alarm=request.get("alarm", False)))

        selected, sources = {}, {}
        for request in requests:
            sites = request.get("sites")
            period = request.get("period_ms", 100)
            if not isinstance(sites, list) or type(period) is not int or not 1 <= period <= 65535:
                continue
            alarm = request.get("alarm", False) is True
            for site_id in sites:
                if type(site_id) is not int or site_id not in by_id:
                    continue
                previous = selected.get(site_id, (65535, False))
                selected[site_id] = (min(previous[0], period), previous[1] or alarm)
                source = {key: value for key, value in request.items() if key != "sites"}
                source["period_ms"] = period
                source["alarm"] = alarm
                sources.setdefault(site_id, []).append(source)

        rules = tuple(
            (site["file_key"], site["line"], site["id"], selected[site["id"]][0],
             bool(selected[site["id"]][1]))
            for site in catalog_sites if site["id"] in selected
        )
        merged = {}
        for site in catalog_sites:
            if site["id"] not in selected:
                continue
            period, alarm = selected[site["id"]]
            merged[str(site["id"])] = dict(
                id=site["id"], key=site["key"], source=site["source"], line=site["line"],
                period_ms=period, alarm=bool(alarm), sources=sources.get(site["id"], []),
            )
        return {
            "catalog": catalog_sites,
            "group_requests": group_requests,
            "groups": groups,
            "rules": rules,
            "merged": merged,
            "over_limit": len(rules) > LOG_CAPACITY,
        }

    # --------------------------------------------------------------------- view
    def view(self, unit, actor):
        session = unit.backend.session
        temporary = self.temporary.get(temporary_key(unit, actor))
        private = temporary[1]["sites"] if temporary else []
        plan = self._merge(unit)
        stamp = self.applied.get(unit.key)
        rules = [list(rule) for rule in stamp[1]] if stamp and stamp[0] == session else []
        active = [rule[2] for rule in rules]
        group_sites = sorted({site for request in plan["group_requests"] for site in request["sites"]})
        group_site_ids = set(group_sites)
        group_keys = [site["key"] for site in plan["catalog"] if site["id"] in group_site_ids]
        enabled_groups = [item for item in plan["groups"] if item["enabled"]]
        missing_group_sites = sorted({key for item in enabled_groups for key in item["missing_sites"]})
        if not plan["groups"]:
            group_state = "none"
        elif any(item["state"] == "missing_directory" for item in enabled_groups):
            group_state = "missing_directory"
        elif (any(item["state"] == "partial" for item in enabled_groups)
              or (any(item["state"] == "ready" for item in enabled_groups)
                  and any(item["state"] == "missing_sites" for item in enabled_groups))):
            group_state = "partial"
        elif any(item["state"] == "missing_sites" for item in enabled_groups):
            group_state = "missing_sites"
        elif any(item["state"] == "ready" for item in enabled_groups):
            group_state = "ready"
        elif any(item["state"] == "empty" for item in enabled_groups):
            group_state = "empty"
        else:
            group_state = "disabled"
        visible = set(private) | set(group_sites)
        visible.update(active)
        visible.update(plan["merged"].keys())
        visible = {int(site) for site in visible if str(site).isdigit()}
        error = self.errors.get(unit.key)
        if plan["over_limit"]:
            error = f"合并后的日志订阅超过 {LOG_CAPACITY} 点"
        elif error == f"合并后的日志订阅超过 {LOG_CAPACITY} 点":
            error = None
        return dict(
            device_id=unit.key,
            session_id=session,
            build_id=unit.backend.build_id,
            online=unit.backend.online,
            supported=self._capability(unit),
            sites=plan["catalog"],
            active=active,
            rules=rules,
            temporary=private,
            group_sites=group_sites,
            group_keys=group_keys,
            group_state=group_state,
            group_missing_sites=missing_group_sites,
            groups=plan["groups"],
            merged=dict(count=len(plan["rules"]), limit=LOG_CAPACITY,
                        over_limit=plan["over_limit"], sites=plan["merged"]),
            error=error,
            temporary_rules=temporary[1] if temporary else None,
            active_scheme=self.bench.config.get("active_scheme"),
            records=[row for row in self.records[unit.key]
                     if row["session_id"] == session and row["site"] in visible],
            stats=getattr(unit.backend, "log_stats", {}),
        )

    # ------------------------------------------------------------------- change
    async def change(self, unit, actor, body):
        async with self.lock:
            if not unit.backend.online or body.get("session_id") != unit.backend.session or not self._capability(unit):
                raise ValueError("设备离线、会话已过期或固件不支持 LOG")
            action = body.get("action")
            key = temporary_key(unit, actor)
            if action == "import":
                if isinstance(unit.backend, MockTransport):
                    raise ValueError("演示设备使用内置日志目录")
                value = catalog(body.get("index"), unit.backend.build_id, (unit.index or {}).get("artifact"))
                index_key = "logs/index/" + unit.backend.build_id
                previous = self.store.get(index_key)
                if previous and previous != value:
                    raise ValueError("同一构建已有另一份日志目录")
                self.store.put(index_key, value)
            elif action == "renew":
                if key in self.temporary:
                    self.temporary[key] = (time.monotonic() + 15, self.temporary[key][1])
            elif action == "select":
                selected = body.get("sites")
                allowed = {item["id"] for item in self.catalog(unit).get("sites", [])}
                if not isinstance(selected, list) or len(selected) > LOG_CAPACITY or any(
                        type(item) is not int or item not in allowed for item in selected):
                    raise ValueError("订阅点必须来自当前受验证的目录，最多 48 个")
                selected = sorted(set(selected))
                period, alarm = body.get("period_ms", 100), body.get("alarm", False)
                if type(period) is not int or not 1 <= period <= 65535 or type(alarm) is not bool:
                    raise ValueError("日志间隔须为 1–65535 ms，告警优先级须为布尔值")
                request = dict(sites=selected, period_ms=period, alarm=alarm)
                if body.get("persistent", False) is not False:
                    raise ValueError("持久 LOG 请使用共享分组")
                if selected and key not in self.temporary and len(self.temporary) >= 64:
                    raise ValueError("临时日志订阅会话已满")
                # Merges with groups and fails before the temporary
                # entry is stored when the combined request exceeds 48.
                await self._apply(unit, add=request, drop=key)
                if selected:
                    self.temporary[key] = (time.monotonic() + 15, request)
                else:
                    self.temporary.pop(key, None)
            else:
                raise ValueError("未知日志操作")
            return self.view(unit, actor)

    # -------------------------------------------------------------------- apply
    async def _apply(self, unit, *, add=None, drop=None):
        plan = self._merge(unit, add=add, drop=drop)
        if plan["over_limit"]:
            raise ValueError(f"合并后的日志订阅超过 {LOG_CAPACITY} 点")
        rules = plan["rules"]
        session = unit.backend.session
        current = self.applied.get(unit.key)
        changed = not ((session, rules) == current or
                       (not rules and (current is None or current[0] != session)))
        if changed:
            generation = secrets.randbelow(0xFFFFFFFF) + 1
            await unit.backend.configure_logs(build_id=unit.backend.build_id, generation=generation, sites=rules)
            self.applied[unit.key] = session, rules
        # A valid merge (even when it equals the already applied rules) means
        # any previous merge/configure error is no longer current.
        self.errors.pop(unit.key, None)

    async def run(self):
        while True:
            await asyncio.sleep(0.2)
            async with self.lock:
                for key, (deadline, _) in list(self.temporary.items()):
                    unit = self.bench.devices.get(key[0])
                    if deadline <= time.monotonic() or unit is None or unit.backend.session != key[1]:
                        del self.temporary[key]
                for unit in tuple(self.bench.devices.values()):
                    if not unit.backend.online or not self._capability(unit):
                        continue
                    if time.monotonic() >= self.retry_after.get(unit.key, 0):
                        try:
                            await self._apply(unit)
                        except (OSError, TimeoutError) as error:
                            self.errors[unit.key] = str(error)
                            self.retry_after[unit.key] = time.monotonic() + 2
                        except ValueError as error:
                            # Config/merge errors (for example the 48-site cap)
                            # are retried promptly so removing a group clears
                            # the error without a multi-second stale window.
                            self.errors[unit.key] = str(error)
                            self.retry_after[unit.key] = time.monotonic() + 0.2
                    for boot, revision, seq, micros, site, truncated, body in unit.backend.logs():
                        row = dict(session_id=unit.backend.session, boot_id=boot,
                                   revision=revision, sequence=seq, source_us=micros, site=site,
                                   truncated=truncated, text=body)
                        self.records[unit.key].append(row)
                        recorder = getattr(self.bench, "recorder", None)
                        if recorder is not None:
                            try:
                                recorder.record_log(unit, row)
                            except (TypeError, ValueError):
                                pass


def install_routes(app, require_edit, read_principal, bounded_body):
    def remote_log_error(exc):
        detail = str(exc).strip()
        if not detail:
            detail = "连接超时" if isinstance(exc, httpx.TimeoutException) else "连接失败"
        return f"远端日志网关不可达：{detail}"

    @app.get("/api/v1/logs")
    async def get_logs(request: Request, device_id: str, client_id: str = ""):
        service = app.state.log_service
        unit = service.bench.devices.get(device_id)
        if unit is None:
            raise HTTPException(404, "设备不存在")
        if isinstance(unit.backend, RemoteTransport):
            try:
                remote = await unit.backend.request("GET", "logs", params={
                    "device_id": unit.backend.remote["device_id"], "client_id": client_id})
                return dict(remote, device_id=unit.key)
            except httpx.HTTPError as exc:
                raise HTTPException(409, remote_log_error(exc)) from exc
            except (ValueError, OSError, TimeoutError) as exc:
                raise HTTPException(409, str(exc) or "远端日志网关不可达") from exc
        actor = (read_principal(request) or "local", client_id)
        return service.view(unit, actor)

    @app.post("/api/v1/logs")
    async def set_logs(request: Request):
        principal = require_edit(request)
        try:
            data = json.loads(await bounded_body(request, 1024 * 1024))
            if not isinstance(data, dict) or not isinstance(data.get("device_id"), str):
                raise ValueError("请选择设备")
            client = data.get("client_id")
            if not isinstance(client, str) or not 1 <= len(client) <= 80:
                raise ValueError("无效日志客户端")
            service = app.state.log_service
            unit = service.bench.devices.get(data["device_id"])
            if unit is None:
                raise ValueError("设备不存在")
            if isinstance(unit.backend, RemoteTransport):
                if data.get("session_id") != unit.backend.session:
                    raise ValueError("远端设备会话变化")
                data["device_id"] = unit.backend.remote["device_id"]
                try:
                    remote = await unit.backend.request("POST", "logs", json=data)
                except httpx.HTTPError as exc:
                    raise HTTPException(409, remote_log_error(exc)) from exc
                return dict(remote, device_id=unit.key)
            return await service.change(unit, (principal, client), data)
        except (ValueError, OSError, TimeoutError) as exc:
            raise HTTPException(409, str(exc)) from exc
