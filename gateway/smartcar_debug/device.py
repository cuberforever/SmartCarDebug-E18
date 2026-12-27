"""The live state of one device and its active index."""

from __future__ import annotations

from collections import defaultdict, deque
import inspect
import time

from .agent_protocol import FEATURE_PARAM_FLASH
from .agent_transport import AgentTransport
from .index import Variable
from .mock import MockTransport
from .remote import RemoteTransport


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

    @property
    def transport(self):
        if isinstance(self.backend, RemoteTransport):
            return "remote"
        return getattr(self.backend, "transport", "usb_cdc")

    @property
    def source_transport(self):
        if isinstance(self.backend, RemoteTransport):
            return self.backend.remote.get("transport", getattr(self.backend, "source_transport", "usb_cdc"))
        return self.transport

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
        last_error = self.last_error or getattr(unit, "last_error", "")
        budget = (unit.remote.get("link_budget") if isinstance(unit, RemoteTransport)
                  else getattr(unit, "link_budget", None))
        stats = (unit.remote.get("link_stats") if isinstance(unit, RemoteTransport)
                 else getattr(unit, "link_stats", None))
        return dict(device_id=self.key, name=self.name, session_id=unit.session, build_id=unit.build_id,
                    online=unit.online, simulated=isinstance(unit, MockTransport),
                    active_index=self.index["digest"] if self.index else None, protocol=unit.protocol,
                    min_period=unit.min_period, slots=unit.slots, generation=unit.generation,
                    counters=dict(unit.counters), writes=self.writes, image=getattr(unit, "image_supported", False),
                    firmware_stats=getattr(unit, "firmware_stats", {}), param_flash=param_flash,
                    transport=self.transport, source_transport=self.source_transport,
                    link_budget=budget if isinstance(budget, dict) else None,
                    link_stats=stats if isinstance(stats, dict) else None,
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
        if isinstance(self.backend, AgentTransport):
            self.backend.validate_variable(variable, write=write)
        return variable

    async def configure(self, desired):
        result = self.backend.configure(desired)
        if inspect.isawaitable(result):
            await result
        self.has_demand = bool(desired)

    async def close(self):
        result = self.backend.close()
        if inspect.isawaitable(result):
            await result
