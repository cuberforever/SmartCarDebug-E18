"""Advisory transport capability, demand-budget and degradation model.

This is a pure data model for the USB CDC / UART / SPI fallback discussion:
no I/O, no Workbench or protocol imports, and no plan is ever applied here.
Presets are *suggested* policy budgets to be replaced by measurements; they
are not claims about real bus limits.  See ``docs/传输能力模型.md``.

The key invariant is that nothing is dropped silently.  ``evaluate_demand``
never removes a requested channel.  Every period change, feature drop,
throttle or shortened recording is listed in ``Evaluation.degradations``; a
``degraded`` plan needs explicit confirmation before a caller applies it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
import math
from types import MappingProxyType
from typing import Any, Iterable, Mapping


__all__ = [
    "ADVISORY_NOTE",
    "MAX_PERIOD_MS",
    "SHORT_RECORDING_SECONDS",
    "Feature",
    "Transport",
    "Status",
    "ChangeDirection",
    "FEATURE_PRIORITY",
    "DEFAULT_FEATURE_PRIORITY",
    "DEGRADATION_ORDER",
    "CRITICAL_FEATURES",
    "OPTIONAL_FEATURES",
    "IMPLIED_FEATURES",
    "Capabilities",
    "PRESETS",
    "PRESET_ALIASES",
    "get_capabilities",
    "Demand",
    "ConsumerDemand",
    "merge_demands",
    "Reason",
    "Degradation",
    "Metrics",
    "Evaluation",
    "evaluate_demand",
    "Negotiation",
    "negotiate",
    "intersect_capabilities",
    "ordered_features",
]


MIN_PERIOD_MS = 1
MAX_PERIOD_MS = 65535
#: Recordings at or below this length are the baseline "short recording" and
#: do not need the ``continuous_recording`` feature.  Policy threshold, not a
#: hardware limit.
SHORT_RECORDING_SECONDS = 30.0
ADVISORY_NOTE = (
    "PRESETS 的数值均为建议预算/待实测，不是 USB/UART/SPI 总线的真实上限；"
    "须用实物、驱动和协议协商结果校准后才可作为验收依据。"
)


class Transport(str, Enum):
    USB_CDC = "usb_cdc"
    UART = "uart"
    SPI = "spi"


class Feature(str, Enum):
    LOG = "log"
    PARAM_FLASH = "param_flash"
    IMAGE = "image"
    BUSINESS_COMMANDS = "business_commands"
    CONTINUOUS_RECORDING = "continuous_recording"
    VOFA_WAVE = "vofa_wave"
    MCP_WRITE = "mcp_write"


#: Keep priority: higher is preserved first.  Only optional features can be
#: removed automatically, and only as an explicit degradation entry.
FEATURE_PRIORITY: tuple[Feature, ...] = (
    Feature.BUSINESS_COMMANDS,
    Feature.MCP_WRITE,
    Feature.PARAM_FLASH,
    Feature.LOG,
    Feature.CONTINUOUS_RECORDING,
    Feature.VOFA_WAVE,
    Feature.IMAGE,
)
DEFAULT_FEATURE_PRIORITY = FEATURE_PRIORITY

#: Hard requirements.  A request that needs one of these cannot be "degraded"
#: by silently ignoring it: it is rejected if the transport lacks it.
CRITICAL_FEATURES = frozenset({
    Feature.BUSINESS_COMMANDS,
    Feature.MCP_WRITE,
    Feature.PARAM_FLASH,
})
OPTIONAL_FEATURES = frozenset({
    Feature.LOG,
    Feature.CONTINUOUS_RECORDING,
    Feature.VOFA_WAVE,
    Feature.IMAGE,
})
#: Order in which optional features are shed/throttled first (lowest priority
#: first): image -> high-rate VOFA -> long recording -> LOG flood.
DEGRADATION_ORDER: tuple[Feature, ...] = tuple(
    feature for feature in reversed(FEATURE_PRIORITY) if feature in OPTIONAL_FEATURES
)
#: Write-like features need the acknowledged business-command path.
IMPLIED_FEATURES: Mapping[Feature, frozenset[Feature]] = MappingProxyType({
    Feature.MCP_WRITE: frozenset({Feature.BUSINESS_COMMANDS}),
    Feature.PARAM_FLASH: frozenset({Feature.BUSINESS_COMMANDS}),
})


def _as_transport(value: Any) -> Transport:
    if isinstance(value, Transport):
        return value
    if isinstance(value, str):
        try:
            return Transport(value)
        except ValueError:
            raise ValueError(f"unknown transport: {value!r}") from None
    raise TypeError(f"transport must be Transport or str, got {type(value).__name__}")


def _as_feature(value: Any) -> Feature:
    if isinstance(value, Feature):
        return value
    if isinstance(value, str):
        try:
            return Feature(value)
        except ValueError:
            raise ValueError(f"unknown feature: {value!r}") from None
    raise TypeError(f"feature must be Feature or str, got {type(value).__name__}")


def _as_feature_set(values: Any) -> frozenset[Feature]:
    if values is None:
        return frozenset()
    if isinstance(values, str):
        values = (values,)
    return frozenset(_as_feature(value) for value in values)


def ordered_features(features: Iterable[Feature]) -> tuple[Feature, ...]:
    """Return features in the default preserve-priority order."""
    selected = frozenset(features)
    return tuple(feature for feature in FEATURE_PRIORITY if feature in selected)


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _ceil_div(numerator: int, denominator: int) -> int:
    return -(-numerator // denominator)


def _num(value: Fraction) -> int | float:
    """Exact-integer or 3-decimal JSON-friendly rendering of a rate."""
    if value.denominator == 1:
        return int(value)
    return round(float(value), 3)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


@dataclass(frozen=True)
class Capabilities:
    """Suggested transport budget and feature gates.

    ``max_samples_per_sec`` bounds the summed per-channel sample rate
    (samples/s, not bytes/s).  ``max_rate_hz`` bounds a single channel and
    therefore implies ``min_period_ms = ceil(1000 / max_rate_hz)`` with
    integer-millisecond periods.  ``max_log_rate_hz`` and
    ``max_vofa_rate_hz`` are optional per-feature policy caps; ``None`` means
    "no additional cap beyond the feature gate and sample budget".
    """

    transport: Transport
    max_samples_per_sec: int
    max_channels: int
    max_rate_hz: int
    features: frozenset[Feature] = field(default_factory=frozenset)
    degraded_reasons: tuple[str, ...] = ()
    max_log_rate_hz: int | None = None
    max_vofa_rate_hz: int | None = None
    advisory: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "transport", _as_transport(self.transport))
        object.__setattr__(self, "features", _as_feature_set(self.features))
        reasons = self.degraded_reasons or ()
        object.__setattr__(self, "degraded_reasons", tuple(str(reason) for reason in reasons))
        object.__setattr__(self, "advisory", bool(self.advisory))

    def to_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport.value,
            "max_samples_per_sec": self.max_samples_per_sec,
            "max_channels": self.max_channels,
            "max_rate_hz": self.max_rate_hz,
            "features": [feature.value for feature in ordered_features(self.features)],
            "degraded_reasons": list(self.degraded_reasons),
            "max_log_rate_hz": self.max_log_rate_hz,
            "max_vofa_rate_hz": self.max_vofa_rate_hz,
            "advisory": self.advisory,
        }


_USB_FEATURES = frozenset(Feature)
_UART_FEATURES = frozenset({
    Feature.LOG,
    Feature.PARAM_FLASH,
    Feature.BUSINESS_COMMANDS,
    Feature.VOFA_WAVE,
    Feature.MCP_WRITE,
})
_SPI_FEATURES = frozenset({
    Feature.LOG,
    Feature.PARAM_FLASH,
    Feature.BUSINESS_COMMANDS,
    Feature.CONTINUOUS_RECORDING,
    Feature.VOFA_WAVE,
    Feature.MCP_WRITE,
})


#: All presets are advisory suggestions.  In particular the UART numbers are
#: rounded-down policy values derived from the T1 theoretical table in
#: ``docs/下一阶段实施计划与香橙派部署审计.md`` (32 channels x 4-byte group,
#: 8N1, 70% occupancy); they are not measured throughput.  SPI's 64 channels
#: are advisory headroom: the current firmware CAPS still exposes 32 slots and
#: callers must take ``min(preset.max_channels, device slots)``.
PRESETS: Mapping[str, Capabilities] = MappingProxyType({
    "usb_full": Capabilities(
        transport=Transport.USB_CDC,
        max_samples_per_sec=32_000,
        max_channels=32,
        max_rate_hz=1_000,
        features=_USB_FEATURES,
        degraded_reasons=(),
        max_log_rate_hz=None,
        max_vofa_rate_hz=None,
        advisory=True,
    ),
    "uart_low": Capabilities(
        transport=Transport.UART,
        max_samples_per_sec=1_600,
        max_channels=32,
        max_rate_hz=50,
        features=_UART_FEATURES,
        degraded_reasons=(
            "image_disabled",
            "continuous_recording_disabled",
            "vofa_high_rate_limited",
            "log_flood_limited",
        ),
        max_log_rate_hz=20,
        max_vofa_rate_hz=50,
        advisory=True,
    ),
    "uart_mid": Capabilities(
        transport=Transport.UART,
        max_samples_per_sec=6_400,
        max_channels=32,
        max_rate_hz=200,
        features=_UART_FEATURES,
        degraded_reasons=(
            "image_disabled",
            "continuous_recording_disabled",
            "vofa_high_rate_limited",
            "log_flood_limited",
        ),
        max_log_rate_hz=20,
        max_vofa_rate_hz=50,
        advisory=True,
    ),
    "spi_high": Capabilities(
        transport=Transport.SPI,
        max_samples_per_sec=64_000,
        max_channels=64,
        max_rate_hz=1_000,
        features=_SPI_FEATURES,
        degraded_reasons=("image_disabled",),
        max_log_rate_hz=None,
        max_vofa_rate_hz=None,
        advisory=True,
    ),
})
PRESET_ALIASES: Mapping[str, str] = MappingProxyType({
    "usb_cdc": "usb_full",
    "usb": "usb_full",
    "spi": "spi_high",
    "uart_115200": "uart_low",
    "uart_460800": "uart_mid",
})


def get_capabilities(preset: "Capabilities | str") -> Capabilities:
    """Resolve a preset name (or return an existing Capabilities unchanged)."""
    if isinstance(preset, Capabilities):
        return preset
    if not isinstance(preset, str):
        raise TypeError(f"capabilities must be Capabilities or preset name, got {type(preset).__name__}")
    key = preset.strip().lower()
    key = PRESET_ALIASES.get(key, key)
    try:
        return PRESETS[key]
    except KeyError:
        raise KeyError(
            f"unknown transport preset: {preset!r}; available: {', '.join(sorted(PRESETS))}"
        ) from None


@dataclass(frozen=True)
class Demand:
    """A merged demand for one physical device.

    ``channels`` maps a channel key to its effective integer period in ms
    (already the fastest request after merging).  Feature metadata is only
    meaningful when the matching feature is requested:

    * ``continuous_recording`` marks long/unbounded recording; a recording
      with a duration at or below ``SHORT_RECORDING_SECONDS`` is baseline
      short recording and needs no feature.
    * ``vofa_wave`` + ``vofa_period_ms`` describe the waveform output rate;
      ``log`` + ``log_rate_hz`` describe the LOG stream rate.
    """

    channels: Mapping[str, int] = field(default_factory=dict)
    features: frozenset[Feature] = field(default_factory=frozenset)
    image_fps: float | None = None
    vofa_period_ms: int | None = None
    recording_duration_s: float | None = None
    log_rate_hz: float | None = None
    provenance: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.channels, Mapping):
            raise TypeError("channels must be a mapping of channel key to period_ms")
        object.__setattr__(self, "channels", dict(self.channels))
        object.__setattr__(self, "features", _as_feature_set(self.features))
        provenance = self.provenance or {}
        if not isinstance(provenance, Mapping):
            raise TypeError("provenance must be a mapping of channel key to consumer names")
        normalized: dict[str, tuple[str, ...]] = {}
        for key, consumers in provenance.items():
            if isinstance(consumers, str):
                consumers = (consumers,)
            normalized[str(key)] = tuple(str(consumer) for consumer in consumers)
        object.__setattr__(self, "provenance", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channels": {
                key: _json_safe(self.channels[key]) for key in sorted(self.channels, key=str)
            },
            "features": [feature.value for feature in ordered_features(self.features)],
            "image_fps": _json_safe(self.image_fps),
            "vofa_period_ms": _json_safe(self.vofa_period_ms),
            "recording_duration_s": _json_safe(self.recording_duration_s),
            "log_rate_hz": _json_safe(self.log_rate_hz),
            "provenance": {key: list(self.provenance[key]) for key in sorted(self.provenance)},
        }


@dataclass(frozen=True)
class ConsumerDemand:
    """One consumer's request, before duplicate channels are merged."""

    consumer: str
    channels: Mapping[str, int] = field(default_factory=dict)
    features: frozenset[Feature] = field(default_factory=frozenset)
    image_fps: float | None = None
    vofa_period_ms: int | None = None
    recording_duration_s: float | None = None
    log_rate_hz: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.consumer, str) or not self.consumer:
            raise ValueError("consumer must be a non-empty string")
        if not isinstance(self.channels, Mapping):
            raise TypeError("channels must be a mapping of channel key to period_ms")
        object.__setattr__(self, "channels", dict(self.channels))
        object.__setattr__(self, "features", _as_feature_set(self.features))

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "channels": dict(self.channels),
            "features": [feature.value for feature in ordered_features(self.features)],
            "image_fps": self.image_fps,
            "vofa_period_ms": self.vofa_period_ms,
            "recording_duration_s": self.recording_duration_s,
            "log_rate_hz": self.log_rate_hz,
        }


