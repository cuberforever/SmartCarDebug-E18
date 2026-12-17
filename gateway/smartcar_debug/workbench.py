"""Gateway-owned devices, durable configuration and client event delivery."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
import copy
from dataclasses import asdict
import inspect
import math
import re
import struct
import time

from .index import Variable, digest
from .flash_records import FlashRecords
from .history import History
from .mock import MockTransport
from .remote import EdgeStreams, RemoteTransport
from .recording import Recorder
from . import schemes as scheme_util
from .serial_device import SerialTransport, ports
from .agent_protocol import FEATURE_PARAM_FLASH, FEATURE_PARAM_LIST
from .vofa import VofaOutput


TEMPORARY_WATCH_TTL = 15
TEMPORARY_WATCH_ACTIONS = ("watch_temporary", "watch_renew")
SCHEME_SECTIONS = ("watch", "plots", "favorites")
SCHEME_ACTIONS = ("scheme_save", "scheme_create", "scheme_copy", "scheme_rename",
                  "scheme_load", "scheme_delete")
# One device holds at most this many subscription groups across *all* build
# ids.  groups_apply/_set_groups and scheme import share this single limit;
# groups for other builds are kept on apply, so keep + new must fit together.
MAX_SUBSCRIPTION_GROUPS = 32


class Conflict(ValueError):
    pass


class Device:
    def __init__(self, key, name, backend, index=None):
        self.key, self.name, self.backend = key, name, backend
        self.install(index)
        self.last = {}
        # Per-key freshness metadata for ``last``.  Written only when samples
        # actually arrive (never by a write readback) so consumers such as the
        # MCP write gate can tell how old each individual cached value is.
        self.last_seen = {}
        self.history = defaultdict(lambda: deque(maxlen=30_000))
        self.writes = {}
        self.online = backend.online
        self.last_sample_at = None
        self.has_demand = False
        self.last_error = ""
        self.image_enabled = False
        self.last_image = 0.0

    def install(self, index):
        self.index = index
        self.variables = {item["key"]: Variable(**item) for item in index["variables"]} if index else {}

    def clear_latest(self):
        """Drop cached values and their per-key freshness metadata together."""
        self.last.clear()
        self.last_seen.clear()

    def latest(self, *, now_mono=None, now_ms=None):
        """Build this device's ``/api/v1/latest`` entry.

        ``session_id``/``values`` keep their historical shape.  ``per_key``
        carries the freshness of every cached value: the wall-clock receipt
        timestamp, the age measured from the monotonic clock at this call, the
        device-side sample sequence/source timestamp, and the sampling
        generation/session that produced it.  A key that only exists because a
        write readback set ``last`` has no sampling metadata and reports null
        timestamps so callers can fail closed.
        """
        now_mono = time.monotonic() if now_mono is None else float(now_mono)
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        backend = self.backend
        generation = getattr(backend, "generation", None)
        per_key = {}
        newest_sampled_at = None
        newest_age = None
        for key, value in self.last.items():
            seen = self.last_seen.get(key)
            sampled_at_ms = seen.get("sampled_at_ms") if isinstance(seen, dict) else None
            seen_mono = seen.get("monotonic") if isinstance(seen, dict) else None
            if (isinstance(sampled_at_ms, int) and not isinstance(sampled_at_ms, bool)
                    and isinstance(seen_mono, (int, float))):
                age_ms = max(0, int((now_mono - float(seen_mono)) * 1000))
                per_key[key] = {
                    "sampled_at_ms": sampled_at_ms,
                    "age_ms": age_ms,
                    "sequence": seen.get("sequence"),
                    "source_us": seen.get("source_us"),
                    "generation": seen.get("generation"),
                    "session_id": seen.get("session_id"),
                }
                if newest_sampled_at is None or sampled_at_ms > newest_sampled_at:
                    newest_sampled_at = sampled_at_ms
                newest_age = age_ms if newest_age is None else min(newest_age, age_ms)
            else:
                per_key[key] = {"sampled_at_ms": None, "age_ms": None,
                                "sequence": None, "source_us": None,
                                "generation": None, "session_id": None}
        return {
            "session_id": backend.session,
            "values": dict(self.last),
            "generation": generation,
            "sampled_at_ms": newest_sampled_at,
            "age_ms": newest_age,
            "per_key": per_key,
        }

    def state(self):
        unit = self.backend
        param_flash = (unit.remote.get("param_flash", False) if isinstance(unit, RemoteTransport)
                       else bool(getattr(unit, "features", 0) & FEATURE_PARAM_FLASH))
        age_ms = max(0, int((time.monotonic() - self.last_sample_at) * 1000)) if self.last_sample_at else None
        if not unit.online:
            sample_state = "offline"
            link_state = "gateway_unreachable" if isinstance(unit, RemoteTransport) else "offline"
        elif age_ms is not None and age_ms <= 2000:
            sample_state = "fresh"
            link_state = "online"
        elif age_ms is not None:
            sample_state = "stale"
            link_state = "online"
        else:
            sample_state = "waiting" if self.has_demand else "idle"
            link_state = "online"
        last_error = self.last_error or (getattr(unit, "last_error", "") if isinstance(unit, RemoteTransport) else "")
        return dict(device_id=self.key, name=self.name, session_id=unit.session, build_id=unit.build_id,
                    online=unit.online, simulated=isinstance(unit, MockTransport),
                    active_index=self.index["digest"] if self.index else None, protocol=unit.protocol,
                    min_period=unit.min_period, slots=unit.slots, generation=unit.generation,
                    counters=dict(unit.counters), writes=self.writes, image=getattr(unit, "image_supported", False),
                    firmware_stats=getattr(unit, "firmware_stats", {}), param_flash=param_flash,
                    transport="remote" if isinstance(unit, RemoteTransport) else "usb_cdc",
                    link_state=link_state, sample_state=sample_state,
                    last_sample_age_ms=age_ms, last_error=last_error,
                    source="remote" if isinstance(unit, RemoteTransport) else "local",
                    edge_revision=unit.snapshot.get("revision") if isinstance(unit, RemoteTransport) else None,
                    lease={key: value for key, value in (self.lease() or {}).items() if key != "actor"})

    def lease(self):
        control = getattr(self, "controller", None)
        if control and control["until"] > time.monotonic() and control["session"] == self.backend.session:
            return {key: control[key] for key in ("holder", "actor", "until")}
        return None

    def variable(self, key, write=False):
        variable = self.variables.get(key)
        if not variable or not variable.readable or (write and not variable.writable):
            raise ValueError("活动索引没有可访问的此标量")
        if isinstance(self.backend, SerialTransport):
            if not self.backend.profile.allows(variable.address, variable.size):
                raise ValueError("变量地址不在当前芯片允许区间或未对齐")
        return variable

    async def configure(self, desired):
        result = self.backend.configure(desired)
        if inspect.isawaitable(result):
            await result

    async def close(self):
        result = self.backend.close()
        if inspect.isawaitable(result):
            await result


class Client:
    def __init__(self):
        self.status = asyncio.Queue(maxsize=32)
        self.data = deque(maxlen=8)
        self.wake = asyncio.Event()
        self.overrun = False
        self.image = None
        self.image_device = None

    def control(self, item):
        if self.status.full():
            self.overrun = True
        else:
            self.status.put_nowait(item)
        self.wake.set()

    def samples(self, item):
        self.data.append(item)
        self.wake.set()


class Workbench:
    def __init__(self, settings, store, instance):
        self.settings, self.store, self.instance = settings, store, instance
        raw = store.get("workspace", dict(revision=0, selected=None, watch={}, plots={}, favorites={}, schemes={}))
        self.config = self._normalize_config(raw)
        if self.config != raw:
            store.put("workspace", self.config)
        self.flash_records = FlashRecords(store)
        self.log_service = None
        self.devices = {}
        self.clients = set()
        self.requests = OrderedDict()
        self.serial_paths = {}
        self.lock = asyncio.Lock()
        self.last_client = time.monotonic()
        self.idled = False
        self.streams = EdgeStreams(settings.client_ttl)
        self.remote_stamps = {}
        self.vofa = VofaOutput()
        self.temporary_watch = {}
        self.watch_reconfigure = set()
        self.watch_expiry_at = 0.0
        self.history = History(store, settings.data_dir / "recordings")
        # No recorder exists yet at Workbench construction: any still-open
        # session belongs to a previous process that crashed or lost power.
        self.history.reconcile_orphaned_sessions()
        self.recorder = Recorder(settings.data_dir / "recordings", settings.record_min_free, settings.record_quota,
                                 settings.record_segment_seconds, settings.record_segment_bytes,
                                 history=self.history)
        self.record_state = None
        self.record_auto_session = None
        self.managed_wake = asyncio.Event()
        configured = settings.mode == "edge" and not settings.demo and bool(settings.serial_port)
        self.managed = {
            "configured": configured,
            "state": "starting" if configured else "disabled",
            "attempts": 0,
            "last_error": "",
            "retry_at": 0.0,
        }

    def _normalize_config(self, config):
        config.setdefault("revision", 0)
        config.setdefault("selected", None)
        config.setdefault("active_scheme", None)
        config.setdefault("groups_revision", 0)
        for section in ("watch", "plots", "favorites"):
            if not isinstance(config.get(section), dict):
                config[section] = {}
        if not isinstance(config.get("vofa"), dict):
            config["vofa"] = scheme_util.empty_vofa()
        if not isinstance(config.get("schemes"), dict):
            config["schemes"] = {}
        for name in list(config["schemes"]):
            config["schemes"][name] = scheme_util.normalize_scheme(config["schemes"][name], name)
        return config

    def _active_scheme(self, config, reference=None):
        ref = reference or config.get("active_scheme")
        if not ref:
            return None, None, None
        name, scheme = scheme_util.find_scheme(config, ref)
        if scheme is None:
            return None, None, None
        return name, scheme, ref

    def _default_group(self, scheme, device_id, build_id, create=True):
        groups = scheme.setdefault("groups", {}).setdefault(device_id, [])
        wanted = build_id or ""
        for group in groups:
            if group.get("name") == "默认组" and group.get("build_id") in (wanted, ""):
                return group
        if not create:
            return None
        group = scheme_util.validate_group({
            "id": "grp_" + digest([scheme.get("id", ""), device_id, wanted, "default"])[:16],
            "name": "默认组", "order": len(groups), "enabled": True, "build_id": wanted,
            "variables": {}, "log_sites": [], "log_period_ms": 100, "log_alarm": False,
        }, len(groups))
        groups.append(group)
        return group

    def _set_groups(self, config, scheme, device_id, build_id, groups):
        existing = scheme.setdefault("groups", {}).get(device_id, [])
        keep = [group for group in existing if group.get("build_id") not in (build_id or "", "")]
        total = len(keep) + len(groups)
        if total > MAX_SUBSCRIPTION_GROUPS:
            raise ValueError(
                f"设备 {device_id} 的订阅组超过 {MAX_SUBSCRIPTION_GROUPS} 组上限："
                f"其它 build 保留 {len(keep)} 组 + 本次提交 {len(groups)} 组 = {total} 组；"
                f"同一设备跨所有 build 合计不得超过 {MAX_SUBSCRIPTION_GROUPS} 组")
        scheme["groups"][device_id] = keep + groups
        scheme_util.mirror_watch(scheme, device_id)

    def _groups_for_unit(self, scheme, unit, *, applicable=True):
        if scheme is None:
            return [], False
        all_groups = scheme.get("groups", {}).get(unit.key, [])
        if not all_groups:
            return [], False
        build_id = unit.backend.build_id or ""
        return (scheme_util.groups_for_build(scheme, unit.key, build_id) if applicable else all_groups), True

    def _log_catalog_keys(self, unit):
        service = self.log_service
        if service is None:
            return None
        try:
            sites = service.catalog(unit).get("sites", [])
        except (AttributeError, KeyError):
            return None
        return {f"{site.get('file_key')}:{site.get('line')}" for site in sites}

    def _group_unmatched(self, scheme, unit):
        groups, _ = self._groups_for_unit(scheme, unit, applicable=False)
        missing_vars = set()
        missing_sites = set()
        catalog = self._log_catalog_keys(unit)
        for group in groups:
            if group.get("build_id") not in (unit.backend.build_id or "", ""):
                continue
            for key in (group.get("variables") or {}):
                if key not in unit.variables:
                    missing_vars.add(key)
            if catalog is not None:
                for site in group.get("log_sites") or []:
                    if site not in catalog:
                        missing_sites.add(site)
        return {"variables": sorted(missing_vars), "log_sites": sorted(missing_sites)}

    def _scheme_info(self, config, key, unit):
        if isinstance(unit.backend, RemoteTransport):
            owner = unit.backend.remote.get("device_id")
            remote = unit.backend.snapshot.get("device_schemes", {}).get(owner, {})
            if remote:
                result = copy.deepcopy(remote)
                result.setdefault("names", sorted(unit.backend.snapshot.get("schemes", {})))
                result.setdefault("active", unit.backend.snapshot.get("active_scheme"))
                result.setdefault("watch", unit.backend.snapshot.get("watch", {}).get(owner, {}))
                return result
            plans = unit.backend.snapshot.get("schemes", {})
            return dict(names=sorted(plans), active=unit.backend.snapshot.get("active_scheme"),
                        watch={name: plan.get("watch", {}).get(owner, {}) for name, plan in plans.items()},
                        groups=[], groups_revision=unit.backend.snapshot.get("groups_revision", 0),
                        build_id=unit.backend.build_id)
        name, scheme, _ = self._active_scheme(config)
        groups = []
        if scheme:
            groups, _ = self._groups_for_unit(scheme, unit, applicable=True)
            groups = copy.deepcopy(groups)
        return dict(
            names=sorted(config.get("schemes", {})),
            active=name,
            active_id=scheme.get("id") if scheme else None,
            watch=copy.deepcopy((scheme or {}).get("watch", {}).get(key, {})),
            groups=groups,
            manual_watch=dict(self.temporary_watch.get(
                (key, unit.backend.session, ("shared",)), (0, {}))[1]) if unit.backend.online else {},
            groups_revision=config.get("groups_revision", 0),
            build_id=unit.backend.build_id,
            vofa=copy.deepcopy((scheme or {}).get("vofa", scheme_util.empty_vofa())),
            unmatched=self._group_unmatched(scheme, unit) if scheme else {"variables": [], "log_sites": []},
        )

    def managed_view(self):
        state = dict(self.managed)
        retry_at = state.pop("retry_at", 0.0)
        state["retry_in_ms"] = max(0, int((retry_at - time.monotonic()) * 1000)) if retry_at else 0
        state["retry_at"] = int(time.time() * 1000) + state["retry_in_ms"] if state["retry_in_ms"] else None
        state["paused"] = bool(self.config.get("stop_managed_serial"))
        state["port"] = self.settings.serial_port if self.settings.mode == "edge" else ""
        return state

    def set_managed(self, state, *, attempts=None, error=None, retry_ms=0):
        previous = (self.managed["state"], self.managed["attempts"], self.managed["last_error"],
                    bool(self.managed["retry_at"]))
        self.managed["state"] = state
        if attempts is not None:
            self.managed["attempts"] = attempts
        if error is not None:
            self.managed["last_error"] = error
        self.managed["retry_at"] = time.monotonic() + retry_ms / 1000 if retry_ms else 0.0
        return previous != (self.managed["state"], self.managed["attempts"], self.managed["last_error"],
                            bool(self.managed["retry_at"]))

    async def recover_managed(self):
        if self.settings.mode != "edge" or self.settings.demo or not self.settings.serial_port:
            raise ValueError("当前网关没有由配置管理的 Edge 串口")
        import copy

        async with self.lock:
            config = copy.deepcopy(self.config)
            self.managed["retry_at"] = 0.0
            self.managed["last_error"] = ""
            self.managed["state"] = "connecting"
            if config.get("stop_managed_serial"):
                config["stop_managed_serial"] = False
                self.commit(config)
            else:
                self.publish()
            self.managed_wake.set()
        return self.managed_view()

    def snapshot(self):
        config = copy.deepcopy(self.config)
        device_schemes = {}
        for key, device in self.devices.items():
            backend = device.backend
            if isinstance(backend, RemoteTransport):
                for section in SCHEME_SECTIONS:
                    config[section][key] = backend.snapshot.get(section, {}).get(backend.remote.get("device_id"), {})
                owner = backend.remote.get("device_id")
                config.setdefault("mcp_allowed", {})[key] = backend.snapshot.get("mcp_allowed", {}).get(owner, {})
            device_schemes[key] = self._scheme_info(config, key, device)
        selected = self.devices.get(config["selected"])
        recording = (selected.backend.snapshot.get("recording", {}) if selected and
                     isinstance(selected.backend, RemoteTransport) else self.recorder.state())
        return copy.deepcopy(dict(type="snapshot", instance_id=self.instance, workspace_id="default",
                                  **config, device_schemes=device_schemes,
                                  managed=self.managed_view(),
                                  devices=[d.state() for d in self.devices.values()], recording=recording))

    def publish(self, item=None):
        item = item or self.snapshot()
        for client in self.clients:
            client.control(item)

    def add_device(self, key, name, backend, index=None):
        # A physical device session starts from the saved switches. Host proxies
        # use the Edge snapshot directly and must not reset a live Edge session.
        if not isinstance(backend, RemoteTransport):
            for name, scheme in self.config.get("schemes", {}).items():
                groups = scheme.get("groups", {}).get(key, [])
                if not groups:
                    continue
                for group in groups:
                    group["log_enabled"] = group.get("default_log_enabled", group.get("log_enabled", group.get("enabled", True)))
                    group["enabled"] = group.get("default_enabled", group.get("enabled", True))
                scheme_util.mirror_watch(scheme, key)
                if name == self.config.get("active_scheme"):
                    self.config["watch"].pop(key, None)
                    if key in scheme["watch"]:
                        self.config["watch"][key] = dict(scheme["watch"][key])
        self.devices[key] = Device(key, name, backend, index)
        if self.settings.mode == "edge" and not isinstance(backend, RemoteTransport):
            self.config["selected"] = key
        elif self.config.get("selected") is None or self.config.get("selected") not in self.devices:
            self.config["selected"] = key

    def commit(self, config):
        config["revision"] += 1
        self.store.put("workspace", config)
        self.config = config
        result = self.snapshot()
        self.publish(result)
        return result

    def _demand_map(self, unit, config=None):
        """Merge every active consumer for one physical device.

        Groups, legacy watch, plots, temporary watchers, recording, VOFA wave
        and external (MCP) demand all share one deduplicated variable map.
        """
        config = config or self.config
        state = {}
        build_id = unit.backend.build_id or ""
        minimum = max(1, unit.backend.min_period or 1)

        def add(consumer, key, period, detail=None):
            if key not in unit.variables or type(period) is not int:
                return
            period = max(minimum, min(65535, period))
            item = state.setdefault(key, {"variable": unit.variables[key], "requests": {}, "details": {}})
            if consumer not in item["requests"] or period < item["requests"][consumer]:
                item["requests"][consumer] = period
            if detail is not None:
                item["details"][consumer] = detail

        name, scheme, _ = self._active_scheme(config)
        groups_any = False
        if scheme:
            groups_any = bool(scheme.get("groups", {}).get(unit.key, []))
            groups, _ = self._groups_for_unit(scheme, unit, applicable=True)
            for group in groups:
                if not group.get("enabled", True):
                    continue
                for key, period in (group.get("variables") or {}).items():
                    add("group:" + group["id"], key, period,
                        {"kind": "group", "group_id": group["id"], "name": group.get("name", "")})
        if not groups_any:
            for key, period in config.get("watch", {}).get(unit.key, {}).items():
                add("watch", key, period, {"kind": "watch"})
        for key, period in config.get("plots", {}).get(unit.key, {}).items():
            add("plot", key, period, {"kind": "plot"})
        for identity, (_, entries) in self.temporary_watch.items():
            if identity[:2] == (unit.key, unit.backend.session):
                for key, period in entries.items():
                    add("temporary", key, period, {"kind": "temporary"})
        if self.recorder.active and self.recorder.device == unit.key:
            for key, (variable, period) in self.recorder.demand.items():
                add("recording", key, period, {"kind": "recording"})
        if (getattr(self.vofa, "socket", None) is not None and self.vofa.device == unit.key and
                getattr(self.vofa, "session", None) == unit.backend.session and
                getattr(self.vofa, "index", None) == (unit.index or {}).get("digest")):
            for key in getattr(self.vofa, "keys", set()):
                add("vofa_wave", key, getattr(self.vofa, "period_ms", 20), {"kind": "vofa_wave"})
        for key, period in getattr(self, "external_demand", {}).get(unit.key, {}).items():
            add("mcp", key, period, {"kind": "mcp"})
        return state

    def desired(self, unit, config=None):
        state = self._demand_map(unit, config)
        result = {}
        for key, item in state.items():
            if item["requests"]:
                result[key] = (item["variable"], max(unit.backend.min_period or 1, min(item["requests"].values())))
        unit.has_demand = bool(result)
        return result

    def demand_view(self, unit):
        state = self._demand_map(unit)
        variables = {}
        for key, item in state.items():
            if not item["requests"]:
                continue
            effective = max(unit.backend.min_period or 1, min(item["requests"].values()))
            consumers = []
            for consumer, period in sorted(item["requests"].items()):
                detail = item["details"].get(consumer, {"kind": consumer.split(":", 1)[0]})
                consumers.append({**detail, "consumer": consumer, "period_ms": period})
            variables[key] = {
                "name": item["variable"].name,
                "type_name": item["variable"].type_name,
                "size": item["variable"].size,
                "requested_period_ms": min(item["requests"].values()),
                "effective_period_ms": effective,
                "consumers": consumers,
            }
        return {
            "device_id": unit.key,
            "build_id": unit.backend.build_id,
            "session_id": unit.backend.session,
            "variables": variables,
            "log_sites": self._log_demand_view(unit),
        }

    def _log_demand_view(self, unit):
        service = self.log_service
        if service is None:
            return {}
        try:
            view = service.view(unit, "local")
        except (AttributeError, KeyError):
            return {}
        catalog = {site.get("id"): site for site in service.catalog(unit).get("sites", [])}
        result = {}
        for site_id in view.get("active", []):
            site = catalog.get(site_id, {})
            rule = next((r for r in view.get("rules", []) if r[2] == site_id), None)
            result[f"{site.get('file_key')}:{site.get('line')}" if site else str(site_id)] = {
                "source": site.get("source"), "line": site.get("line"),
                "period_ms": rule[3] if rule else None,
                "alarm": bool(rule[4]) if rule else False,
            }
        return result

    async def record(self, unit, action, periods=None):
        if self.settings.mode != "edge" or (self.recorder.active and self.recorder.device != unit.key):
            raise ValueError("录制只能在数据源所属的 Edge 操作")
        if action == "record_stop":
            self.recorder.stop("用户停止")
            if unit.backend.online:
                await unit.configure(self.desired(unit, self.config))
        else:
            if not unit.backend.online or not unit.index or not unit.backend.build_id:
                raise ValueError("录制前需确认固件与索引")
            demand = self.desired(unit, self.config)
            if periods:
                demand = {key: (unit.variable(key), period) for key, period in periods.items()}
            if not demand:
                raise ValueError("先选择需要记录的 Watch 或波形")
            self.recorder.start(unit, demand)
            try:
                await unit.configure(self.desired(unit, self.config))
            except BaseException:
                self.recorder.stop("采样配置申请失败")
                raise
        self.publish()
        return self.recorder.state()

    async def activate(self, unit, index):
        backend = unit.backend
        if (index["arch"], index["endian"], index["bits"]) != (backend.arch, backend.endian, backend.bits):
            raise ValueError("索引的架构、字节序或地址宽度不匹配")
        if not backend.build_id:
            raise ValueError("设备未提供可验证的固件标识")
        if index["build_id"] != backend.build_id:
            raise ValueError("索引已保存为候选，运行中的固件标识不同")
        await unit.configure({})
        previous = unit.index
        unit.install(index)
        try:
            await unit.configure(self.desired(unit, self.config))
        except BaseException:
            unit.install(previous)
            if backend.online:
                await unit.configure(self.desired(unit, self.config))
            raise
        unit.clear_latest()
        unit.history.clear()
        unit.writes.clear()

    async def connect_serial(self, port_id, path=None, baud=None):
        candidates = [entry for entry in await asyncio.to_thread(ports) if entry["stable_id"] == port_id
                      and (not path or entry["port"] == path)]
        configured_match = self.settings.mode == "edge" and path and path == self.settings.serial_port
        if configured_match and not candidates:
            import os
            canonical_path = os.path.realpath(path)
            candidates = [entry for entry in await asyncio.to_thread(ports)
                          if os.path.realpath(entry["port"]) == canonical_path]
        if len(candidates) != 1:
            raise ValueError("请选择唯一且仍存在的串口")
        entry = candidates[0]
        port = entry["port"]
        key = "serial-" + digest(entry["stable_id"])[:16]
        async with self.lock:
            if self.settings.demo:
                raise ValueError("模拟模式与真实串口隔离")
            if self.settings.mode == "edge" and any(unit.backend.online and unit.key != key for unit in self.devices.values()):
                raise ValueError("一台 Edge 只管理一颗 MCU")
            if key in self.devices and self.devices[key].backend.online:
                if self.settings.mode == "edge" and self.config.get("selected") != key:
                    return dict(self.commit(dict(self.config, selected=key)), connected_device=key)
                return dict(self.snapshot(), connected_device=key)
            if key in self.devices:
                await self.devices[key].close()
            if self.settings.mode == "edge":
                for other_key, other in list(self.devices.items()):
                    if other_key != key:
                        await other.close()
                        self.devices.pop(other_key, None)
            selected_baud = self.settings.baud if baud is None else baud
            if type(selected_baud) is not int or not 1200 <= selected_baud <= 4_000_000:
                raise ValueError("串口波特率无效")
            backend = await SerialTransport(port, selected_baud).connect()
            self.add_device(key, entry["name"], backend)
            self.serial_paths[key] = port
            index = next((row for row in self.store.list_indexes() if backend.build_id and
                          row["build_id"] == backend.build_id), None)
            if index:
                try:
                    await self.activate(self.devices[key], self.store.index(index["digest"]))
                except (ValueError, OSError, TimeoutError):
                    pass
            return dict(self.commit(dict(self.config, stop_managed_serial=False)), connected_device=key)

    async def connect_remote(self, endpoint, edge_id, alias, token):
        if self.settings.mode != "host":
            raise ValueError("只有 Host 可以加入远端车辆")
        if not all(isinstance(field, str) and 0 < len(field) <= 255 for field in (endpoint, edge_id, alias)):
            raise ValueError("请输入目标地址、车辆标识和别名")
        if not isinstance(token, str) or len(token) > 256:
            raise ValueError("配对凭据格式无效")
        key = "edge-" + digest(edge_id)[:16]
        async with self.lock:
            previous = self.devices.get(key)
            if previous:
                current = previous.backend
                if current.endpoint != endpoint.rstrip("/"):
                    raise Conflict("同一车辆标识已经绑定到其他地址")
            backend = RemoteTransport(endpoint, alias, edge_id, token, self.settings.remote_ca)
            try:
                await backend.connect()
                if backend.index:
                    self.store.insert(backend.index, "edge-cache")
            except BaseException:
                await backend.close()
                raise
            if previous:
                await previous.close()
            self.add_device(key, alias, backend, backend.index)
            directory = self.store.get("edges", {})
            directory[edge_id] = dict(endpoint=endpoint, edge_id=edge_id, alias=alias)
            self.store.put("edges", directory)
            return dict(self.commit(dict(self.config)), connected_device=key)

    async def remote_change(self, unit, command):
        backend = unit.backend
        if not backend.online:
            raise ValueError("车辆离线")
        base_revision = command.get("edge_revision")
        if base_revision is None and command.get("action") in TEMPORARY_WATCH_ACTIONS:
            base_revision = backend.snapshot.get("revision")
        request = dict(command, device_id=backend.remote["device_id"], session_id=backend.session,
                       base_revision=base_revision)
        if request["action"] not in TEMPORARY_WATCH_ACTIONS and request["base_revision"] != backend.snapshot["revision"]:
            raise Conflict("车端方案版本已更新")
        if request["action"] == "bind":
            try:
                index = self.store.index(request["index"])
            except KeyError as exc:
                raise ValueError("找不到本机索引") from exc
            if not index["build_id"] or index["build_id"] != backend.build_id:
                raise ValueError("车端固件标识与本机索引不匹配")
            remote_indexes = await backend.request("GET", "indexes")
            if all(row["digest"] != index["digest"] for row in remote_indexes):
                await backend.request("POST", "indexes/import", json=index)
        answer = await backend.request("POST", "workspace", json=request)
        await backend.refresh()
        if backend.index:
            self.store.insert(backend.index, "edge-cache")
        unit.install(backend.index)
        unit.writes = backend.remote.get("writes", {})
        self.publish()
        if answer.get("type") == "snapshot":
            return self.snapshot()
        return dict(answer, device_id=unit.key) if "device_id" in answer else answer

    async def change(self, command, principal="local"):
        import copy
        request, caller = command.get("request_id"), command.get("client_id")
        if not all(isinstance(item, str) and 1 <= len(item) <= 100 for item in (request, caller)):
            raise ValueError("缺少请求或客户端身份")
        if command.get("workspace_id", "default") != "default":
            raise ValueError("找不到工作区")
        key = (principal, caller, request)
        signature = digest(command)
        async with self.lock:
            if key in self.requests:
                previous_signature, answer = self.requests[key]
                if previous_signature != signature:
                    raise Conflict("请求 ID 已被另一个操作使用")
                return answer
            revision = command.get("base_revision")
            action = command.get("action")
            if type(revision) is not int or (revision != self.config["revision"] and action not in TEMPORARY_WATCH_ACTIONS):
                raise Conflict("工作区版本已更新")
            config = copy.deepcopy(self.config)
            requested_device = command.get("device_id")
            if requested_device is not None and not isinstance(requested_device, str):
                raise ValueError("找不到设备")
            unit = self.devices.get(requested_device)
            if not requested_device and action in SCHEME_ACTIONS:
                # Old clients omit device_id for scheme actions.  When the
                # selected device is a remote Edge, default those actions to
                # that Edge instead of silently mutating the Host workspace.
                selected = self.devices.get(config.get("selected"))
                if selected is not None and isinstance(selected.backend, RemoteTransport):
                    unit = selected
                    if not command.get("session_id"):
                        command = dict(command, session_id=selected.backend.session)
            if action in SCHEME_ACTIONS and requested_device and unit is None:
                # An explicitly named target must exist.  Never fall through
                # to a Host-local scheme mutation for an unknown/mistyped
                # device_id (not even when a remote Edge happens to be
                # selected); only an omitted device_id defaults to the
                # selected Edge.  A known local device id while a remote Edge
                # is selected keeps its existing local semantics.
                raise ValueError("找不到设备")
            if action == "mcp_permission" or (caller.startswith("mcp:") and action in ("write", "flash_remove")):
                if not unit or config["selected"] != unit.key or command.get("session_id") != unit.backend.session:
                    raise Conflict("设备选择或连接已切换")
                if not unit.index or command.get("index") != unit.index["digest"]:
                    raise Conflict("活动索引已切换")
                variable = unit.variable(command.get("key"), write=True)
                if action == "mcp_permission":
                    if type(command.get("allowed")) is not bool:
                        raise ValueError("allowed 必须是布尔值")
                else:
                    if action == "write" and type(command.get("persist", False)) is not bool:
                        raise ValueError("Flash 保存标记无效")
                    source, owner = config, unit.key
                    if isinstance(unit.backend, RemoteTransport):
                        source, owner = unit.backend.snapshot, unit.backend.remote.get("device_id")
                    permissions = source.get("mcp_allowed", {}).get(owner, {})
                    if permissions.get(unit.index["digest"], {}).get(variable.key) is not True:
                        raise Conflict("该变量未允许 MCP 修改")
            if unit and isinstance(unit.backend, RemoteTransport) and action != "select":
                if command.get("session_id") != unit.backend.session or (
                        action in ("write", "flash_remove") and unit.key != config["selected"]):
                    raise Conflict("车辆会话或目标已切换")
                if action == "flash_remove":
                    if type(command.get("edge_revision")) is not int:
                        raise Conflict("缺少车端版本")
                    self.flash_target(unit, command)
                answer = await self.remote_change(unit, command)
                self.remember(key, signature, answer)
                return answer
            if action == "select":
                if not unit:
                    raise ValueError("找不到设备")
                config["selected"] = unit.key
            elif action in SCHEME_ACTIONS:
                title = command.get("name")
                source_ref = command.get("source") or command.get("copy_from")
                ref = command.get("scheme_id") or source_ref or title
                if action in {"scheme_save", "scheme_create", "scheme_copy", "scheme_rename"}:
                    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 64:
                        raise ValueError("请输入有效的方案名")
                    title = title.strip()
                if action == "scheme_save":
                    old = config["schemes"].get(title)
                    target = old if isinstance(old, dict) else scheme_util.new_scheme(title)
                    target.update(copy.deepcopy({k: config[k] for k in SCHEME_SECTIONS}))
                    build = (unit.backend.build_id if unit is not None else "") or ""
                    target = scheme_util.normalize_scheme(target, title, build)
                    for device_id in target.get("groups", {}):
                        scheme_util.mirror_watch(target, device_id)
                    config["schemes"][title] = target
                elif action in {"scheme_create", "scheme_copy"}:
                    if title in config["schemes"]:
                        raise Conflict("方案已存在")
                    if action == "scheme_copy" and not source_ref:
                        raise ValueError("复制方案需要 source")
                    if source_ref:
                        _, source = scheme_util.find_scheme(config, source_ref)
                        if source is None:
                            raise ValueError("找不到要复制的方案")
                        target = copy.deepcopy(source)
                        target["id"] = scheme_util.new_id("sch_")
                        target["name"] = title
                        for groups in target.get("groups", {}).values():
                            for group in groups:
                                group["id"] = scheme_util.new_id("grp_")
                        config["schemes"][title] = scheme_util.normalize_scheme(target, title)
                        config["groups_revision"] = config.get("groups_revision", 0) + 1
                    else:
                        config["schemes"][title] = scheme_util.new_scheme(title)
                elif action == "scheme_rename":
                    old_name, target = scheme_util.find_scheme(config, ref)
                    if target is None:
                        raise ValueError("找不到方案")
                    if title != old_name and title in config["schemes"]:
                        raise Conflict("方案名已存在")
                    target["name"] = title
                    rebuilt = {}
                    for name, value in config["schemes"].items():
                        rebuilt[title if name == old_name else name] = target if name == old_name else value
                    config["schemes"] = rebuilt
                    if config.get("active_scheme") == old_name:
                        config["active_scheme"] = title
                else:
                    name, target = scheme_util.find_scheme(config, ref)
                    if target is None:
                        raise ValueError("找不到方案")
                    if action == "scheme_delete":
                        active_deleted = config.get("active_scheme") == name
                        del config["schemes"][name]
                        if active_deleted:
                            config["active_scheme"] = None
                            # Top-level watch/plots/favorites are retained (old
                            # clients keep their last mirror).  With the active
                            # scheme gone, demand now falls back to that retained
                            # config, so online local devices must be moved to the
                            # post-delete demand; otherwise /demand and the MCU's
                            # actual sampling periods diverge.  Roll back every
                            # attempted device if any of them rejects the change.
                            changed = []
                            try:
                                for device in self.devices.values():
                                    if device.backend.online and not isinstance(device.backend, RemoteTransport):
                                        changed.append(device)
                                        await device.configure(self.desired(device, config))
                            except Exception:
                                for device in changed:
                                    await device.configure(self.desired(device, self.config))
                                raise
                    else:
                        target = scheme_util.normalize_scheme(target, name,
                                                              (unit.backend.build_id if unit is not None else "") or "")
                        config["schemes"][name] = target
                        config.update({k: copy.deepcopy(target.get(k, {})) for k in SCHEME_SECTIONS})
                        config["active_scheme"] = name
                        changed = []
                        try:
                            for device in self.devices.values():
                                if device.backend.online and not isinstance(device.backend, RemoteTransport):
                                    await device.configure(self.desired(device, config))
                                    changed.append(device)
                        except Exception:
                            for device in changed:
                                await device.configure(self.desired(device, self.config))
                            raise
            else:
                if not unit or command.get("session_id") != unit.backend.session:
                    raise Conflict("设备连接已切换")
                if action == "mcp_permission":
                    allowed = config.setdefault("mcp_allowed", {}).setdefault(unit.key, {}).setdefault(
                        unit.index["digest"], {})
                    if command["allowed"]:
                        allowed[variable.key] = True
                    else:
                        allowed.pop(variable.key, None)
                elif action == "bind":
                    if self.recorder.active:
                        self.recorder.stop("索引变更")
                    try:
                        index = self.store.index(command["index"])
                    except KeyError as exc:
                        raise ValueError("找不到候选索引") from exc
                    await self.activate(unit, index)
                elif action == "disconnect":
                    await unit.close()
                    if self.settings.mode == "edge":
                        config["stop_managed_serial"] = True
                        self.managed["state"] = "paused"
                        self.managed["retry_at"] = 0.0
                elif action in {"record_start", "record_stop"}:
                    answer = await self.record(unit, action)
                    self.remember(key, signature, answer)
                    return answer
                elif action in {"control", "release"}:
                    answer = self.control(unit, (principal, caller), command)
                    self.remember(key, signature, answer)
                    return answer
                elif action in ("write", "flash_remove"):
                    if self.settings.mode == "edge":
                        lease = unit.lease()
                        if (not lease or lease["actor"] != (principal, caller)
                                or command.get("control_id") != unit.controller["id"]):
                            raise Conflict("需要有效的本车控制权")
                    if action == "flash_remove":
                        answer = await self.remove_flash(unit, command, (principal, caller))
                    else:
                        answer = await self.write(unit, command, principal)
                    self.remember(key, signature, answer)
                    return answer
                elif action in TEMPORARY_WATCH_ACTIONS:
                    answer = await self.change_temporary_watch(unit, (principal, caller), command)
                    self.remember(key, signature, answer)
                    return answer
                elif action == "groups_apply":
                    await self.apply_groups(config, unit, command)
                elif action == "vofa_save":
                    await self.save_vofa(config, unit, command)
                else:
                    await self.update_watch(config, unit, command)
            answer = self.commit(config) if config != self.config or action in {"bind", "disconnect"} else self.snapshot()
            self.remember(key, signature, answer)
            return answer

    def control(self, unit, actor, command):
        import secrets
        lease = unit.lease()
        if self.settings.mode != "edge" or not unit.backend.online or not unit.backend.build_id:
            raise ValueError("设备尚未建立可验证的车端会话")
        if lease and lease["actor"] != actor:
            raise Conflict(f"控制权由 {lease['holder']} 持有")
        previous = unit.controller["id"] if lease else None
        if command["action"] == "release":
            if previous != command.get("control_id"):
                raise Conflict("控制权已失效")
            unit.controller = None
            self.publish()
            return dict(control_id=None)
        control_id = previous or secrets.token_urlsafe(24)
        unit.controller = dict(id=control_id, actor=actor, holder=actor[0],
                               until=time.monotonic() + 30, session=unit.backend.session)
        self.publish()
        return dict(control_id=control_id, expires_in=30)

    def remember(self, key, signature, answer):
        self.requests[key] = (signature, answer)
        if len(self.requests) > 256:
            self.requests.popitem(last=False)

    async def apply_groups(self, config, unit, command):
        name, scheme, _ = self._active_scheme(
            config, command.get("scheme_id") or command.get("scheme"))
        if scheme is None:
            raise ValueError("请先选择方案")
        base_groups = command.get("base_groups_revision")
        if base_groups is not None and base_groups != config.get("groups_revision", 0):
            raise Conflict("订阅组版本已更新")
        build_id = command.get("build_id") or unit.backend.build_id or ""
        raw = command.get("groups")
        if not isinstance(raw, list) or len(raw) > MAX_SUBSCRIPTION_GROUPS:
            raise ValueError(f"groups 必须是数组且不超过 {MAX_SUBSCRIPTION_GROUPS} 组")
        cleaned, seen = [], set()
        min_period = max(1, unit.backend.min_period or 1)
        for index, item in enumerate(raw):
            group = scheme_util.validate_group(item, index)
            if group["id"] in seen:
                raise ValueError("订阅组 id 重复")
            seen.add(group["id"])
            if build_id and group["build_id"] and group["build_id"] != build_id:
                raise ValueError("订阅组 build_id 与当前固件不一致")
            group["build_id"] = build_id or group["build_id"]
            for key, period in group["variables"].items():
                if period < min_period:
                    raise ValueError("采样周期超出设备能力")
            if any(not re.fullmatch(r"\d+:\d+", site) for site in group["log_sites"]):
                raise ValueError("LOG 站点 key 格式无效")
            cleaned.append(group)
        self._set_groups(config, scheme, unit.key, build_id, cleaned)
        config["groups_revision"] = config.get("groups_revision", 0) + 1
        config["schemes"][name] = scheme
        if config.get("active_scheme") == name and unit.backend.online and unit.index:
            mirror = scheme.get("watch", {}).get(unit.key, {})
            if mirror:
                config.setdefault("watch", {})[unit.key] = dict(mirror)
            else:
                config.setdefault("watch", {}).pop(unit.key, None)
            await unit.configure(self.desired(unit, config))

    async def save_vofa(self, config, unit, command):
        name, scheme, _ = self._active_scheme(
            config, command.get("scheme_id") or command.get("scheme"))
        target = scheme if scheme is not None else config
        current = target.setdefault("vofa", scheme_util.empty_vofa())
        wave = command.get("wave")
        log = command.get("log")
        if wave is not None:
            if not isinstance(wave, dict):
                raise ValueError("vofa.wave 必须是对象")
            keys = wave.get("keys", current.get("wave", {}).get("keys", []))
            if not isinstance(keys, list) or len(keys) > 32 or not all(isinstance(key, str) for key in keys):
                raise ValueError("VOFA 波形变量列表无效")
            if len(set(keys)) != len(keys):
                raise ValueError("VOFA 波形变量重复")
            port = wave.get("port", current.get("wave", {}).get("port", 9871))
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError("UDP 端口须在 1024–65535 之间")
            period = wave.get("period_ms", current.get("wave", {}).get("period_ms", 20))
            if type(period) is not int or not 1 <= period <= 65535:
                raise ValueError("VOFA 采样周期须为 1–65535 ms")
            current["wave"] = {"keys": list(keys), "port": port, "period_ms": period}
        if log is not None:
            if not isinstance(log, dict):
                raise ValueError("vofa.log 必须是对象")
            sites = log.get("sites", current.get("log", {}).get("sites", []))
            if not isinstance(sites, list) or len(sites) > 48 or not all(
                    isinstance(site, str) and re.fullmatch(r"\d+:\d+", site) for site in sites):
                raise ValueError("VOFA LOG 调用点列表无效")
            port = log.get("port", current.get("log", {}).get("port", 9872))
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError("UDP 端口须在 1024–65535 之间")
            current["log"] = {"sites": list(dict.fromkeys(sites)), "port": port}
        if scheme is None:
            config["vofa"] = current

    async def reconnect(self, key, session_id=None):
        """Reconnect one known physical device without guessing a new one."""
        unit = self.devices.get(key)
        if unit is None:
            raise ValueError("找不到设备")
        if isinstance(unit.backend, RemoteTransport):
            raise ValueError("远端设备请通过 Host 代理恢复")
        if self.settings.mode == "edge":
            if session_id and session_id != unit.backend.session:
                raise Conflict("设备会话已切换")
            return await self.recover_managed()
        path = self.serial_paths.get(key)
        if not path:
            raise ValueError("没有任何已知串口路径，请手动选择设备")
        entries = [entry for entry in await asyncio.to_thread(ports) if entry["port"] == path]
        if len(entries) != 1:
            raise ValueError("原串口已消失；请刷新后重新选择设备")
        entry = entries[0]
        expected = "serial-" + digest(entry["stable_id"])[:16]
        if expected != key:
            raise ValueError("串口现在对应另一台设备；请手动选择，不能自动连接")
        if unit.backend.online:
            await unit.close()
        result = await self.connect_serial(entry["stable_id"], entry["port"])
        return dict(result, device_id=key)

    def flash_list(self, unit):
        build_id = unit.backend.build_id or (unit.index or {}).get("build_id") or ""
        boot_id = getattr(unit.backend, "boot_id", None)
        return {
            "device_id": unit.key,
            "build_id": build_id,
            "boot_id": boot_id,
            "supported": bool(getattr(unit.backend, "features", 0) & FEATURE_PARAM_FLASH),
            "records": self.flash_records.list(unit.key, build_id, boot_id=boot_id,
                                               current_values=unit.last),
        }

    @staticmethod
    def flash_ready(unit):
        backend = unit.backend
        return bool(backend.online and backend.session and backend.build_id and unit.index
                    and unit.index["build_id"] == backend.build_id
                    and getattr(backend, "features", 0) & FEATURE_PARAM_LIST)

    async def flash_view(self, unit):
        async with self.lock:
            result = self.flash_list(unit)
            if not self.flash_ready(unit):
                return result
            backend, index = unit.backend, unit.index
            session = backend.session
            try:
                raw = await backend.boot_entries()
            except (ValueError, OSError, TimeoutError):
                return result
            if (not self.flash_ready(unit) or unit.backend is not backend or unit.index is not index
                    or backend.session != session or self.devices.get(unit.key) is not unit):
                return result
            lookup = defaultdict(list)
            for var in unit.variables.values():
                if var.readable and var.writable:
                    lookup[var.address, var.size].append(var)
            entries = []
            for address, data in raw.items():
                row = dict(address=address, size=len(data), raw_hex=data.hex())
                matches = lookup[address, len(data)]
                if len(matches) == 1:
                    var = matches[0]
                    row.update(var_key=var.key, name=var.name, type_name=var.type_name,
                               value=var.decode(data, index["endian"]), current_value=unit.last.get(var.key))
                entries.append(row)
            result["boot_list"] = dict(source="mcu", complete=True, device_id=unit.key,
                                       session_id=session, build_id=backend.build_id,
                                       index_digest=index["digest"], can_remove=True, entries=entries)
            return result

    def flash_target(self, unit, command):
        if (not unit.backend.online or not unit.backend.session or not unit.backend.build_id
                or self.config["selected"] != unit.key or self.devices.get(unit.key) is not unit
                or command.get("session_id") != unit.backend.session or not unit.index
                or command.get("index") != unit.index["digest"]
                or command.get("build_id") != unit.backend.build_id
                or unit.index["build_id"] != unit.backend.build_id):
            raise Conflict("Flash 所属设备、会话、固件或索引已变化")
        variable = unit.variable(command.get("key"), write=True)
        expected = command.get("expected_hex")
        if (not isinstance(expected, str) or len(expected) != variable.size * 2
                or not re.fullmatch("[0-9a-fA-F]+", expected)):
            raise ValueError("请提供原始 Flash 保存值")
        return variable, bytes.fromhex(expected)

    async def remove_flash(self, unit, command, actor):
        variable, expected = self.flash_target(unit, command)
        if not self.flash_ready(unit):
            raise ValueError("固件不支持 Flash 启动覆盖表")
        backend = unit.backend
        before = await backend.boot_entries()
        self.flash_target(unit, command)
        if before.get(variable.address) != expected:
            raise Conflict("Flash 条目已变化，请刷新")
        if self.settings.mode == "edge":
            lease = unit.lease()
            if not lease or lease["actor"] != actor or unit.controller["id"] != command.get("control_id"):
                raise Conflict("调参权限已失效")
        result = dict(device_id=unit.key, key=variable.key, request_id=command["request_id"], state="unknown")
        try:
            await backend.remove_parameter(variable, expected, command["build_id"])
        except ValueError as exc:
            return dict(result, state="failed", detail=str(exc))
        except (OSError, TimeoutError):
            return result
        try:
            after = await backend.boot_entries()
            self.flash_target(unit, command)
        except (ValueError, OSError, TimeoutError):
            return result
        del before[variable.address]
        if after == before:
            result["state"] = "removed"
        return result

    def export_scheme(self, ref):
        name, scheme = scheme_util.find_scheme(self.config, ref)
        if scheme is None:
            raise ValueError("找不到方案")
        return scheme_util.export_scheme(scheme, name)

    async def import_scheme(self, document, name=None, target_device_id=None):
        async with self.lock:
            if not isinstance(document, dict) or document.get("format") != scheme_util.SCHEME_FORMAT:
                raise ValueError("不是 SmartCar 方案文档")
            if document.get("version") != scheme_util.SCHEME_VERSION:
                raise ValueError("方案文档版本不受支持")
            source = document.get("scheme")
            if not isinstance(source, dict):
                raise ValueError("方案文档缺少 scheme")
            title = (name or source.get("name") or "").strip()
            if not isinstance(title, str) or not 1 <= len(title) <= 64:
                raise ValueError("方案名须为 1–64 个字符")
            config = copy.deepcopy(self.config)
            if title in config["schemes"]:
                raise Conflict("方案名已存在")
            target = copy.deepcopy(source)
            target["id"] = scheme_util.new_id("sch_")
            target["name"] = title
            target["groups"] = {}
            source_groups = source.get("groups") if isinstance(source.get("groups"), dict) else {}
            if target_device_id:
                unit = self.devices.get(target_device_id)
                build = (unit.backend.build_id if unit is not None else "") or ""
                combined = []
                for groups in source_groups.values():
                    if not isinstance(groups, list):
                        continue
                    for raw in groups:
                        if not isinstance(raw, dict):
                            continue
                        group = scheme_util.validate_group(raw, len(combined))
                        group["id"] = scheme_util.new_id("grp_")
                        group["build_id"] = build
                        combined.append(group)
                target["groups"] = {target_device_id: combined}
                target["watch"] = {}
                for key in ("plots", "favorites"):
                    target[key] = {}
            else:
                target["groups"] = {}
                for device_id, groups in source_groups.items():
                    if not isinstance(groups, list):
                        continue
                    cleaned = []
                    for index, raw in enumerate(groups):
                        if not isinstance(raw, dict):
                            raise ValueError("方案包含无效订阅组")
                        group = scheme_util.validate_group(raw, index)
                        group["id"] = scheme_util.new_id("grp_")
                        cleaned.append(group)
                    target["groups"][device_id] = cleaned
            target = scheme_util.normalize_scheme(target, title)
            # The firmware can hold at most 32 subscription groups per device;
            # reject oversized imports before anything is committed or persisted.
            for device_id, groups in target["groups"].items():
                if len(groups) > MAX_SUBSCRIPTION_GROUPS:
                    raise ValueError(
                        f"设备 {device_id} 的订阅组超过 {MAX_SUBSCRIPTION_GROUPS} 组上限")
            for device_id in target["groups"]:
                scheme_util.mirror_watch(target, device_id)
            unmatched = {}
            for device_id, groups in target["groups"].items():
                unit = self.devices.get(device_id)
                if unit is None:
                    continue
                missing_vars = sorted({key for group in groups for key in group.get("variables", {})
                                       if key not in unit.variables})
                catalog = self._log_catalog_keys(unit)
                missing_sites = sorted({site for group in groups for site in group.get("log_sites", [])
                                        if catalog is not None and site not in catalog})
                unmatched[device_id] = {"variables": missing_vars, "log_sites": missing_sites}
            config["schemes"][title] = target
            config["groups_revision"] = config.get("groups_revision", 0) + 1
            snapshot = self.commit(config)
            return {"snapshot": snapshot, "import_report": {
                "scheme": title, "scheme_id": target["id"],
                "target_device_id": target_device_id or "", "unmatched": unmatched,
            }}

    async def update_watch(self, config, unit, command):
        section = {"watch": "watch", "plot": "plots", "favorite": "favorites"}.get(command.get("action"))
        if not section:
            raise ValueError("未知工作区操作")
        variable = unit.variable(command.get("key"))
        scheme_ref = command.get("scheme")
        period = command.get("period")
        if section == "favorites":
            target = config
            if scheme_ref is not None:
                name, scheme = scheme_util.find_scheme(config, scheme_ref)
                if scheme is None:
                    raise ValueError("保存持久监看前请选择已有方案")
                target = scheme
            entries = target.setdefault("favorites", {}).setdefault(unit.key, {})
            if period is None:
                entries.pop(variable.key, None)
            else:
                entries[variable.key] = True
            if target is not config and scheme_ref == config.get("active_scheme"):
                config["favorites"][unit.key] = dict(entries)
            return
        if section == "plots":
            if scheme_ref is not None:
                raise ValueError("波形采样不保存到方案")
            entries = config.setdefault("plots", {}).setdefault(unit.key, {})
            if period is None:
                entries.pop(variable.key, None)
            elif type(period) is int and unit.backend.min_period <= period <= 65535:
                entries[variable.key] = period
            else:
                raise ValueError("采样周期超出设备能力")
            if unit.backend.online:
                await unit.configure(self.desired(unit, config))
            return

        name, scheme, _ = self._active_scheme(config, scheme_ref)
        target_scheme = None
        if scheme_ref is not None:
            if scheme is None:
                raise ValueError("保存持久监看前请选择已有方案")
            target_scheme = name
        elif scheme is not None and scheme.get("groups", {}).get(unit.key):
            target_scheme = name
        if target_scheme:
            scheme = config["schemes"][target_scheme]
            build_id = unit.backend.build_id or ""
            group = self._default_group(scheme, unit.key, build_id)
            if period is None:
                group["variables"].pop(variable.key, None)
            elif type(period) is int and unit.backend.min_period <= period <= 65535:
                group["variables"][variable.key] = period
            else:
                raise ValueError("采样周期超出设备能力")
            scheme_util.mirror_watch(scheme, unit.key)
            if config.get("active_scheme") == target_scheme:
                config["watch"][unit.key] = dict(scheme.get("watch", {}).get(unit.key, {}))
            if config.get("active_scheme") == target_scheme and unit.backend.online:
                await unit.configure(self.desired(unit, config))
            return

        entries = config.setdefault("watch", {}).setdefault(unit.key, {})
        if period is None:
            entries.pop(variable.key, None)
        elif type(period) is int and unit.backend.min_period <= period <= 65535:
            entries[variable.key] = period
        else:
            raise ValueError("采样周期超出设备能力")
        if unit.backend.online:
            await unit.configure(self.desired(unit, config))

    async def change_temporary_watch(self, unit, actor, command):
        # Only interactive clients opt in. Preserve private leases for MCP and
        # old clients, which explicitly release their own keys on close.
        if command.get("shared") is True and not actor[1].startswith("mcp:"):
            actor = ("shared",)
        identity = unit.key, unit.backend.session, actor
        now = time.monotonic()
        previous = self.temporary_watch.get(identity)
        entries = dict(previous[1]) if previous else {}
        if command["action"] == "watch_temporary":
            variable = unit.variable(command.get("key"))
            period = command.get("period")
            if period is None:
                entries.pop(variable.key, None)
            elif type(period) is int and unit.backend.min_period <= period <= 65535:
                entries[variable.key] = period
            else:
                raise ValueError("采样周期超出设备能力")
            if entries and not previous and len(self.temporary_watch) >= 64:
                raise ValueError("临时监看会话已满")
            if entries:
                self.temporary_watch[identity] = now + TEMPORARY_WATCH_TTL, entries
            else:
                self.temporary_watch.pop(identity, None)
            try:
                await unit.configure(self.desired(unit, self.config))
            except Exception:
                if previous:
                    self.temporary_watch[identity] = previous
                else:
                    self.temporary_watch.pop(identity, None)
                raise
            self.publish()
        elif previous:
            self.temporary_watch[identity] = now + TEMPORARY_WATCH_TTL, entries
        return dict(type="temporary_watch", device_id=unit.key, session_id=unit.backend.session, entries=entries)

    async def expire_watches(self, now):
        async with self.lock:
            for identity, (deadline, _) in list(self.temporary_watch.items()):
                if deadline <= now:
                    del self.temporary_watch[identity]
                    self.watch_reconfigure.add(identity[0])
            for key in list(self.watch_reconfigure):
                unit = self.devices.get(key)
                if unit and unit.backend.online:
                    try:
                        await unit.configure(self.desired(unit, self.config))
                    except (ValueError, OSError, TimeoutError):
                        continue
                    self.publish()
                self.watch_reconfigure.discard(key)

    async def write(self, unit, command, writer="local"):
        if self.config["selected"] != unit.key or not unit.index or command.get("index") != unit.index["digest"]:
            raise Conflict("设备选择或活动固件已变更")
        variable = unit.variable(command.get("key"), write=True)
        if not unit.backend.online:
            raise ValueError("设备离线")
        persist = command.get("persist", False)
        if type(persist) is not bool:
            raise ValueError("Flash 保存标记无效")
        if persist and (not unit.backend.build_id or unit.index["build_id"] != unit.backend.build_id or
                        not getattr(unit.backend, "features", 0) & FEATURE_PARAM_FLASH):
            raise ValueError("请使用支持 Flash 参数保存的固件并绑定对应索引")
        if command.get("write_version", 0) != unit.writes.get(variable.key, {}).get("version", 0):
            raise Conflict("变量已有更新，请重新确认")
        try:
            data = variable.encode(command.get("value"), unit.index["endian"])
        except (TypeError, ValueError, OverflowError, struct.error) as exc:
            raise ValueError("输入值超出变量类型范围") from exc
        before = unit.last.get(variable.key)
        result = dict(state="pending", request_id=command["request_id"],
                      version=command.get("write_version", 0) + 1)
        unit.writes[variable.key] = result
        self.publish()
        try:
            result["value"] = await unit.backend.write(variable, data, unit.index["endian"])
            result["state"] = "verified"
            unit.last[variable.key] = result["value"]
        except (TimeoutError, ConnectionError, OSError):
            result["state"] = "unknown"
        except ValueError as exc:
            result.update(state="failed", detail=str(exc))
        if persist and result["state"] == "verified":
            try:
                await unit.backend.persist(variable, data)
                result["flash"] = "saved"
            except (TimeoutError, ConnectionError, OSError):
                result.update(flash="unknown", detail="RAM 写入已验证，设备未确认 Flash 保存")
            except ValueError as exc:
                result.update(flash="failed", detail=f"RAM 写入已验证，Flash 保存失败：{exc}")
            if result.get("flash") == "saved":
                try:
                    result["flash_record"] = self.flash_records.save(dict(
                        device_id=unit.key,
                        build_id=unit.backend.build_id or unit.index["build_id"],
                        var_key=variable.key, name=variable.name, type_name=variable.type_name,
                        size=variable.size, address=variable.address, raw_hex=data.hex(),
                        value=result["value"], result="saved", confirmed_at=int(time.time() * 1000),
                        boot_id=getattr(unit.backend, "boot_id", None), writer=writer,
                        request_id=command["request_id"], index_digest=unit.index["digest"],
                    ))
                except ValueError as exc:
                    result["flash_record_error"] = str(exc)
        try:
            self.recorder.record_param(
                unit, variable.key, name=variable.name, before=before,
                requested=command.get("value"), readback=result.get("value"),
                result=result["state"], request_id=command["request_id"], actor=writer,
                data={"persist": persist, "flash": result.get("flash")},
            )
        except Exception:
            pass
        self.publish()
        return dict(device_id=unit.key, key=variable.key, **result)

    async def collect(self):
        while True:
            start = time.monotonic()
            if self.vofa.device is not None:
                self.vofa.check_device(self.devices.get(self.vofa.device))
            if start >= self.watch_expiry_at and (self.temporary_watch or self.watch_reconfigure):
                self.watch_expiry_at = start + 1.0
                await self.expire_watches(start)
            recorded = self.recorder.state()
            previous_active = self.record_state[0] if self.record_state else False
            stamp = (recorded["active"], recorded["session_id"], recorded["segments"], recorded["reason"])
            if stamp != self.record_state:
                self.record_state = stamp
                if recorded["session_id"]:
                    self.store.put("recording:" + recorded["session_id"], recorded)
                if previous_active and not recorded["active"]:
                    unit = self.devices.get(recorded["device_id"])
                    if unit and unit.backend.online:
                        async with self.lock:
                            try:
                                await unit.configure(self.desired(unit, self.config))
                            except (ValueError, OSError, TimeoutError):
                                pass
                self.publish()
            for unit in list(self.devices.values()):
                if isinstance(unit.backend, RemoteTransport):
                    self.refresh_remote(unit)
                else:
                    self.desired(unit, self.config)
                if unit.online != unit.backend.online:
                    if not unit.backend.online and self.recorder.active and self.recorder.device == unit.key:
                        self.recorder.stop("设备断开")
                    unit.online = unit.backend.online
                    unit.clear_latest()
                    unit.history.clear()
                    self.publish()
                if unit.backend.online:
                    if (self.settings.mode == "edge" and self.settings.record_auto and unit.index
                            and unit.backend.session != self.record_auto_session):
                        async with self.lock:
                            self.record_auto_session = unit.backend.session
                            try:
                                await self.record(unit, "record_start", self.settings.record_auto)
                            except (ValueError, OSError, TimeoutError):
                                pass
                    self.samples(unit)
                    await self.images(unit, start)
            if not self.clients and self.vofa.device is None and not self.idled and self.settings.mode == "host" and start - self.last_client >= 30:
                async with self.lock:
                    for unit in self.devices.values():
                        if isinstance(unit.backend, SerialTransport) and unit.backend.online:
                            await unit.close()
                    self.idled = True
            await asyncio.sleep(max(0.001, 0.01 - (time.monotonic() - start)))

    def refresh_remote(self, unit):
        backend = unit.backend
        index = backend.index or {}
        stamp = (backend.session, backend.online, backend.generation, backend.snapshot.get("revision"),
                 index.get("digest"), digest(backend.remote.get("writes", {})),
                 digest(backend.snapshot.get("recording", {})),
                 digest(backend.snapshot.get("device_schemes", {}).get(backend.remote.get("device_id"), {}).get("manual_watch", {})))
        if self.remote_stamps.get(unit.key) != stamp:
            previous = self.remote_stamps.get(unit.key)
            if previous and previous[0] != stamp[0]:
                unit.clear_latest()
                unit.history.clear()
            self.remote_stamps[unit.key] = stamp
            if index and unit.index != index:
                try:
                    self.store.insert(index, "edge-cache")
                except ValueError:
                    backend.online = False
                    return
            unit.install(backend.index)
            unit.writes = backend.remote.get("writes", {})
            self.publish()

    async def images(self, unit, now):
        if not getattr(unit.backend, "image_supported", False):
            return
        viewers = [viewer for viewer in self.clients if viewer.image_device == unit.key]
        peers = self.streams.image_peers(unit.key, unit.backend.session) if self.settings.mode == "edge" else []
        enabled = bool(viewers or peers)
        if enabled != unit.image_enabled:
            try:
                await unit.backend.image_control(enabled)
            except (OSError, ValueError, TimeoutError):
                return
            unit.image_enabled = enabled
        if not enabled or now - unit.last_image < 1 / 15:
            return
        image = unit.backend.image()
        if image:
            unit.last_image = now
            data = image.wire(unit.key)
            for viewer in viewers:
                viewer.image = data
                viewer.wake.set()
            self.streams.publish_image(peers, unit.backend.generation, image)

    def samples(self, unit):
        samples = unit.backend.samples()
        if not samples:
            return
        now_mono = time.monotonic()
        now_ms = int(time.time() * 1000)
        generation = unit.backend.generation
        session_id = unit.backend.session
        unit.last_sample_at = now_mono
        self.vofa.feed(unit, samples)
        if self.settings.mode == "edge":
            self.streams.publish(unit.key, unit.backend.session, unit.backend.generation, samples)
            if self.recorder.device == unit.key:
                self.recorder.feed(samples, unit.backend.generation)
        for key, sequence, source_us, value in samples:
            unit.last[key] = value
            unit.last_seen[key] = {
                "monotonic": now_mono, "sampled_at_ms": now_ms,
                "sequence": sequence, "source_us": source_us,
                "generation": generation, "session_id": session_id,
            }
            history = unit.history[key]
            history.append((sequence, source_us, value))
            while history and history[0][1] < source_us - 30_000_000:
                history.popleft()
        prefix = unit.key.encode()
        header = struct.pack("<BBI", 1, len(prefix), unit.backend.generation) + prefix
        for start in range(0, len(samples), 512):
            batch = header + b"".join(
                struct.pack("<16sIQd", bytes.fromhex(key), sequence & 0xFFFFFFFF, source_us,
                            value if value is not None else math.nan)
                for key, sequence, source_us, value in samples[start:start + 512])
            for client in self.clients:
                client.samples(batch)
