"""Pure-model regressions for ``smartcar_debug.transport_caps``.

No Workbench, serial port, network or real UART/SPI hardware is involved.
The presets are advisory policy values, so the table checks below lock the
documented suggestions (not measured bus limits).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.transport_caps import (  # noqa: E402
    ADVISORY_NOTE,
    CRITICAL_FEATURES,
    DEFAULT_FEATURE_PRIORITY,
    DEGRADATION_ORDER,
    FEATURE_PRIORITY,
    OPTIONAL_FEATURES,
    PRESETS,
    SHORT_RECORDING_SECONDS,
    Capabilities,
    ChangeDirection,
    ConsumerDemand,
    Demand,
    Feature,
    Status,
    Transport,
    evaluate_demand,
    get_capabilities,
    intersect_capabilities,
    merge_demands,
    negotiate,
    ordered_features,
)


def channel_map(count: int, period_ms: int = 1, prefix: str = "ch") -> dict[str, int]:
    return {f"{prefix}{index:02d}": period_ms for index in range(count)}


def all_features() -> frozenset[Feature]:
    return frozenset(Feature)


class PresetModelTests(unittest.TestCase):
    def test_presets_are_named_advisory_and_use_only_the_three_transports(self):
        self.assertEqual(list(PRESETS), ["usb_full", "uart_low", "uart_mid", "spi_high"])
        self.assertEqual(PRESETS["usb_full"].transport, Transport.USB_CDC)
        self.assertEqual(PRESETS["uart_low"].transport, Transport.UART)
        self.assertEqual(PRESETS["uart_mid"].transport, Transport.UART)
        self.assertEqual(PRESETS["spi_high"].transport, Transport.SPI)
        self.assertEqual({caps.transport for caps in PRESETS.values()},
                         {Transport.USB_CDC, Transport.UART, Transport.SPI})
        for caps in PRESETS.values():
            self.assertTrue(caps.advisory, "presets must never masquerade as measured limits")
        self.assertIn("建议", ADVISORY_NOTE)
        self.assertIn("待实测", ADVISORY_NOTE)
        self.assertIs(get_capabilities("usb_cdc"), PRESETS["usb_full"])
        self.assertIs(get_capabilities("usb"), PRESETS["usb_full"])
        self.assertIs(get_capabilities("spi"), PRESETS["spi_high"])
        self.assertIs(get_capabilities("uart_115200"), PRESETS["uart_low"])
        self.assertIs(get_capabilities("uart_460800"), PRESETS["uart_mid"])
        self.assertIs(get_capabilities(PRESETS["uart_low"]), PRESETS["uart_low"])
        with self.assertRaises(KeyError):
            get_capabilities("definitely_not_a_preset")
        with self.assertRaises(TypeError):
            get_capabilities(123)  # type: ignore[arg-type]

    def test_advisory_budget_table_is_locked_as_documented(self):
        expected = {
            # transport, samples/s, channels, per-channel Hz, log Hz cap, VOFA Hz cap
            "usb_full": (Transport.USB_CDC, 32_000, 32, 1_000, None, None),
            "uart_low": (Transport.UART, 1_600, 32, 50, 20, 50),
            "uart_mid": (Transport.UART, 6_400, 32, 200, 20, 50),
            "spi_high": (Transport.SPI, 64_000, 64, 1_000, None, None),
        }
        for name, (transport, samples, channels, rate, log_cap, vofa_cap) in expected.items():
            with self.subTest(preset=name):
                caps = PRESETS[name]
                self.assertEqual(caps.transport, transport)
                self.assertEqual(caps.max_samples_per_sec, samples)
                self.assertEqual(caps.max_channels, channels)
                self.assertEqual(caps.max_rate_hz, rate)
                self.assertEqual(caps.max_log_rate_hz, log_cap)
                self.assertEqual(caps.max_vofa_rate_hz, vofa_cap)
                self.assertTrue(caps.advisory)

    def test_uart_and_spi_presets_disable_the_expected_optional_features(self):
        uart_expected = frozenset({
            Feature.LOG,
            Feature.PARAM_FLASH,
            Feature.BUSINESS_COMMANDS,
            Feature.VOFA_WAVE,
            Feature.MCP_WRITE,
        })
        self.assertEqual(PRESETS["uart_low"].features, uart_expected)
        self.assertEqual(PRESETS["uart_mid"].features, uart_expected)
        self.assertNotIn(Feature.IMAGE, PRESETS["uart_low"].features)
        self.assertNotIn(Feature.CONTINUOUS_RECORDING, PRESETS["uart_low"].features)
        self.assertEqual(PRESETS["spi_high"].features, all_features() - {Feature.IMAGE})
        self.assertNotIn(Feature.IMAGE, PRESETS["spi_high"].features)
        self.assertIn(Feature.CONTINUOUS_RECORDING, PRESETS["spi_high"].features)
        self.assertEqual(PRESETS["usb_full"].features, all_features())
        self.assertEqual(PRESETS["usb_full"].degraded_reasons, ())
        self.assertEqual(PRESETS["spi_high"].degraded_reasons, ("image_disabled",))
        for name in ("uart_low", "uart_mid"):
            reasons = PRESETS[name].degraded_reasons
            for code in ("image_disabled", "continuous_recording_disabled",
                         "vofa_high_rate_limited", "log_flood_limited"):
                self.assertIn(code, reasons)

    def test_feature_priority_and_degradation_order_contract(self):
        self.assertEqual(
            FEATURE_PRIORITY,
            (
                Feature.BUSINESS_COMMANDS,
                Feature.MCP_WRITE,
                Feature.PARAM_FLASH,
                Feature.LOG,
                Feature.CONTINUOUS_RECORDING,
                Feature.VOFA_WAVE,
                Feature.IMAGE,
            ),
        )
        self.assertEqual(DEFAULT_FEATURE_PRIORITY, FEATURE_PRIORITY)
        self.assertEqual(
            DEGRADATION_ORDER,
            (
                Feature.IMAGE,
                Feature.VOFA_WAVE,
                Feature.CONTINUOUS_RECORDING,
                Feature.LOG,
            ),
        )
        self.assertEqual(CRITICAL_FEATURES | OPTIONAL_FEATURES, all_features())
        self.assertFalse(CRITICAL_FEATURES & OPTIONAL_FEATURES)
        self.assertTrue(set(DEGRADATION_ORDER) <= OPTIONAL_FEATURES)
        critical_positions = [FEATURE_PRIORITY.index(item) for item in CRITICAL_FEATURES]
        optional_positions = [FEATURE_PRIORITY.index(item) for item in OPTIONAL_FEATURES]
        self.assertLess(max(critical_positions), min(optional_positions))
        self.assertEqual(
            ordered_features([Feature.IMAGE, Feature.LOG, Feature.BUSINESS_COMMANDS]),
            (Feature.BUSINESS_COMMANDS, Feature.LOG, Feature.IMAGE),
        )


class MergeDemandTests(unittest.TestCase):
    def test_fastest_period_wins_once_and_provenance_is_kept(self):
        fast = ConsumerDemand("group:fast", {"x": 1, "y": 10}, features={Feature.LOG})
        watch = ConsumerDemand("watch", {"x": 5, "z": 20}, features={Feature.VOFA_WAVE})
        merged = merge_demands([fast, watch])
        self.assertEqual(merged.channels, {"x": 1, "y": 10, "z": 20})
        self.assertEqual(merged.features, frozenset({Feature.LOG, Feature.VOFA_WAVE}))
        self.assertEqual(dict(merged.provenance), {
            "x": ("group:fast", "watch"),
            "y": ("group:fast",),
            "z": ("watch",),
        })
        # x is counted once: 1 ms + 10 ms + 20 ms = 1150 samples/s exactly.
        caps = Capabilities(
            transport=Transport.USB_CDC,
            max_samples_per_sec=1_150,
            max_channels=3,
            max_rate_hz=1_000,
            features=all_features(),
            advisory=True,
        )
        result = evaluate_demand(merged, caps)
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertEqual(result.requested_metrics.channels, 3)
        self.assertEqual(result.requested_metrics.samples_per_sec, 1_150)
        self.assertIs(result.requested, merged)

    def test_features_union_and_metadata_merge_rules(self):
        recording = ConsumerDemand(
            "recording", {"x": 20}, features={Feature.CONTINUOUS_RECORDING},
            recording_duration_s=120,
        )
        vofa = ConsumerDemand(
            "vofa_wave", {"x": 10}, features={Feature.VOFA_WAVE}, vofa_period_ms=10,
        )
        log = ConsumerDemand("log", features={Feature.LOG}, log_rate_hz=100)
        image = ConsumerDemand("image", features={Feature.IMAGE}, image_fps=30)
        merged = merge_demands([recording, vofa, log, image])
        self.assertEqual(merged.channels, {"x": 10})
        self.assertEqual(merged.features, frozenset({
            Feature.CONTINUOUS_RECORDING,
            Feature.VOFA_WAVE,
            Feature.LOG,
            Feature.IMAGE,
        }))
        self.assertEqual(merged.recording_duration_s, 120)
        self.assertEqual(merged.vofa_period_ms, 10)
        self.assertEqual(merged.log_rate_hz, 100)
        self.assertEqual(merged.image_fps, 30)
        self.assertEqual(dict(merged.provenance), {"x": ("recording", "vofa_wave")})

    def test_unbounded_recording_wins_over_a_numeric_duration(self):
        merged = merge_demands([
            ConsumerDemand("rec-a", {"x": 20}, features={Feature.CONTINUOUS_RECORDING}),
            ConsumerDemand("rec-b", {"x": 30}, recording_duration_s=60),
        ])
        self.assertEqual(merged.channels, {"x": 20})
        self.assertIn(Feature.CONTINUOUS_RECORDING, merged.features)
        self.assertIsNone(merged.recording_duration_s)

    def test_empty_and_mapping_merges_are_equivalent(self):
        self.assertEqual(merge_demands(), Demand())
        self.assertEqual(evaluate_demand(merge_demands(), "uart_low").status, Status.ACCEPTED)
        from_mapping = merge_demands({"group:fast": {"x": 1}, "watch": {"x": 5, "y": 20}})
        from_objects = merge_demands([
            ConsumerDemand("group:fast", {"x": 1}),
            ConsumerDemand("watch", {"x": 5, "y": 20}),
        ])
        self.assertEqual(from_mapping, from_objects)
        self.assertEqual(from_mapping.channels, {"x": 1, "y": 20})
        with self.assertRaises(TypeError):
            merge_demands({"bad": 3})  # type: ignore[dict-item]

    def test_demand_items_and_single_consumer_can_be_evaluated(self):
        merged = merge_demands([
            Demand(channels={"x": 1}, features={Feature.LOG}),
            Demand(channels={"x": 5, "y": 20}),
        ])
        self.assertEqual(merged.channels, {"x": 1, "y": 20})
        self.assertEqual(dict(merged.provenance), {"x": ("demand",), "y": ("demand",)})
        result = evaluate_demand(
            ConsumerDemand("watch", {"x": 20}, features={Feature.LOG}), "uart_low",
        )
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertEqual(dict(result.requested.provenance), {"x": ("watch",)})


class EvaluateUsbTests(unittest.TestCase):
    def test_usb_full_load_including_every_feature_is_accepted_unchanged(self):
        demand = Demand(
            channels=channel_map(32, 1),
            features=all_features(),
            image_fps=30,
            vofa_period_ms=1,
            recording_duration_s=3600.0,
            log_rate_hz=100,
        )
        result = evaluate_demand(demand, PRESETS["usb_full"])
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertTrue(result.accepted)
        self.assertFalse(result.degraded)
        self.assertFalse(result.rejected)
        self.assertIs(result.requested, demand)
        self.assertEqual(result.effective, demand)
        self.assertEqual(result.transport, Transport.USB_CDC)
        self.assertEqual(result.requested_metrics.channels, 32)
        self.assertEqual(result.requested_metrics.samples_per_sec, 32_000)
        self.assertEqual(result.requested_metrics.peak_rate_hz, 1_000)
        self.assertEqual(result.requested_metrics.max_samples_per_sec, 32_000)
        self.assertEqual(result.requested_metrics.max_channels, 32)
        self.assertEqual(result.requested_metrics.max_rate_hz, 1_000)
        self.assertEqual(result.requested_metrics.min_period_ms, 1)
        self.assertEqual(result.effective_metrics, result.requested_metrics)
        self.assertEqual(result.reasons, ())
        self.assertEqual(result.degradations, ())
        self.assertEqual(result.dropped_features, ())
        self.assertEqual(result.suggestions, ())
        self.assertEqual(result.capability_degraded_reasons, ())
        self.assertTrue(result.advisory)


class EvaluateUartTests(unittest.TestCase):
    def test_uart_low_over_budget_returns_complete_explicit_plan(self):
        demand = Demand(
            channels=channel_map(32, 1),
            features=all_features(),
            image_fps=30,
            vofa_period_ms=5,
            log_rate_hz=100,
            recording_duration_s=300.0,
        )
        caps = PRESETS["uart_low"]
        result = evaluate_demand(demand, "uart_low")
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertIs(result.requested, demand)
        self.assertEqual(result.transport, Transport.UART)
        self.assertTrue(result.advisory)
        self.assertEqual(result.capability_degraded_reasons, caps.degraded_reasons)

        # Requested vs planned budget: all 32 channels survive, slowed to 20 ms.
        self.assertEqual(result.requested_metrics.channels, 32)
        self.assertEqual(result.requested_metrics.samples_per_sec, 32_000)
        self.assertEqual(result.requested_metrics.peak_rate_hz, 1_000)
        self.assertEqual(result.requested_metrics.min_period_ms, 20)
        self.assertEqual(result.effective_metrics.channels, 32)
        self.assertEqual(result.effective_metrics.samples_per_sec, 1_600)
        self.assertEqual(result.effective_metrics.peak_rate_hz, 50)
        self.assertEqual(result.effective_metrics.min_period_ms, 20)
        self.assertEqual(set(result.effective.channels), set(demand.channels))
        self.assertTrue(all(period == 20 for period in result.effective.channels.values()))

        expected = Demand(
            channels={key: 20 for key in demand.channels},
            features=frozenset({
                Feature.LOG,
                Feature.PARAM_FLASH,
                Feature.BUSINESS_COMMANDS,
                Feature.VOFA_WAVE,
                Feature.MCP_WRITE,
            }),
            image_fps=None,
            vofa_period_ms=20,
            recording_duration_s=SHORT_RECORDING_SECONDS,
            log_rate_hz=20.0,
        )
        self.assertEqual(result.effective, expected)
        self.assertEqual(
            result.dropped_features, (Feature.IMAGE, Feature.CONTINUOUS_RECORDING),
        )
        self.assertEqual(
            [reason.code for reason in result.reasons],
            [
                "image_disabled",
                "continuous_recording_disabled",
                "long_recording_limited",
                "vofa_high_rate_limited",
                "log_flood_limited",
                "period_below_max_rate",
                "rate_over_budget",
            ],
        )
        kinds = Counter(change.kind for change in result.degradations)
        self.assertEqual(kinds, {
            "drop_feature": 2,
            "shorten_recording": 1,
            "throttle_vofa": 1,
            "throttle_log": 1,
            "slow_channel": 32,
        })
        self.assertEqual(len(result.degradations), 37)
        slow = {
            change.target: (change.before, change.after, change.reason)
            for change in result.degradations if change.kind == "slow_channel"
        }
        self.assertEqual(set(slow), set(demand.channels))
        self.assertTrue(all(value == (1, 20, "rate_over_budget") for value in slow.values()))
        drop = [
            (change.target, change.before, change.after, change.reason)
            for change in result.degradations if change.kind == "drop_feature"
        ]
        self.assertEqual(drop, [
            ("image", True, False, "image_disabled"),
            ("continuous_recording", True, False, "continuous_recording_disabled"),
        ])
        throttle = {
            change.target: (change.before, change.after)
            for change in result.degradations
            if change.kind in {"throttle_vofa", "throttle_log", "shorten_recording"}
        }
        self.assertEqual(throttle, {
            "recording_duration_s": (300.0, SHORT_RECORDING_SECONDS),
            "vofa_period_ms": (5, 20),
            "log_rate_hz": (100, 20.0),
        })
        by_code = {reason.code: reason for reason in result.reasons}
        rate_details = by_code["rate_over_budget"].details
        self.assertEqual(rate_details["requested_samples_per_sec"], 32_000)
        self.assertEqual(rate_details["max_samples_per_sec"], 1_600)
        self.assertEqual(rate_details["suggested_min_period_ms"], 20)
        self.assertEqual(rate_details["planned_samples_per_sec"], 1_600)
        self.assertTrue(rate_details["feasible"])
        period_details = by_code["period_below_max_rate"].details
        self.assertEqual(period_details["max_rate_hz"], 50)
        self.assertEqual(period_details["min_period_ms"], 20)
        self.assertEqual(len(period_details["channels"]), 32)
        self.assertGreaterEqual(len(result.suggestions), 6)
        self.assertTrue(all(result.suggestions))
        self.assertTrue(any("确认" in item for item in result.suggestions))

        payload = result.to_dict()
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["transport"], "uart")
        self.assertEqual(len(payload["reasons"]), 7)
        self.assertEqual(len(payload["degradations"]), 37)
        self.assertEqual(set(payload["effective"]["channels"].values()), {20})
        self.assertEqual(
            set(payload["effective"]["features"]),
            {"log", "param_flash", "business_commands", "vofa_wave", "mcp_write"},
        )
        json.dumps(payload, ensure_ascii=False, allow_nan=False)

    def test_uart_mid_targets_five_ms_and_changes_only_violating_channels(self):
        over = evaluate_demand(Demand(channels=channel_map(32, 1)), "uart_mid")
        self.assertEqual(over.status, Status.DEGRADED)
        self.assertEqual(over.effective_metrics.samples_per_sec, 6_400)
        self.assertEqual(over.effective_metrics.peak_rate_hz, 200)
        self.assertTrue(all(period == 5 for period in over.effective.channels.values()))
        self.assertEqual([reason.code for reason in over.reasons],
                         ["period_below_max_rate", "rate_over_budget"])
        self.assertEqual(Counter(change.kind for change in over.degradations),
                         {"slow_channel": 32})
        self.assertTrue(all(change.before == 1 and change.after == 5
                            and change.reason == "rate_over_budget"
                            for change in over.degradations))

        exact_demand = Demand(channels=channel_map(32, 5))
        exact = evaluate_demand(exact_demand, "uart_mid")
        self.assertEqual(exact.status, Status.ACCEPTED)
        self.assertEqual(exact.effective, exact_demand)
        self.assertEqual(exact.effective_metrics.samples_per_sec, 6_400)
        self.assertEqual(exact.effective_metrics.peak_rate_hz, 200)
        self.assertEqual(exact.reasons, ())

        mixed = {**channel_map(31, 5), "fast": 4}
        partial = evaluate_demand(Demand(channels=mixed), "uart_mid")
        self.assertEqual(partial.status, Status.DEGRADED)
        self.assertEqual(partial.requested_metrics.samples_per_sec, 6_450)
        self.assertEqual(partial.effective_metrics.samples_per_sec, 6_400)
        self.assertEqual(partial.effective.channels, {key: 5 for key in mixed})
        slows = [change for change in partial.degradations if change.kind == "slow_channel"]
        self.assertEqual(len(slows), 1)
        self.assertEqual((slows[0].target, slows[0].before, slows[0].after),
                         ("fast", 4, 5))
        self.assertEqual([reason.code for reason in partial.reasons],
                         ["period_below_max_rate", "rate_over_budget"])
        period_reason = next(r for r in partial.reasons if r.code == "period_below_max_rate")
        self.assertEqual(period_reason.details["channels"], {"fast": 4})


class EvaluateSpiTests(unittest.TestCase):
    def test_spi_high_accepts_64_channels_at_1khz_with_supported_features(self):
        demand = Demand(
            channels=channel_map(64, 1),
            features=frozenset(Feature) - {Feature.IMAGE},
            vofa_period_ms=1,
            log_rate_hz=1_000,
            recording_duration_s=None,
        )
        result = evaluate_demand(demand, "spi_high")
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertEqual(result.transport, Transport.SPI)
        self.assertEqual(result.effective, demand)
        self.assertEqual(result.requested_metrics.channels, 64)
        self.assertEqual(result.requested_metrics.samples_per_sec, 64_000)
        self.assertEqual(result.requested_metrics.peak_rate_hz, 1_000)
        self.assertEqual(result.effective_metrics.min_period_ms, 1)
        self.assertEqual(result.reasons, ())
        self.assertEqual(result.degradations, ())
        self.assertEqual(result.dropped_features, ())

        usb_same = evaluate_demand(Demand(channels=channel_map(64, 1)), "usb_full")
        self.assertEqual(usb_same.status, Status.REJECTED)
        self.assertEqual(usb_same.reasons[0].code, "channels_over_capacity")
        self.assertEqual(
            dict(usb_same.reasons[0].details),
            {"requested_channels": 64, "max_channels": 32},
        )
        self.assertIsNone(usb_same.effective)

    def test_spi_high_sampling_headroom_drops_unverified_image_explicitly(self):
        demand = Demand(
            channels=channel_map(48, 1),
            features=frozenset({Feature.IMAGE, Feature.LOG}),
            image_fps=30,
            log_rate_hz=100,
        )
        result = evaluate_demand(demand, "spi_high")
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertEqual(result.requested_metrics.samples_per_sec, 48_000)
        self.assertEqual(result.effective_metrics.samples_per_sec, 48_000)
        self.assertEqual(result.effective.channels, demand.channels)
        self.assertEqual(result.dropped_features, (Feature.IMAGE,))
        self.assertEqual(result.effective.features, frozenset({Feature.LOG}))
        self.assertIsNone(result.effective.image_fps)
        self.assertEqual([reason.code for reason in result.reasons], ["image_disabled"])
        self.assertEqual(len(result.degradations), 1)
        change = result.degradations[0]
        self.assertEqual(
            (change.kind, change.target, change.before, change.after, change.reason),
            ("drop_feature", "image", True, False, "image_disabled"),
        )
        self.assertTrue(result.suggestions)
        self.assertEqual(result.capability_degraded_reasons, ("image_disabled",))

        no_image = evaluate_demand(
            Demand(channels=channel_map(48, 1), features={Feature.LOG}, log_rate_hz=100),
            "spi_high",
        )
        self.assertEqual(no_image.status, Status.ACCEPTED)
        self.assertEqual(no_image.effective_metrics.samples_per_sec, 48_000)
        usb_48 = evaluate_demand(Demand(channels=channel_map(48, 1)), "usb_full")
        self.assertEqual(usb_48.status, Status.REJECTED)
        self.assertEqual(usb_48.reasons[0].code, "channels_over_capacity")


class FeaturePolicyTests(unittest.TestCase):
    def test_uart_disables_image_and_long_recording_but_keeps_baseline(self):
        demand = Demand(
            channels={"a": 20, "b": 5},
            features=all_features(),
            image_fps=30,
            vofa_period_ms=20,
            log_rate_hz=20,
            recording_duration_s=600,
        )
        result = evaluate_demand(demand, "uart_mid")
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertEqual(result.effective.channels, demand.channels)
        self.assertEqual(result.effective_metrics.samples_per_sec, 250)
        # Baseline watch, short recording, acknowledged writes and LOG stay.
        self.assertEqual(result.dropped_features,
                         (Feature.IMAGE, Feature.CONTINUOUS_RECORDING))
        self.assertEqual(result.effective.features, frozenset({
            Feature.LOG,
            Feature.PARAM_FLASH,
            Feature.BUSINESS_COMMANDS,
            Feature.VOFA_WAVE,
            Feature.MCP_WRITE,
        }))
        self.assertTrue(Feature.BUSINESS_COMMANDS in result.effective.features)
        self.assertTrue(Feature.MCP_WRITE in result.effective.features)
        self.assertIsNone(result.effective.image_fps)
        self.assertEqual(result.effective.recording_duration_s, SHORT_RECORDING_SECONDS)
        self.assertEqual(result.effective.vofa_period_ms, 20)
        self.assertEqual(result.effective.log_rate_hz, 20)
        self.assertEqual([reason.code for reason in result.reasons], [
            "image_disabled",
            "continuous_recording_disabled",
            "long_recording_limited",
        ])
        self.assertEqual(
            Counter(change.kind for change in result.degradations),
            {"drop_feature": 2, "shorten_recording": 1},
        )
        self.assertNotIn("throttle_vofa", {c.kind for c in result.degradations})
        self.assertNotIn("throttle_log", {c.kind for c in result.degradations})

    def test_short_recording_is_baseline_and_the_threshold_is_explicit(self):
        exact = evaluate_demand(
            Demand(channels={"x": 20}, recording_duration_s=SHORT_RECORDING_SECONDS),
            "uart_low",
        )
        self.assertEqual(exact.status, Status.ACCEPTED)
        self.assertEqual(exact.effective.recording_duration_s, SHORT_RECORDING_SECONDS)
        self.assertEqual(exact.reasons, ())
        self.assertEqual(exact.dropped_features, ())

        over = evaluate_demand(
            Demand(channels={"x": 20}, recording_duration_s=SHORT_RECORDING_SECONDS + 0.0001),
            "uart_low",
        )
        self.assertEqual(over.status, Status.DEGRADED)
        self.assertEqual(over.effective.recording_duration_s, SHORT_RECORDING_SECONDS)
        self.assertEqual(over.dropped_features, ())
        self.assertEqual([change.kind for change in over.degradations], ["shorten_recording"])
        self.assertEqual(over.degradations[0].before, SHORT_RECORDING_SECONDS + 0.0001)
        self.assertEqual(over.degradations[0].after, SHORT_RECORDING_SECONDS)
        self.assertEqual([reason.code for reason in over.reasons], ["long_recording_limited"])

        short_with_feature = evaluate_demand(
            Demand(
                channels={"x": 20},
                features={Feature.CONTINUOUS_RECORDING},
                recording_duration_s=10,
            ),
            "uart_low",
        )
        self.assertEqual(short_with_feature.status, Status.DEGRADED)
        self.assertEqual(short_with_feature.dropped_features, (Feature.CONTINUOUS_RECORDING,))
        self.assertEqual(short_with_feature.effective.recording_duration_s, 10)
        self.assertEqual(
            [change.kind for change in short_with_feature.degradations], ["drop_feature"],
        )

        unbounded = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.CONTINUOUS_RECORDING}),
            "uart_low",
        )
        self.assertEqual(unbounded.status, Status.DEGRADED)
        self.assertEqual(unbounded.effective.recording_duration_s, SHORT_RECORDING_SECONDS)
        self.assertEqual(
            [change.kind for change in unbounded.degradations],
            ["drop_feature", "shorten_recording"],
        )
        self.assertIsNone(unbounded.degradations[1].before)

    def test_missing_critical_features_are_rejected_never_degraded(self):
        caps = replace(
            PRESETS["uart_low"],
            features=frozenset({Feature.BUSINESS_COMMANDS, Feature.LOG}),
        )
        demand = Demand(
            channels={"x": 20},
            features=frozenset({
                Feature.BUSINESS_COMMANDS,
                Feature.MCP_WRITE,
                Feature.PARAM_FLASH,
                Feature.LOG,
            }),
        )
        result = evaluate_demand(demand, caps)
        self.assertEqual(result.status, Status.REJECTED)
        self.assertIsNone(result.effective)
        self.assertEqual(result.degradations, ())
        self.assertEqual(result.dropped_features, ())
        self.assertEqual([reason.code for reason in result.reasons],
                         ["required_feature_unavailable"] * 2)
        self.assertEqual([reason.details["feature"] for reason in result.reasons],
                         ["mcp_write", "param_flash"])
        self.assertTrue(all(reason.details["required_by"] == reason.details["feature"]
                            for reason in result.reasons))
        self.assertTrue(result.suggestions)
        self.assertIsNotNone(result.requested_metrics)
        self.assertEqual(result.requested_metrics.samples_per_sec, 50)
        self.assertEqual(result.capability_degraded_reasons, caps.degraded_reasons)

        no_commands = replace(PRESETS["uart_low"], features=frozenset({Feature.LOG}))
        command = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.BUSINESS_COMMANDS}),
            no_commands,
        )
        self.assertEqual(command.status, Status.REJECTED)
        self.assertEqual(command.reasons[0].code, "required_feature_unavailable")
        self.assertEqual(command.reasons[0].details["feature"], "business_commands")
        self.assertIsNone(command.effective)

    def test_mcp_write_and_param_flash_require_the_ack_command_path(self):
        caps = replace(
            PRESETS["usb_full"],
            features=PRESETS["usb_full"].features - {Feature.BUSINESS_COMMANDS},
        )
        for feature in (Feature.MCP_WRITE, Feature.PARAM_FLASH):
            with self.subTest(feature=feature.value):
                result = evaluate_demand(
                    Demand(channels={"x": 20}, features={feature}), caps,
                )
                self.assertEqual(result.status, Status.REJECTED)
                self.assertIsNone(result.effective)
                self.assertEqual([reason.code for reason in result.reasons],
                                 ["required_feature_unavailable"])
                self.assertEqual(
                    dict(result.reasons[0].details),
                    {"feature": "business_commands", "required_by": feature.value},
                )
                self.assertTrue(any("ACK" in item for item in result.suggestions))

    def test_unsupported_optional_features_drop_in_degradation_priority_order(self):
        caps = Capabilities(
            transport=Transport.UART,
            max_samples_per_sec=32_000,
            max_channels=32,
            max_rate_hz=1_000,
            features=frozenset({
                Feature.BUSINESS_COMMANDS,
                Feature.MCP_WRITE,
                Feature.PARAM_FLASH,
            }),
        )
        demand = Demand(
            channels={"x": 20},
            features=all_features(),
            image_fps=30,
            vofa_period_ms=5,
            recording_duration_s=600,
            log_rate_hz=100,
        )
        result = evaluate_demand(demand, caps)
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertEqual(result.dropped_features, DEGRADATION_ORDER)
        self.assertEqual(result.dropped_features, (
            Feature.IMAGE,
            Feature.VOFA_WAVE,
            Feature.CONTINUOUS_RECORDING,
            Feature.LOG,
        ))
        self.assertEqual(result.effective.features, frozenset({
            Feature.BUSINESS_COMMANDS, Feature.MCP_WRITE, Feature.PARAM_FLASH,
        }))
        self.assertIsNone(result.effective.image_fps)
        self.assertIsNone(result.effective.vofa_period_ms)
        self.assertEqual(result.effective.recording_duration_s, SHORT_RECORDING_SECONDS)
        self.assertIsNone(result.effective.log_rate_hz)
        self.assertEqual(result.effective.channels, {"x": 20})
        self.assertEqual([reason.code for reason in result.reasons], [
            "image_disabled",
            "vofa_wave_disabled",
            "continuous_recording_disabled",
            "log_disabled",
            "long_recording_limited",
        ])
        self.assertEqual(
            [change.kind for change in result.degradations],
            ["drop_feature", "drop_feature", "drop_feature", "drop_feature",
             "shorten_recording"],
        )
        self.assertNotIn("throttle_vofa", {c.kind for c in result.degradations})
        self.assertNotIn("throttle_log", {c.kind for c in result.degradations})
        self.assertEqual(result.effective_metrics.samples_per_sec, 50)

    def test_vofa_and_log_high_rates_are_throttled_but_features_remain(self):
        at_limit = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.VOFA_WAVE}, vofa_period_ms=20),
            "uart_mid",
        )
        self.assertEqual(at_limit.status, Status.ACCEPTED)
        self.assertEqual(at_limit.effective.vofa_period_ms, 20)

        high_vofa = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.VOFA_WAVE}, vofa_period_ms=19),
            "uart_mid",
        )
        self.assertEqual(high_vofa.status, Status.DEGRADED)
        self.assertEqual(high_vofa.effective.channels, {"x": 20})
        self.assertEqual(high_vofa.effective.vofa_period_ms, 20)
        self.assertIn(Feature.VOFA_WAVE, high_vofa.effective.features)
        self.assertEqual(high_vofa.dropped_features, ())
        self.assertEqual([reason.code for reason in high_vofa.reasons],
                         ["vofa_high_rate_limited"])
        change = high_vofa.degradations[0]
        self.assertEqual(
            (change.kind, change.target, change.before, change.after, change.reason),
            ("throttle_vofa", "vofa_period_ms", 19, 20, "vofa_high_rate_limited"),
        )
        self.assertTrue(high_vofa.suggestions)

        low_uart_vofa = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.VOFA_WAVE}, vofa_period_ms=10),
            "uart_low",
        )
        self.assertEqual(low_uart_vofa.status, Status.DEGRADED)
        self.assertEqual(low_uart_vofa.effective.channels, {"x": 20})
        self.assertEqual(low_uart_vofa.effective.vofa_period_ms, 20)
        self.assertEqual([change.kind for change in low_uart_vofa.degradations],
                         ["throttle_vofa"])

        at_log_limit = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.LOG}, log_rate_hz=20),
            "uart_mid",
        )
        self.assertEqual(at_log_limit.status, Status.ACCEPTED)
        self.assertEqual(at_log_limit.effective.log_rate_hz, 20)

        flood = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.LOG}, log_rate_hz=20.0001),
            "uart_mid",
        )
        self.assertEqual(flood.status, Status.DEGRADED)
        self.assertEqual(flood.effective.log_rate_hz, 20.0)
        self.assertIn(Feature.LOG, flood.effective.features)
        self.assertEqual(flood.effective.channels, {"x": 20})
        self.assertEqual(flood.dropped_features, ())
        self.assertEqual([reason.code for reason in flood.reasons], ["log_flood_limited"])
        change = flood.degradations[0]
        self.assertEqual(
            (change.kind, change.target, change.before, change.after, change.reason),
            ("throttle_log", "log_rate_hz", 20.0001, 20.0, "log_flood_limited"),
        )
        self.assertTrue(flood.suggestions)

        usb_fast = evaluate_demand(
            Demand(
                channels={"x": 1}, features={Feature.VOFA_WAVE, Feature.LOG},
                vofa_period_ms=1, log_rate_hz=1_000,
            ),
            "usb_full",
        )
        self.assertEqual(usb_fast.status, Status.ACCEPTED)
        self.assertEqual(usb_fast.reasons, ())


class EmptyAndBoundaryTests(unittest.TestCase):
    def test_empty_demand_is_accepted_on_every_preset(self):
        for name, caps in PRESETS.items():
            with self.subTest(preset=name):
                for demand in (Demand(), Demand(channels={}), {}):
                    result = evaluate_demand(demand, name)
                    self.assertEqual(result.status, Status.ACCEPTED)
                    self.assertEqual(result.effective, Demand())
                    self.assertIsNotNone(result.requested_metrics)
                    self.assertEqual(result.requested_metrics.channels, 0)
                    self.assertEqual(result.requested_metrics.samples_per_sec, 0)
                    self.assertEqual(result.requested_metrics.peak_rate_hz, 0)
                    self.assertEqual(result.effective_metrics, result.requested_metrics)
                    self.assertEqual(result.reasons, ())
                    self.assertEqual(result.degradations, ())
                    self.assertEqual(result.dropped_features, ())
                    self.assertEqual(result.suggestions, ())
                    self.assertEqual(result.transport, caps.transport)
                    self.assertEqual(result.capability_degraded_reasons, caps.degraded_reasons)
                    self.assertTrue(result.advisory)
        # Empty caps still accept an empty demand (no channel needs budget).
        empty_caps = replace(PRESETS["usb_full"], max_channels=0, max_samples_per_sec=0)
        self.assertEqual(evaluate_demand(Demand(), empty_caps).status, Status.ACCEPTED)

    def test_feature_only_demand_can_degrade_without_any_channel(self):
        result = evaluate_demand(Demand(features={Feature.IMAGE}), "uart_low")
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertEqual(result.effective.channels, {})
        self.assertEqual(result.effective.features, frozenset())
        self.assertEqual(result.dropped_features, (Feature.IMAGE,))
        self.assertEqual([reason.code for reason in result.reasons], ["image_disabled"])
        self.assertEqual(result.effective_metrics.channels, 0)
        self.assertEqual(result.effective_metrics.samples_per_sec, 0)
        accepted = evaluate_demand(
            Demand(features={Feature.BUSINESS_COMMANDS}), "usb_full",
        )
        self.assertEqual(accepted.status, Status.ACCEPTED)
        self.assertEqual(accepted.effective.features, frozenset({Feature.BUSINESS_COMMANDS}))
        # Mapping input accepts plain feature-name strings as well.
        mapped = evaluate_demand(
            {"channels": {"x": 20}, "features": ["log"]}, "uart_low",
        )
        self.assertEqual(mapped.status, Status.ACCEPTED)
        self.assertEqual(mapped.effective.features, frozenset({Feature.LOG}))
        self.assertEqual(mapped.effective.channels, {"x": 20})

    def test_exact_rate_boundary_uses_exact_fractions_not_floats(self):
        exact_caps = replace(
            PRESETS["usb_full"], max_samples_per_sec=1_000, max_channels=3,
        )
        exact = evaluate_demand(
            Demand(channels={"a": 3, "b": 3, "c": 3}), exact_caps,
        )
        # 3 channels x (1000 / 3) samples/s sums to exactly 1000.
        self.assertEqual(exact.status, Status.ACCEPTED)
        self.assertEqual(exact.requested_metrics.samples_per_sec, 1_000)
        self.assertAlmostEqual(exact.requested_metrics.peak_rate_hz, 333.333, places=3)

        two_caps = replace(
            PRESETS["usb_full"], max_samples_per_sec=2_000, max_channels=2,
        )
        two = Demand(channels={"a": 1, "b": 1})
        accepted = evaluate_demand(two, two_caps)
        self.assertEqual(accepted.status, Status.ACCEPTED)
        self.assertEqual(accepted.requested_metrics.samples_per_sec, 2_000)

        one_unit_less = replace(two_caps, max_samples_per_sec=1_999)
        degraded = evaluate_demand(two, one_unit_less)
        self.assertEqual(degraded.status, Status.DEGRADED)
        self.assertEqual(degraded.requested_metrics.samples_per_sec, 2_000)
        self.assertEqual(degraded.effective.channels, {"a": 2, "b": 2})
        self.assertEqual(degraded.effective_metrics.samples_per_sec, 1_000)
        self.assertEqual([reason.code for reason in degraded.reasons], ["rate_over_budget"])
        self.assertEqual(
            [(change.kind, change.before, change.after, change.reason)
             for change in degraded.degradations],
            [("slow_channel", 1, 2, "rate_over_budget")] * 2,
        )
        by_code = {reason.code: reason for reason in degraded.reasons}
        self.assertEqual(by_code["rate_over_budget"].details["suggested_min_period_ms"], 2)
        self.assertEqual(by_code["rate_over_budget"].details["planned_samples_per_sec"], 1_000)

    def test_channel_count_boundaries(self):
        usb32 = evaluate_demand(Demand(channels=channel_map(32, 1)), "usb_full")
        self.assertEqual(usb32.status, Status.ACCEPTED)
        usb33 = evaluate_demand(Demand(channels=channel_map(33, 1)), "usb_full")
        self.assertEqual(usb33.status, Status.REJECTED)
        self.assertEqual([reason.code for reason in usb33.reasons],
                         ["channels_over_capacity"])
        self.assertEqual(
            dict(usb33.reasons[0].details),
            {"requested_channels": 33, "max_channels": 32},
        )
        self.assertIsNone(usb33.effective)
        self.assertIsNone(usb33.effective_metrics)
        self.assertEqual(usb33.degradations, ())
        self.assertEqual(usb33.dropped_features, ())
        self.assertTrue(usb33.suggestions)
        self.assertEqual(usb33.requested_metrics.channels, 33)
        self.assertEqual(usb33.requested_metrics.samples_per_sec, 33_000)

        spi64 = evaluate_demand(Demand(channels=channel_map(64, 1)), "spi_high")
        self.assertEqual(spi64.status, Status.ACCEPTED)
        spi65 = evaluate_demand(Demand(channels=channel_map(65, 1)), "spi_high")
        self.assertEqual(spi65.status, Status.REJECTED)
        self.assertEqual(spi65.reasons[0].code, "channels_over_capacity")
        self.assertEqual(spi65.reasons[0].details["max_channels"], 64)
        self.assertIsNone(spi65.effective)

    def test_period_min_max_and_per_channel_rate_floor_boundaries(self):
        accepted = evaluate_demand(Demand(channels={"x": 20}), "uart_low")
        self.assertEqual(accepted.status, Status.ACCEPTED)
        self.assertEqual(accepted.requested_metrics.min_period_ms, 20)
        self.assertEqual(accepted.requested_metrics.peak_rate_hz, 50)

        too_fast = evaluate_demand(Demand(channels={"x": 19}), "uart_low")
        self.assertEqual(too_fast.status, Status.DEGRADED)
        self.assertEqual(too_fast.effective.channels, {"x": 20})
        self.assertEqual(too_fast.requested_metrics.samples_per_sec, 52.632)
        self.assertEqual(too_fast.effective_metrics.samples_per_sec, 50)
        self.assertEqual([reason.code for reason in too_fast.reasons],
                         ["period_below_max_rate"])
        change = too_fast.degradations[0]
        self.assertEqual(
            (change.kind, change.target, change.before, change.after, change.reason),
            ("slow_channel", "x", 19, 20, "period_below_max_rate"),
        )
        self.assertTrue(too_fast.suggestions)

        slower = evaluate_demand(Demand(channels={"x": 21}), "uart_low")
        self.assertEqual(slower.status, Status.ACCEPTED)
        self.assertEqual(slower.reasons, ())

        max_period = evaluate_demand(Demand(channels={"x": 65535}), "uart_low")
        self.assertEqual(max_period.status, Status.ACCEPTED)
        self.assertEqual(max_period.effective.channels, {"x": 65535})
        self.assertAlmostEqual(max_period.requested_metrics.samples_per_sec, 0.015, places=3)

        mid_min = evaluate_demand(Demand(channels={"x": 5}), "uart_mid")
        self.assertEqual(mid_min.status, Status.ACCEPTED)
        mid_fast = evaluate_demand(Demand(channels={"x": 4}), "uart_mid")
        self.assertEqual(mid_fast.status, Status.DEGRADED)
        self.assertEqual(mid_fast.effective.channels, {"x": 5})
        self.assertEqual([reason.code for reason in mid_fast.reasons],
                         ["period_below_max_rate"])

        for bad in (0, -1, 65536, 1.5, "1", True, None):
            with self.subTest(period=bad):
                rejected = evaluate_demand(
                    Demand(channels={"x": bad}),  # type: ignore[dict-item]
                    "usb_full",
                )
                self.assertEqual(rejected.status, Status.REJECTED)
                self.assertEqual(rejected.reasons[0].code, "invalid_period")
                self.assertEqual(rejected.reasons[0].details["min_period_ms"], 1)
                self.assertEqual(rejected.reasons[0].details["max_period_ms"], 65535)
                self.assertIsNone(rejected.effective)
                self.assertEqual(rejected.degradations, ())

    def test_invalid_channel_and_metadata_are_rejected_without_guessing(self):
        for bad_key in ("", 1):
            with self.subTest(channel=bad_key):
                result = evaluate_demand(
                    Demand(channels={bad_key: 20}),  # type: ignore[dict-item]
                    "uart_low",
                )
                self.assertEqual(result.status, Status.REJECTED)
                self.assertEqual(result.reasons[0].code, "invalid_channel")
                self.assertIsNone(result.effective)
                self.assertEqual(result.degradations, ())

        invalid_metadata = [
            ("vofa_period_ms", 0), ("vofa_period_ms", 65536),
            ("vofa_period_ms", 1.5), ("vofa_period_ms", True),
            ("log_rate_hz", 0), ("log_rate_hz", -1),
            ("log_rate_hz", float("nan")), ("log_rate_hz", float("inf")),
            ("log_rate_hz", True), ("log_rate_hz", "10"),
            ("recording_duration_s", 0), ("recording_duration_s", -5),
            ("recording_duration_s", float("nan")),
            ("recording_duration_s", True),
            ("image_fps", 0), ("image_fps", -1),
            ("image_fps", float("inf")), ("image_fps", "30"),
        ]
        for field, value in invalid_metadata:
            with self.subTest(field=field, value=value):
                result = evaluate_demand(
                    Demand(**{field: value}),  # type: ignore[arg-type]
                    "usb_full",
                )
                self.assertEqual(result.status, Status.REJECTED)
                self.assertIsNone(result.effective)
                self.assertEqual(result.degradations, ())
                self.assertTrue(result.reasons)
                self.assertTrue(all(reason.code == "invalid_metadata"
                                    for reason in result.reasons))
                self.assertEqual(result.reasons[0].details["field"], field)
                # Even an invalid request serializes to strict JSON (non-finite
                # floats are rendered as strings).
                json.dumps(result.to_dict(), ensure_ascii=False, allow_nan=False)

    def test_unparseable_demand_or_feature_is_rejected(self):
        cases = [
            {"bogus": 1},
            {"channels": {"x": 1}, "features": ["not_a_feature"]},
            {"channels": "not-a-mapping"},
            123,
            [],
        ]
        for value in cases:
            with self.subTest(value=value):
                result = evaluate_demand(value, "usb_full")  # type: ignore[arg-type]
                self.assertEqual(result.status, Status.REJECTED)
                self.assertEqual([reason.code for reason in result.reasons],
                                 ["invalid_demand"])
                self.assertIsNone(result.effective)
                self.assertIsNone(result.requested)
                self.assertTrue(result.suggestions)

    def test_invalid_capabilities_and_unknown_preset_are_rejected(self):
        bad_caps = [
            replace(PRESETS["usb_full"], max_samples_per_sec=-1),
            replace(PRESETS["usb_full"], max_samples_per_sec=True),
            replace(PRESETS["usb_full"], max_channels=-1),
            replace(PRESETS["usb_full"], max_channels=1.5),
            replace(PRESETS["usb_full"], max_rate_hz=0),
            replace(PRESETS["usb_full"], max_rate_hz=1.5),
            replace(PRESETS["usb_full"], max_log_rate_hz=0),
            replace(PRESETS["usb_full"], max_vofa_rate_hz=-2),
        ]
        for caps in bad_caps:
            with self.subTest(caps=caps):
                result = evaluate_demand(Demand(), caps)
                self.assertEqual(result.status, Status.REJECTED)
                self.assertIsNone(result.effective)
                self.assertTrue(result.reasons)
                self.assertTrue(all(reason.code == "invalid_capabilities"
                                    for reason in result.reasons))
                self.assertTrue(result.suggestions)

        unknown = evaluate_demand(Demand(), "not_a_preset")
        self.assertEqual(unknown.status, Status.REJECTED)
        self.assertEqual(unknown.reasons[0].code, "invalid_capabilities")
        self.assertIsNone(unknown.effective)
        self.assertIsNone(unknown.transport)

    def test_rate_budget_that_is_infeasible_is_rejected_not_silently_slowed_away(self):
        caps = replace(PRESETS["uart_low"], max_samples_per_sec=0)
        result = evaluate_demand(Demand(channels={"x": 20}), caps)
        self.assertEqual(result.status, Status.REJECTED)
        self.assertIsNone(result.effective)
        self.assertIsNone(result.effective_metrics)
        self.assertEqual(result.degradations, ())
        self.assertEqual(result.dropped_features, ())
        self.assertEqual(set(result.requested.channels), {"x"})
        self.assertEqual([reason.code for reason in result.reasons], ["rate_over_budget"])
        details = result.reasons[0].details
        self.assertFalse(details["feasible"])
        self.assertEqual(details["max_period_ms"], 65535)
        self.assertEqual(details["requested_samples_per_sec"], 50)
        self.assertEqual(details["max_samples_per_sec"], 0)
        self.assertTrue(result.suggestions)
        self.assertEqual(result.requested_metrics.samples_per_sec, 50)
        # With no channels (and no feature) there is nothing to reject.
        self.assertEqual(evaluate_demand(Demand(), caps).status, Status.ACCEPTED)

    def test_evaluation_to_dict_is_strict_json_for_all_three_statuses(self):
        accepted = evaluate_demand(
            Demand(channels={"x": 20}, features={Feature.LOG}), "usb_full",
        )
        degraded = evaluate_demand(
            Demand(
                channels=channel_map(32, 1), features={Feature.IMAGE, Feature.LOG},
                image_fps=30, log_rate_hz=100, vofa_period_ms=5,
            ),
            "uart_low",
        )
        rejected = evaluate_demand(Demand(channels=channel_map(33, 1)), "usb_full")
        self.assertEqual((accepted.status, degraded.status, rejected.status),
                         (Status.ACCEPTED, Status.DEGRADED, Status.REJECTED))
        for result in (accepted, degraded, rejected):
            with self.subTest(status=result.status.value):
                payload = result.to_dict()
                json.dumps(payload, ensure_ascii=False, allow_nan=False)
                self.assertEqual(payload["status"], result.status.value)
                self.assertEqual(payload["requested"]["channels"],
                                 {key: result.requested.channels[key]
                                  for key in sorted(result.requested.channels)})
                self.assertIn("requested_metrics", payload)
                self.assertIn("capability_degraded_reasons", payload)
        self.assertEqual(accepted.to_dict()["effective"], accepted.to_dict()["requested"])
        self.assertIsNone(rejected.to_dict()["effective"])
        self.assertIsNone(rejected.to_dict()["effective_metrics"])
        degraded_payload = degraded.to_dict()
        self.assertEqual(degraded_payload["status"], "degraded")
        self.assertIn("slow_channel", {item["kind"] for item in degraded_payload["degradations"]})
        self.assertIn("rate_over_budget", {item["code"] for item in degraded_payload["reasons"]})


class NegotiationTests(unittest.TestCase):
    def test_unchanged_capabilities_need_no_reevaluation_or_remerge(self):
        demand = Demand(channels={"x": 1})
        result = negotiate("usb_full", "usb_full", demand)
        self.assertEqual(result.direction, ChangeDirection.UNCHANGED)
        self.assertFalse(result.requires_reevaluation)
        self.assertFalse(result.requires_remerge)
        self.assertEqual(result.lost_features, ())
        self.assertEqual(result.gained_features, ())
        self.assertIsNotNone(result.evaluation)
        self.assertEqual(result.evaluation.status, Status.ACCEPTED)
        self.assertFalse(result.requires_confirmation)
        self.assertEqual(result.previous.transport, result.current.transport)
        payload = result.to_dict()
        self.assertEqual(payload["direction"], "unchanged")
        json.dumps(payload, ensure_ascii=False, allow_nan=False)

    def test_usb_to_uart_downgrade_reevaluates_but_never_remerges(self):
        consumers = [
            ConsumerDemand("watch", channel_map(16, 1)),
            ConsumerDemand("plot", {"ch00": 5, "plot_only": 20}, features={Feature.VOFA_WAVE},
                           vofa_period_ms=10),
            ConsumerDemand("recording", {"rec_only": 20}, features={Feature.CONTINUOUS_RECORDING},
                           recording_duration_s=600),
            ConsumerDemand("image", features={Feature.IMAGE}, image_fps=30),
            ConsumerDemand("log", features={Feature.LOG}, log_rate_hz=100),
        ]
        merged = merge_demands(consumers)
        result = negotiate("usb_full", "uart_low", merged)
        self.assertEqual(result.direction, ChangeDirection.DOWNGRADE)
        self.assertEqual(result.previous.transport, Transport.USB_CDC)
        self.assertEqual(result.current.transport, Transport.UART)
        self.assertEqual(result.lost_features,
                         (Feature.CONTINUOUS_RECORDING, Feature.IMAGE))
        self.assertEqual(result.gained_features, ())
        self.assertTrue(result.requires_reevaluation)
        self.assertFalse(result.requires_remerge)
        self.assertTrue(result.requires_confirmation)
        self.assertIsNotNone(result.evaluation)
        self.assertIs(result.evaluation.requested, merged)
        self.assertEqual(result.evaluation.status, Status.DEGRADED)
        self.assertEqual(result.evaluation.transport, Transport.UART)
        # The merged request is the same object: capability change did not merge.
        self.assertEqual(merged.channels["ch00"], 1)
        self.assertEqual(merged.channels["plot_only"], 20)
        self.assertEqual(merged.channels["rec_only"], 20)
        self.assertIn(Feature.CONTINUOUS_RECORDING, result.evaluation.requested.features)
        self.assertNotIn(Feature.CONTINUOUS_RECORDING, result.evaluation.effective.features)
        self.assertNotIn(Feature.IMAGE, result.evaluation.effective.features)
        self.assertEqual(len(result.evaluation.effective.channels), len(merged.channels))
        self.assertEqual(result.evaluation.effective.recording_duration_s,
                         SHORT_RECORDING_SECONDS)
        payload = result.to_dict()
        self.assertEqual(payload["direction"], "downgrade")
        self.assertEqual(payload["transport_from"], "usb_cdc")
        self.assertEqual(payload["transport_to"], "uart")
        self.assertFalse(payload["requires_remerge"])
        self.assertTrue(payload["requires_confirmation"])
        json.dumps(payload, ensure_ascii=False, allow_nan=False)

    def test_uart_low_to_mid_and_uart_to_spi_are_upgrades(self):
        mid = negotiate("uart_low", "uart_mid")
        self.assertEqual(mid.direction, ChangeDirection.UPGRADE)
        self.assertEqual(mid.lost_features, ())
        self.assertEqual(mid.gained_features, ())
        self.assertTrue(mid.requires_reevaluation)
        self.assertFalse(mid.requires_remerge)
        self.assertIsNone(mid.evaluation)
        self.assertFalse(mid.requires_confirmation)

        # 32 ch at 20 ms fits UART low (1600) and UART mid (6400).
        light = Demand(channels=channel_map(32, 20))
        accepted = negotiate("uart_low", "uart_mid", light)
        self.assertEqual(accepted.direction, ChangeDirection.UPGRADE)
        self.assertEqual(accepted.evaluation.status, Status.ACCEPTED)
        self.assertFalse(accepted.requires_confirmation)

        long_record = Demand(
            channels={"a": 20, "b": 20},
            features={Feature.CONTINUOUS_RECORDING, Feature.LOG},
            recording_duration_s=None,
        )
        before = evaluate_demand(long_record, "uart_low")
        self.assertEqual(before.status, Status.DEGRADED)
        upgrade = negotiate("uart_low", "spi_high", long_record)
        self.assertEqual(upgrade.direction, ChangeDirection.UPGRADE)
        self.assertEqual(upgrade.lost_features, ())
        self.assertEqual(upgrade.gained_features, (Feature.CONTINUOUS_RECORDING,))
        self.assertEqual(upgrade.previous.transport, Transport.UART)
        self.assertEqual(upgrade.current.transport, Transport.SPI)
        self.assertTrue(upgrade.requires_reevaluation)
        self.assertFalse(upgrade.requires_remerge)
        self.assertEqual(upgrade.evaluation.status, Status.ACCEPTED)
        self.assertFalse(upgrade.requires_confirmation)
        self.assertIn(Feature.CONTINUOUS_RECORDING, upgrade.evaluation.effective.features)

    def test_usb_to_spi_is_mixed_and_image_demand_degrades(self):
        demand = Demand(
            channels=channel_map(48, 1), features={Feature.IMAGE, Feature.LOG},
            image_fps=30, log_rate_hz=100,
        )
        result = negotiate("usb_full", "spi_high", demand)
        self.assertEqual(result.direction, ChangeDirection.MIXED)
        self.assertEqual(result.lost_features, (Feature.IMAGE,))
        self.assertEqual(result.gained_features, ())
        self.assertTrue(result.requires_reevaluation)
        self.assertFalse(result.requires_remerge)
        self.assertTrue(result.requires_confirmation)
        self.assertEqual(result.evaluation.status, Status.DEGRADED)
        self.assertEqual(result.evaluation.effective.channels, demand.channels)
        self.assertEqual(result.evaluation.effective_metrics.samples_per_sec, 48_000)
        self.assertEqual(result.evaluation.dropped_features, (Feature.IMAGE,))
        # USB itself cannot take 48 channels: this is a real mixed trade-off.
        self.assertEqual(
            evaluate_demand(demand, "usb_full").status, Status.REJECTED,
        )

    def test_negotiation_without_demand_has_no_evaluation(self):
        result = negotiate("uart_mid", "usb_full")
        self.assertEqual(result.direction, ChangeDirection.UPGRADE)
        self.assertIsNone(result.evaluation)
        self.assertFalse(result.requires_confirmation)
        self.assertTrue(result.requires_reevaluation)
        self.assertFalse(result.requires_remerge)
        self.assertEqual(result.gained_features,
                         (Feature.CONTINUOUS_RECORDING, Feature.IMAGE))


class IntersectionTests(unittest.TestCase):
    def test_intersection_takes_tightest_budgets_and_feature_subset(self):
        firmware = Capabilities(
            transport=Transport.UART,
            max_samples_per_sec=3_200,
            max_channels=16,
            max_rate_hz=100,
            features=frozenset({
                Feature.LOG, Feature.PARAM_FLASH,
                Feature.BUSINESS_COMMANDS, Feature.VOFA_WAVE,
            }),
            degraded_reasons=("log_dir_missing",),
            max_log_rate_hz=10,
            max_vofa_rate_hz=100,
            advisory=False,
        )
        gateway = replace(
            PRESETS["uart_mid"],
            max_channels=8,
            features=frozenset({
                Feature.LOG, Feature.BUSINESS_COMMANDS, Feature.MCP_WRITE,
            }),
            max_vofa_rate_hz=25,
        )
        effective = intersect_capabilities("uart_mid", firmware, gateway)
        self.assertEqual(effective.transport, Transport.UART)
        self.assertEqual(effective.max_samples_per_sec, 3_200)
        self.assertEqual(effective.max_channels, 8)
        self.assertEqual(effective.max_rate_hz, 100)
        self.assertEqual(effective.features,
                         frozenset({Feature.LOG, Feature.BUSINESS_COMMANDS}))
        self.assertEqual(effective.max_log_rate_hz, 10)
        self.assertEqual(effective.max_vofa_rate_hz, 25)
        self.assertTrue(effective.advisory)
        self.assertEqual(
            effective.degraded_reasons,
            ("image_disabled", "continuous_recording_disabled",
             "vofa_high_rate_limited", "log_flood_limited", "log_dir_missing"),
        )
        # The intersection really feeds evaluation: 100 Hz max -> 10 ms floor,
        # LOG cap 10 Hz -> 15 Hz request is throttled.
        result = evaluate_demand(
            Demand(channels={"a": 10, "b": 10}, features={Feature.LOG}, log_rate_hz=15),
            effective,
        )
        self.assertEqual(result.status, Status.DEGRADED)
        self.assertEqual(result.effective.log_rate_hz, 10.0)
        self.assertEqual(result.effective.channels, {"a": 10, "b": 10})
        self.assertEqual([reason.code for reason in result.reasons], ["log_flood_limited"])

    def test_intersection_requires_layers_and_matching_transports(self):
        self.assertEqual(intersect_capabilities("uart_mid"), PRESETS["uart_mid"])
        with self.assertRaises(ValueError):
            intersect_capabilities()
        with self.assertRaises(ValueError):
            intersect_capabilities("usb_full", "uart_low")
        with self.assertRaises(ValueError):
            intersect_capabilities(replace(PRESETS["usb_full"], max_channels=-1))
        measured = replace(PRESETS["usb_full"], advisory=False)
        self.assertFalse(intersect_capabilities(measured).advisory)
        self.assertTrue(intersect_capabilities(measured, "usb_full").advisory)


class InvariantTests(unittest.TestCase):
    def test_no_silent_channel_feature_or_metadata_change_across_matrix(self):
        no_optional = Capabilities(
            transport=Transport.UART,
            max_samples_per_sec=32_000,
            max_channels=32,
            max_rate_hz=1_000,
            features=frozenset({
                Feature.BUSINESS_COMMANDS, Feature.MCP_WRITE, Feature.PARAM_FLASH,
            }),
        )
        missing_critical = replace(
            PRESETS["uart_low"],
            features=frozenset({Feature.BUSINESS_COMMANDS, Feature.LOG}),
        )
        scenarios = [
            ("usb-full", "usb_full", Demand(
                channels=channel_map(32, 1), features=all_features(), image_fps=30,
                vofa_period_ms=1, recording_duration_s=3600, log_rate_hz=100,
            )),
            ("uart-low-over", "uart_low", Demand(
                channels=channel_map(32, 1), features=all_features(), image_fps=30,
                vofa_period_ms=5, recording_duration_s=300, log_rate_hz=100,
            )),
            ("uart-mid-clamp", "uart_mid", Demand(channels={"a": 4, "b": 5})),
            ("spi-image", "spi_high", Demand(
                channels=channel_map(48, 1), features={Feature.IMAGE, Feature.LOG},
                image_fps=30, log_rate_hz=100,
            )),
            ("no-optional", no_optional, Demand(
                channels={"x": 20}, features=all_features(), image_fps=30,
                vofa_period_ms=5, recording_duration_s=600, log_rate_hz=100,
            )),
            ("empty", "uart_low", Demand()),
            ("feature-only", "uart_low", Demand(features={Feature.IMAGE})),
            ("critical-reject", missing_critical, Demand(
                channels={"x": 20}, features={Feature.MCP_WRITE},
            )),
            ("capacity-reject", "usb_full", Demand(channels=channel_map(33, 1))),
            ("rate-reject", replace(PRESETS["uart_low"], max_samples_per_sec=0),
             Demand(channels={"x": 20})),
        ]
        for name, caps, demand in scenarios:
            with self.subTest(scenario=name):
                caps = get_capabilities(caps)
                result = evaluate_demand(demand, caps)
                json.dumps(result.to_dict(), ensure_ascii=False, allow_nan=False)
                self.assertIs(result.requested, demand)
                if result.status is Status.REJECTED:
                    self.assertIsNone(result.effective)
                    self.assertIsNone(result.effective_metrics)
                    self.assertEqual(result.degradations, ())
                    self.assertEqual(result.dropped_features, ())
                    self.assertTrue(result.reasons)
                    self.assertTrue(result.suggestions)
                    continue

                effective = result.effective
                self.assertIsNotNone(effective)
                self.assertEqual(set(effective.channels), set(demand.channels))
                self.assertEqual(set(effective.provenance), set(demand.provenance))
                self.assertIsNotNone(result.effective_metrics)
                if result.status is Status.ACCEPTED:
                    self.assertEqual(effective, demand)
                    self.assertEqual(result.degradations, ())
                    self.assertEqual(result.reasons, ())
                    self.assertEqual(result.dropped_features, ())
                    self.assertEqual(result.requested_metrics, result.effective_metrics)
                    continue

                self.assertIs(result.status, Status.DEGRADED)
                self.assertTrue(result.degradations)
                self.assertTrue(result.reasons)
                self.assertTrue(result.suggestions)
                # Every missing requested feature has a drop_feature entry.
                drop_targets = {
                    change.target for change in result.degradations
                    if change.kind == "drop_feature"
                }
                self.assertEqual(drop_targets,
                                 {feature.value for feature in result.dropped_features})
                for feature in result.dropped_features:
                    self.assertIn(feature, demand.features)
                    self.assertNotIn(feature, effective.features)
                    self.assertNotIn(feature, caps.features)
                self.assertEqual(effective.features,
                                 demand.features - set(result.dropped_features))
                # Every period change is an explicit slow_channel entry, and
                # every slow_channel entry corresponds to a real change.
                slow = {
                    change.target: (change.before, change.after)
                    for change in result.degradations if change.kind == "slow_channel"
                }
                self.assertEqual(
                    len(slow), len([c for c in result.degradations if c.kind == "slow_channel"]),
                )
                for key in demand.channels:
                    if demand.channels[key] != effective.channels[key]:
                        self.assertIn(key, slow)
                        self.assertEqual(slow[key],
                                         (demand.channels[key], effective.channels[key]))
                    else:
                        self.assertNotIn(key, slow)
                # Metadata changes must be attributable to a listed degradation
                # or to dropping the corresponding feature.
                if demand.recording_duration_s != effective.recording_duration_s:
                    self.assertTrue(any(
                        change.kind == "shorten_recording"
                        and change.target == "recording_duration_s"
                        and change.before == demand.recording_duration_s
                        and change.after == effective.recording_duration_s
                        for change in result.degradations
                    ))
                if demand.vofa_period_ms != effective.vofa_period_ms:
                    self.assertTrue(
                        Feature.VOFA_WAVE in result.dropped_features
                        or any(change.kind == "throttle_vofa"
                               for change in result.degradations)
                    )
                if demand.log_rate_hz != effective.log_rate_hz:
                    self.assertTrue(
                        Feature.LOG in result.dropped_features
                        or any(change.kind == "throttle_log"
                               for change in result.degradations)
                    )
                if demand.image_fps != effective.image_fps:
                    self.assertIn(Feature.IMAGE, result.dropped_features)
                # Effective metrics agree with the effective channel map.
                self.assertEqual(result.effective_metrics.channels, len(effective.channels))
                self.assertEqual(result.effective_metrics, evaluate_demand(
                    effective, caps,
                ).requested_metrics)


if __name__ == "__main__":
    unittest.main()