def _fastest(current: Any, candidate: Any) -> Any:
    """Pick the shorter valid integer period; keep an invalid value visible."""
    if _is_int(candidate) and _is_int(current):
        return min(current, candidate)
    if _is_int(candidate):
        return candidate
    return current


def merge_demands(
    requests: Iterable[ConsumerDemand | Demand] | Mapping[str, Mapping[str, int]] = (),
) -> Demand:
    """Merge consumer requests into one transport-independent device demand.

    * same channel from several consumers -> shortest valid period once;
      every consumer stays recorded in ``provenance`` (no duplicate slot/rate);
    * features -> union;
    * ``image_fps`` / ``log_rate_hz`` -> largest, ``vofa_period_ms`` -> smallest,
      ``recording_duration_s`` -> longest (unbounded if a continuous consumer
      has no numeric duration).

    Merging depends only on consumers, never on ``Capabilities``.  A capability
    change therefore needs re-evaluation, not re-merging.
    """
    consumers: list[ConsumerDemand] = []
    if isinstance(requests, Mapping):
        for name, value in requests.items():
            if isinstance(value, ConsumerDemand):
                consumers.append(ConsumerDemand(
                    consumer=str(name),
                    channels=value.channels,
                    features=value.features,
                    image_fps=value.image_fps,
                    vofa_period_ms=value.vofa_period_ms,
                    recording_duration_s=value.recording_duration_s,
                    log_rate_hz=value.log_rate_hz,
                ))
            elif isinstance(value, Mapping):
                consumers.append(ConsumerDemand(consumer=str(name), channels=value))
            else:
                raise TypeError(
                    f"consumer request {name!r} must be a channel mapping or ConsumerDemand"
                )
    else:
        for item in requests:
            if isinstance(item, ConsumerDemand):
                consumers.append(item)
            elif isinstance(item, Demand):
                consumers.append(ConsumerDemand(
                    consumer="demand",
                    channels=item.channels,
                    features=item.features,
                    image_fps=item.image_fps,
                    vofa_period_ms=item.vofa_period_ms,
                    recording_duration_s=item.recording_duration_s,
                    log_rate_hz=item.log_rate_hz,
                ))
            else:
                raise TypeError(
                    "merge_demands accepts ConsumerDemand/Demand iterables or "
                    "a {consumer: {channel: period_ms}} mapping"
                )

    channels: dict[str, Any] = {}
    provenance: dict[str, list[str]] = {}
    for item in consumers:
        for key, period in item.channels.items():
            if key in channels:
                channels[key] = _fastest(channels[key], period)
            else:
                channels[key] = period
            names = provenance.setdefault(str(key), [])
            if item.consumer not in names:
                names.append(item.consumer)

    features: set[Feature] = set()
    for item in consumers:
        features.update(item.features)

    def maximum(attribute: str) -> Any:
        values = [getattr(item, attribute) for item in consumers if getattr(item, attribute) is not None]
        return max(values) if values else None

    def minimum(attribute: str) -> Any:
        values = [getattr(item, attribute) for item in consumers if getattr(item, attribute) is not None]
        return min(values) if values else None

    numeric_durations = [
        item.recording_duration_s for item in consumers if item.recording_duration_s is not None
    ]
    unbounded = any(
        item.recording_duration_s is None and Feature.CONTINUOUS_RECORDING in item.features
        for item in consumers
    )
    if unbounded:
        recording_duration = None
    elif numeric_durations:
        recording_duration = max(numeric_durations)
    else:
        recording_duration = None

    return Demand(
        channels=channels,
        features=frozenset(features),
        image_fps=maximum("image_fps"),
        vofa_period_ms=minimum("vofa_period_ms"),
        recording_duration_s=recording_duration,
        log_rate_hz=maximum("log_rate_hz"),
        provenance={key: tuple(sorted(provenance[key])) for key in provenance},
    )


class Status(str, Enum):
    ACCEPTED = "accepted"
    DEGRADED = "degraded"
    REJECTED = "rejected"


class ChangeDirection(str, Enum):
    UNCHANGED = "unchanged"
    UPGRADE = "upgrade"
    DOWNGRADE = "downgrade"
    MIXED = "mixed"


@dataclass(frozen=True)
class Reason:
    code: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


@dataclass(frozen=True)
class Degradation:
    """One explicit change between requested and effective demand."""

    kind: str
    target: str
    before: Any
    after: Any
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "before": self.before,
            "after": self.after,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Metrics:
    channels: int
    samples_per_sec: int | float
    peak_rate_hz: int | float
    max_channels: int
    max_samples_per_sec: int
    max_rate_hz: int
    min_period_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "channels": self.channels,
            "samples_per_sec": self.samples_per_sec,
            "peak_rate_hz": self.peak_rate_hz,
            "max_channels": self.max_channels,
            "max_samples_per_sec": self.max_samples_per_sec,
            "max_rate_hz": self.max_rate_hz,
            "min_period_ms": self.min_period_ms,
        }


@dataclass(frozen=True)
class Evaluation:
    status: Status
    transport: Transport | None
    requested: Demand | None
    effective: Demand | None
    reasons: tuple[Reason, ...] = ()
    degradations: tuple[Degradation, ...] = ()
    dropped_features: tuple[Feature, ...] = ()
    suggestions: tuple[str, ...] = ()
    requested_metrics: Metrics | None = None
    effective_metrics: Metrics | None = None
    capability_degraded_reasons: tuple[str, ...] = ()
    advisory: bool = True

    @property
    def accepted(self) -> bool:
        return self.status is Status.ACCEPTED

    @property
    def degraded(self) -> bool:
        return self.status is Status.DEGRADED

    @property
    def rejected(self) -> bool:
        return self.status is Status.REJECTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "transport": self.transport.value if self.transport is not None else None,
            "requested": self.requested.to_dict() if self.requested is not None else None,
            "effective": self.effective.to_dict() if self.effective is not None else None,
            "reasons": [reason.to_dict() for reason in self.reasons],
            "degradations": [change.to_dict() for change in self.degradations],
            "dropped_features": [feature.value for feature in self.dropped_features],
            "suggestions": list(self.suggestions),
            "requested_metrics": (
                self.requested_metrics.to_dict() if self.requested_metrics is not None else None
            ),
            "effective_metrics": (
                self.effective_metrics.to_dict() if self.effective_metrics is not None else None
            ),
            "capability_degraded_reasons": list(self.capability_degraded_reasons),
            "advisory": self.advisory,
        }


@dataclass(frozen=True)
class _Issue:
    """Internal validation error before constructing the public result."""

    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    field: str | None = None

    def as_reason(self) -> Reason:
        return Reason(self.code, self.message, self.details)


def _validate_capabilities(caps: Capabilities) -> list[_Issue]:
    issues: list[_Issue] = []

    def invalid(field_name: str, message: str, value: Any) -> None:
        issues.append(_Issue(
            "invalid_capabilities",
            f"能力字段 {field_name} 非法：{message}",
            {"field": field_name, "value": _json_safe(value)},
            field_name,
        ))

    if not isinstance(caps.transport, Transport):
        invalid("transport", "必须是 usb_cdc/uart/spi 之一", caps.transport)
    if not _is_int(caps.max_samples_per_sec) or caps.max_samples_per_sec < 0:
        invalid("max_samples_per_sec", "必须是非负整数（samples/s）", caps.max_samples_per_sec)
    if not _is_int(caps.max_channels) or caps.max_channels < 0:
        invalid("max_channels", "必须是非负整数", caps.max_channels)
    if not _is_int(caps.max_rate_hz) or caps.max_rate_hz <= 0:
        invalid("max_rate_hz", "必须是正整数", caps.max_rate_hz)
    if caps.max_log_rate_hz is not None and (
            not _is_int(caps.max_log_rate_hz) or caps.max_log_rate_hz <= 0):
        invalid("max_log_rate_hz", "必须为 None 或正整数", caps.max_log_rate_hz)
    if caps.max_vofa_rate_hz is not None and (
            not _is_int(caps.max_vofa_rate_hz) or caps.max_vofa_rate_hz <= 0):
        invalid("max_vofa_rate_hz", "必须为 None 或正整数", caps.max_vofa_rate_hz)
    return issues


def _validate_demand(demand: Demand) -> list[_Issue]:
    issues: list[_Issue] = []

    for key, period in demand.channels.items():
        if not isinstance(key, str) or not key:
            issues.append(_Issue(
                "invalid_channel", "通道名必须是非空字符串。",
                {"channel": _json_safe(key)},
            ))
        if not _is_int(period) or not MIN_PERIOD_MS <= period <= MAX_PERIOD_MS:
            issues.append(_Issue(
                "invalid_period",
                f"通道 {key!r} 的周期 {period!r} 非法；必须为 "
                f"{MIN_PERIOD_MS}–{MAX_PERIOD_MS} 的整数毫秒。",
                {"channel": _json_safe(key), "period_ms": _json_safe(period),
                 "min_period_ms": MIN_PERIOD_MS, "max_period_ms": MAX_PERIOD_MS},
            ))

    def metadata(field_name: str, value: Any, *, integer: bool = False,
                 maximum: int | None = None) -> None:
        valid = _is_int(value) if integer else _is_number(value)
        if valid and not integer:
            valid = math.isfinite(float(value)) and float(value) > 0
        if valid and integer:
            valid = value > 0 and (maximum is None or value <= maximum)
        if valid:
            return
        if integer:
            expected = f"1–{maximum} 的整数" if maximum is not None else "正整数"
        else:
            expected = "有限正数"
        issues.append(_Issue(
            "invalid_metadata", f"{field_name} 非法；必须为 None 或 {expected}。",
            {"field": field_name, "value": _json_safe(value)},
            field_name,
        ))

    if demand.vofa_period_ms is not None:
        metadata("vofa_period_ms", demand.vofa_period_ms, integer=True, maximum=MAX_PERIOD_MS)
    if demand.log_rate_hz is not None:
        metadata("log_rate_hz", demand.log_rate_hz)
    if demand.recording_duration_s is not None:
        metadata("recording_duration_s", demand.recording_duration_s)
    if demand.image_fps is not None:
        metadata("image_fps", demand.image_fps)
    return issues


def _min_period_ms(caps: Capabilities) -> int:
    return max(MIN_PERIOD_MS, _ceil_div(1000, caps.max_rate_hz))


def _rate(channels: Mapping[str, int], floor_ms: int | None = None) -> Fraction:
    total = Fraction(0, 1)
    for period in channels.values():
        if floor_ms is not None and period < floor_ms:
            period = floor_ms
        total += Fraction(1000, period)
    return total


def _metrics(channels: Mapping[str, int], caps: Capabilities, min_period: int) -> Metrics:
    rates = [Fraction(1000, period) for period in channels.values()]
    return Metrics(
        channels=len(channels),
        samples_per_sec=_num(sum(rates, Fraction(0, 1))),
        peak_rate_hz=_num(max(rates, default=Fraction(0, 1))),
        max_channels=caps.max_channels,
        max_samples_per_sec=caps.max_samples_per_sec,
        max_rate_hz=caps.max_rate_hz,
        min_period_ms=min_period,
    )


def _dedupe(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def _rejected(
    *,
    transport: Transport | None,
    requested: Demand | None,
    reasons: Iterable[Reason],
    suggestions: Iterable[str],
    caps: Capabilities | None = None,
    requested_metrics: Metrics | None = None,
) -> Evaluation:
    return Evaluation(
        status=Status.REJECTED,
        transport=transport,
        requested=requested,
        effective=None,
        reasons=tuple(reasons),
        degradations=(),
        dropped_features=(),
        suggestions=_dedupe(suggestions),
        requested_metrics=requested_metrics,
        effective_metrics=None,
        capability_degraded_reasons=tuple(caps.degraded_reasons) if caps is not None else (),
        advisory=caps.advisory if caps is not None else True,
    )


_DEMAND_FIELDS = frozenset({
    "channels", "features", "image_fps", "vofa_period_ms",
    "recording_duration_s", "log_rate_hz", "provenance",
})


def _as_demand(value: Any) -> Demand:
    if isinstance(value, Demand):
        return value
    if isinstance(value, ConsumerDemand):
        return merge_demands([value])
    if isinstance(value, Mapping):
        unknown = [str(key) for key in value if key not in _DEMAND_FIELDS]
        if unknown:
            raise ValueError(f"未知需求字段：{', '.join(sorted(unknown))}")
        try:
            return Demand(**dict(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(str(exc)) from exc
    raise TypeError(f"demand must be Demand, ConsumerDemand or mapping, got {type(value).__name__}")


_FEATURE_OFF_CODES: Mapping[Feature, str] = MappingProxyType({
    Feature.IMAGE: "image_disabled",
    Feature.VOFA_WAVE: "vofa_wave_disabled",
    Feature.CONTINUOUS_RECORDING: "continuous_recording_disabled",
    Feature.LOG: "log_disabled",
})
_FEATURE_OFF_MESSAGES: Mapping[Feature, str] = MappingProxyType({
    Feature.IMAGE: "当前传输未启用图像能力，建议关闭图像（基础采样保留）。",
    Feature.VOFA_WAVE: "当前传输未启用 VOFA 波形能力，建议关闭 VOFA 输出。",
    Feature.CONTINUOUS_RECORDING: "当前传输未启用长录/连续录制能力，建议仅保留短录。",
    Feature.LOG: "当前传输未启用 LOG 流能力，建议关闭 LOG。",
})
_FEATURE_OFF_SUGGESTIONS: Mapping[Feature, str] = MappingProxyType({
    Feature.IMAGE: "图像已显式关闭；如需图像请改用支持 image 的传输（如 USB CDC）或确认降级。",
    Feature.VOFA_WAVE: "VOFA 波形已显式关闭；如需 VOFA 请改用支持 vofa_wave 的传输或确认降级。",
    Feature.CONTINUOUS_RECORDING: "长录已显式关闭，短录保留；如需持续录制请改用支持 continuous_recording 的传输。",
    Feature.LOG: "LOG 已显式关闭；如需 LOG 请改用支持 log 的传输或确认降级。",
})


def evaluate_demand(
    demand: Demand | ConsumerDemand | Mapping[str, Any],
    capabilities: Capabilities | str,
) -> Evaluation:
    """Evaluate demand against advisory transport capabilities.

    Returns one of:

    * ``accepted``  -- runs as requested; ``effective`` is a copy of the request.
    * ``degraded``  -- a complete, explicit reduced plan exists in ``effective``;
      every change is in ``degradations``; the caller must confirm/apply it.
    * ``rejected``  -- no plan that preserves all channels and required features;
      ``effective`` is ``None`` and ``suggestions`` lists alternatives.

    Channel count is never reduced automatically and no channel is silently
    removed or sampled slower: all requested channels stay in ``effective`` for
    accepted/degraded results, and each period change is one ``slow_channel``
    degradation.  ``business_commands``, ``mcp_write`` and ``param_flash`` are
    never auto-dropped; ``mcp_write`` and ``param_flash`` also require the
    ``business_commands`` ACK path.
    """
    try:
        caps = get_capabilities(capabilities)
    except (KeyError, TypeError, ValueError) as exc:
        return _rejected(
            transport=None,
            requested=None,
            reasons=(Reason("invalid_capabilities", f"能力或预设无法解析：{exc}", {}),),
            suggestions=(
                "请传入 Capabilities 或已知预设名："
                + "、".join(sorted(PRESETS)) + "。",
            ),
        )

    cap_issues = _validate_capabilities(caps)
    if cap_issues:
        return _rejected(
            transport=None,
            requested=None,
            reasons=(issue.as_reason() for issue in cap_issues),
            suggestions=(
                "修正能力字段后重试：max_samples_per_sec/max_channels 须为非负整数，"
                "max_rate_hz 须为正整数，max_log_rate_hz/max_vofa_rate_hz 为 None 或正整数。",
            ),
        )

    try:
        requested = _as_demand(demand)
    except (TypeError, ValueError) as exc:
        return _rejected(
            transport=caps.transport,
            requested=None,
            reasons=(Reason("invalid_demand", f"需求无法解析：{exc}", {}),),
            suggestions=(
                "请使用 Demand、ConsumerDemand 或同名字段的 mapping，"
                "features 只能取 Feature 中的值。",
            ),
            caps=caps,
        )

    demand_issues = _validate_demand(requested)
    min_period = _min_period_ms(caps)
    if demand_issues:
        return _rejected(
            transport=caps.transport,
            requested=requested,
            reasons=(issue.as_reason() for issue in demand_issues),
            suggestions=(
                "修正非法的通道/周期/元数据后重试；模型不会猜测、截断或静默丢弃非法输入。",
            ),
            caps=caps,
        )

    requested_metrics = _metrics(requested.channels, caps, min_period)
    reasons: list[Reason] = []
    suggestions: list[str] = []

    # 1. Required/implied features are hard failures, never silent drops.
    missing_required: set[Feature] = set()
    for feature in FEATURE_PRIORITY:
        if feature in requested.features and feature in CRITICAL_FEATURES and feature not in caps.features:
            missing_required.add(feature)
            reasons.append(Reason(
                "required_feature_unavailable",
                f"请求的必需能力 {feature.value} 当前传输未提供；不会静默忽略。",
                {"feature": feature.value, "required_by": feature.value},
            ))
            suggestions.append(
                f"必需能力 {feature.value} 不可用：请改用支持它的传输或取消该请求；"
                "模型不会静默关闭写入/ACK/Flash 路径。"
            )
    for feature in FEATURE_PRIORITY:
        if feature not in requested.features or feature not in IMPLIED_FEATURES:
            continue
        for required in sorted(IMPLIED_FEATURES[feature], key=FEATURE_PRIORITY.index):
            if required in caps.features or required in missing_required:
                continue
            missing_required.add(required)
            reasons.append(Reason(
                "required_feature_unavailable",
                f"请求 {feature.value} 需要 {required.value}（带 ACK 的业务命令路径），"
                "当前传输未提供。",
                {"feature": required.value, "required_by": feature.value},
            ))
            suggestions.append(
                f"{feature.value} 需要 {required.value} 的 ACK 命令路径；请改用支持的传输"
                "或取消该请求，模型不会伪造成功或 ACK。"
            )
    if reasons:
        return _rejected(
            transport=caps.transport,
            requested=requested,
            reasons=reasons,
            suggestions=suggestions,
            caps=caps,
            requested_metrics=requested_metrics,
        )

    # 2. Slots: never drop channels automatically; reject and ask the caller.
    if len(requested.channels) > caps.max_channels:
        return _rejected(
            transport=caps.transport,
            requested=requested,
            reasons=(Reason(
                "channels_over_capacity",
                f"请求 {len(requested.channels)} 路，超过传输槽位上限 {caps.max_channels} 路；"
                "模型不会自动丢通道。",
                {"requested_channels": len(requested.channels), "max_channels": caps.max_channels},
            ),),
            suggestions=(
                "请减少通道、拆分为多次采样或改用槽位上限更高的传输；"
                "降级计划不会静默丢弃通道或样本。",
            ),
            caps=caps,
            requested_metrics=requested_metrics,
        )

    # 3. Build an explicit degraded plan where possible.
    plan_features = set(requested.features)
    image_fps = requested.image_fps
    vofa_period = requested.vofa_period_ms
    duration = requested.recording_duration_s
    log_rate = requested.log_rate_hz
    degradations: list[Degradation] = []
    dropped_features: list[Feature] = []

    for feature in DEGRADATION_ORDER:
        if feature not in requested.features or feature in caps.features:
            continue
        plan_features.discard(feature)
        dropped_features.append(feature)
        code = _FEATURE_OFF_CODES[feature]
        degradations.append(Degradation("drop_feature", feature.value, True, False, code))
        reasons.append(Reason(code, _FEATURE_OFF_MESSAGES[feature], {
            "feature": feature.value, "supported": False,
        }))
        suggestions.append(_FEATURE_OFF_SUGGESTIONS[feature])
        if feature is Feature.IMAGE:
            image_fps = None
        elif feature is Feature.VOFA_WAVE:
            vofa_period = None
        elif feature is Feature.LOG:
            log_rate = None

    # 4. Long/unbounded recording needs continuous_recording; otherwise keep a
    #    bounded short recording and say exactly what was shortened.
    continuous_supported = Feature.CONTINUOUS_RECORDING in caps.features
    long_recording = (
        Feature.CONTINUOUS_RECORDING in requested.features
        or (requested.recording_duration_s is not None
            and requested.recording_duration_s > SHORT_RECORDING_SECONDS)
    )
    if long_recording and not continuous_supported:
        if requested.recording_duration_s is None or requested.recording_duration_s > SHORT_RECORDING_SECONDS:
            new_duration = SHORT_RECORDING_SECONDS
            if requested.recording_duration_s != new_duration:
                degradations.append(Degradation(
                    "shorten_recording", "recording_duration_s",
                    requested.recording_duration_s, new_duration, "long_recording_limited",
                ))
            reasons.append(Reason(
                "long_recording_limited",
                f"当前传输未启用长录；建议缩短为 ≤{SHORT_RECORDING_SECONDS:g}s 短录（保留短录能力）。",
                {"requested_duration_s": requested.recording_duration_s,
                 "max_short_recording_s": SHORT_RECORDING_SECONDS},
            ))
            suggestions.append(
                f"长录不可用：保留 ≤{SHORT_RECORDING_SECONDS:g}s 短录；如需持续录制请改用"
                "支持 continuous_recording 的传输。"
            )
            duration = new_duration

    # 5. VOFA: basic waveform is kept; high-rate VOFA is throttled explicitly.
    if Feature.VOFA_WAVE in plan_features and vofa_period is not None:
        max_vofa_rate = caps.max_vofa_rate_hz if caps.max_vofa_rate_hz is not None else caps.max_rate_hz
        allowed_period = max(MIN_PERIOD_MS, _ceil_div(1000, max_vofa_rate))
        if vofa_period < allowed_period:
            before = vofa_period
            degradations.append(Degradation(
                "throttle_vofa", "vofa_period_ms", before, allowed_period,
                "vofa_high_rate_limited",
            ))
            reasons.append(Reason(
                "vofa_high_rate_limited",
                f"高率 VOFA 请求 {before} ms 超过当前传输 VOFA 速率上限 {max_vofa_rate} Hz；"
                f"建议降至 {allowed_period} ms（保留低率 VOFA）。",
                {"requested_period_ms": before, "max_vofa_rate_hz": max_vofa_rate,
                 "suggested_period_ms": allowed_period},
            ))
            suggestions.append(
                f"高率 VOFA 已显式限速到 {allowed_period} ms（{max_vofa_rate} Hz）；"
                "如需高率波形请改用 USB/SPI 或确认降级。"
            )
            vofa_period = allowed_period

    # 6. LOG: basic log is kept; flooding is throttled explicitly.
    if (Feature.LOG in plan_features and log_rate is not None
            and caps.max_log_rate_hz is not None and log_rate > caps.max_log_rate_hz):
        before = log_rate
        after = float(caps.max_log_rate_hz)
        degradations.append(Degradation(
            "throttle_log", "log_rate_hz", before, after, "log_flood_limited",
        ))
        reasons.append(Reason(
            "log_flood_limited",
            f"LOG 请求频率 {before:g} Hz 超过当前传输上限 {caps.max_log_rate_hz} Hz；"
            f"建议限流至 {caps.max_log_rate_hz} Hz（保留基础 LOG）。",
            {"requested_log_rate_hz": before, "max_log_rate_hz": caps.max_log_rate_hz},
        ))
        suggestions.append(
            f"LOG 洪泛已显式限流到 {caps.max_log_rate_hz} Hz；"
            "如确需更高日志率请改用更高预算传输或确认降级。"
        )
        log_rate = after

    # 7. Sampling budget: all channels stay; only their periods may increase.
    requested_rate = _rate(requested.channels)
    over_budget = requested_rate > caps.max_samples_per_sec
    slow_channels = {
        key: period for key, period in requested.channels.items() if period < min_period
    }
    new_channels = dict(requested.channels)
    target_period = min_period
    if requested.channels and (over_budget or slow_channels):
        if over_budget:
            slowest_rate = _rate(requested.channels, MAX_PERIOD_MS)
            if slowest_rate > caps.max_samples_per_sec:
                reasons.append(Reason(
                    "rate_over_budget",
                    f"即使把所有通道周期放宽到 {MAX_PERIOD_MS} ms，总采样率 "
                    f"{_num(slowest_rate)} 仍超过传输预算 {caps.max_samples_per_sec} samples/s；"
                    "无法给出不丢通道的降级计划。",
                    {"requested_samples_per_sec": _num(requested_rate),
                     "max_samples_per_sec": caps.max_samples_per_sec,
                     "max_period_ms": MAX_PERIOD_MS,
                     "planned_samples_per_sec": _num(slowest_rate),
                     "feasible": False},
                ))
                suggestions.append(
                    f"总采样需求 {_num(requested_rate)} samples/s 超出预算 "
                    f"{caps.max_samples_per_sec}；即使放宽到 {MAX_PERIOD_MS} ms 仍不可行。"
                    "请减少通道或改用更高预算传输；不会静默丢样本或通道。"
                )
                return _rejected(
                    transport=caps.transport,
                    requested=requested,
                    reasons=reasons,
                    suggestions=suggestions,
                    caps=caps,
                    requested_metrics=requested_metrics,
                )

        low, high = min_period, MAX_PERIOD_MS
        while low < high:
            middle = (low + high) // 2
            if _rate(requested.channels, middle) <= caps.max_samples_per_sec:
                high = middle
            else:
                low = middle + 1
        target_period = low
        new_channels = {
            key: max(period, target_period) for key, period in requested.channels.items()
        }
        if slow_channels:
            reasons.append(Reason(
                "period_below_max_rate",
                f"有 {len(slow_channels)} 路请求周期快于当前传输 max_rate_hz={caps.max_rate_hz} "
                f"允许的最小周期 {min_period} ms；建议放慢到不低于该周期。",
                {"max_rate_hz": caps.max_rate_hz, "min_period_ms": min_period,
                 "channels": {key: slow_channels[key] for key in sorted(slow_channels)}},
            ))
            suggestions.append(
                f"通道周期不得快于 {min_period} ms（max_rate_hz={caps.max_rate_hz}）；"
                f"计划将其放慢到不低于 {min_period} ms。"
            )
        planned_rate = _rate(new_channels)
        if over_budget:
            reasons.append(Reason(
                "rate_over_budget",
                f"请求总采样率 {_num(requested_rate)} samples/s 超过预算 "
                f"{caps.max_samples_per_sec}；建议把统一周期下限提高到 {target_period} ms"
                f"（总采样率约 {_num(planned_rate)} samples/s）。",
                {"requested_samples_per_sec": _num(requested_rate),
                 "max_samples_per_sec": caps.max_samples_per_sec,
                 "suggested_min_period_ms": target_period,
                 "planned_samples_per_sec": _num(planned_rate),
                 "feasible": True},
            ))
            suggestions.append(
                f"总采样率超出预算：可将周期下限统一提高到 {target_period} ms"
                f"（总采样率约 {_num(planned_rate)} samples/s），或减少通道/改用更高预算传输；"
                "降级只显式放慢周期、不丢样本，确认后生效。"
            )
        for key in sorted(requested.channels):
            before = requested.channels[key]
            after = new_channels[key]
            if after != before:
                cause = "rate_over_budget" if over_budget else "period_below_max_rate"
                degradations.append(Degradation("slow_channel", key, before, after, cause))

    effective = Demand(
        channels=new_channels,
        features=frozenset(plan_features),
        image_fps=image_fps,
        vofa_period_ms=vofa_period,
        recording_duration_s=duration,
        log_rate_hz=log_rate,
        provenance=requested.provenance,
    )
    status = Status.DEGRADED if degradations else Status.ACCEPTED
    return Evaluation(
        status=status,
        transport=caps.transport,
        requested=requested,
        effective=effective,
        reasons=tuple(reasons),
        degradations=tuple(degradations),
        dropped_features=tuple(dropped_features),
        suggestions=_dedupe(suggestions),
        requested_metrics=requested_metrics,
        effective_metrics=_metrics(new_channels, caps, min_period),
        capability_degraded_reasons=tuple(caps.degraded_reasons),
        advisory=caps.advisory,
    )


def _capability_signature(caps: Capabilities) -> tuple[Any, ...]:
    """Fields that decide budget/feature dominance (transport name excluded)."""
    return (
        caps.max_samples_per_sec,
        caps.max_channels,
        caps.max_rate_hz,
        caps.features,
        caps.max_log_rate_hz,
        caps.max_vofa_rate_hz,
    )


def _dominates(strong: Capabilities, weak: Capabilities) -> bool:
    """True when ``strong`` provides every budget and feature of ``weak``."""
    return (
        strong.max_samples_per_sec >= weak.max_samples_per_sec
        and strong.max_channels >= weak.max_channels
        and strong.max_rate_hz >= weak.max_rate_hz
        and weak.features <= strong.features
        and _rate_cap_at_least(strong.max_log_rate_hz, weak.max_log_rate_hz)
        and _rate_cap_at_least(strong.max_vofa_rate_hz, weak.max_vofa_rate_hz)
    )


def _rate_cap_at_least(strong: int | None, weak: int | None) -> bool:
    # None is "no additional cap", i.e. unlimited for this comparison.
    if strong is None:
        return True
    if weak is None:
        return False
    return strong >= weak


def _direction(previous: Capabilities, current: Capabilities) -> ChangeDirection:
    if _capability_signature(previous) == _capability_signature(current):
        return ChangeDirection.UNCHANGED
    current_dominates = _dominates(current, previous)
    previous_dominates = _dominates(previous, current)
    if current_dominates and not previous_dominates:
        return ChangeDirection.UPGRADE
    if previous_dominates and not current_dominates:
        return ChangeDirection.DOWNGRADE
    return ChangeDirection.MIXED


@dataclass(frozen=True)
class Negotiation:
    """Result of comparing two capability sets, optionally with a demand.

    A capability change never requires re-merging the same consumers: merging
    is transport-independent.  It does require re-evaluating/re-planning;
    ``requires_remerge`` is therefore always ``False`` here.  A degraded plan
    from the new capabilities still needs explicit confirmation.
    """

    previous: Capabilities
    current: Capabilities
    direction: ChangeDirection
    lost_features: tuple[Feature, ...]
    gained_features: tuple[Feature, ...]
    requires_reevaluation: bool
    requires_remerge: bool
    evaluation: Evaluation | None = None
    requires_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction.value,
            "transport_from": self.previous.transport.value,
            "transport_to": self.current.transport.value,
            "lost_features": [feature.value for feature in self.lost_features],
            "gained_features": [feature.value for feature in self.gained_features],
            "requires_reevaluation": self.requires_reevaluation,
            "requires_remerge": self.requires_remerge,
            "requires_confirmation": self.requires_confirmation,
            "previous": self.previous.to_dict(),
            "current": self.current.to_dict(),
            "evaluation": self.evaluation.to_dict() if self.evaluation is not None else None,
        }


def negotiate(
    previous: Capabilities | str,
    current: Capabilities | str,
    demand: Demand | ConsumerDemand | Mapping[str, Any] | None = None,
) -> Negotiation:
    """Classify a capability change and, if given, re-evaluate the demand.

    Direction is based on budget/feature dominance, not a transport-name rank:
    UART low -> UART mid and UART -> SPI are upgrades, USB -> UART is a
    downgrade, USB -> SPI is mixed (more sample headroom, image removed).
    """
    before = get_capabilities(previous)
    after = get_capabilities(current)
    direction = _direction(before, after)
    lost = tuple(
        feature for feature in FEATURE_PRIORITY
        if feature in before.features and feature not in after.features
    )
    gained = tuple(
        feature for feature in FEATURE_PRIORITY
        if feature in after.features and feature not in before.features
    )
    evaluation = evaluate_demand(demand, after) if demand is not None else None
    return Negotiation(
        previous=before,
        current=after,
        direction=direction,
        lost_features=lost,
        gained_features=gained,
        requires_reevaluation=before != after,
        requires_remerge=False,
        evaluation=evaluation,
        requires_confirmation=(evaluation is not None and evaluation.status is Status.DEGRADED),
    )


def intersect_capabilities(*layers: Capabilities | str) -> Capabilities:
    """Tightest common capability set across layers (link, firmware, gateway).

    Budgets take the minimum, features the intersection, per-feature rate caps
    the smallest finite cap (``None`` means unlimited), and degraded reasons
    the ordered union.  All layers must name the same transport; selecting or
    changing the physical link is the caller's responsibility.  A suggested
    layer keeps the combined result advisory.
    """
    if not layers:
        raise ValueError("intersect_capabilities requires at least one capability layer")
    resolved = [get_capabilities(layer) for layer in layers]
    for layer in resolved:
        issues = _validate_capabilities(layer)
        if issues:
            raise ValueError("; ".join(issue.message for issue in issues))
    transport = resolved[0].transport
    for layer in resolved[1:]:
        if layer.transport is not transport:
            raise ValueError(
                f"cannot intersect capabilities with different transports: "
                f"{transport.value} vs {layer.transport.value}"
            )

    def narrow(values: Iterable[int | None]) -> int | None:
        finite = [value for value in values if value is not None]
        return min(finite) if finite else None

    reasons: list[str] = []
    for layer in resolved:
        for reason in layer.degraded_reasons:
            if reason not in reasons:
                reasons.append(reason)
    features = frozenset.intersection(*(layer.features for layer in resolved))
    return Capabilities(
        transport=transport,
        max_samples_per_sec=min(layer.max_samples_per_sec for layer in resolved),
        max_channels=min(layer.max_channels for layer in resolved),
        max_rate_hz=min(layer.max_rate_hz for layer in resolved),
        features=frozenset(features),
        degraded_reasons=tuple(reasons),
        max_log_rate_hz=narrow(layer.max_log_rate_hz for layer in resolved),
        max_vofa_rate_hz=narrow(layer.max_vofa_rate_hz for layer in resolved),
        advisory=any(layer.advisory for layer in resolved),
    )
