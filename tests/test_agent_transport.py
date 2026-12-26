"""Agent v2 sampling plan transitions with a controllable, no-I/O peer."""

import asyncio
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))

from smartcar_debug import agent_protocol as wire
from smartcar_debug.agent_transport import Rejected
from smartcar_debug.index import Variable
from smartcar_debug.serial_device import SerialTransport, resolve_port


def field(number):
    key = f"{number:032x}"
    return Variable(key, f"var{number}", "test.c", "", "global", 1, 0x20000000 + 4 * number,
                    4, "unsigned", "uint32_t", ".data", True, True)


def plan(*periods):
    return {field(i).key: (field(i), period) for i, period in enumerate(periods, 1) if period}


class SamplingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []

    async def asyncSetUp(self):
        self.agent = SerialTransport("unused", 115200)
        self.agent.online = True
        self.agent.max_groups = 4
        self.agent.slots = 32
        self.agent.command = AsyncMock(side_effect=lambda command, data: self.sent.append((command, data)))
        self.addAsyncCleanup(self.agent.close)

    def sample(self, slot, generation, seq, *values):
        payload = wire.GROUP_SAMPLE.pack(slot, generation, seq, 1234)
        self.agent._group_sample(payload + struct.pack(f"<{len(values)}I", *values))

    async def test_only_changed_period_group_is_sent_and_old_samples_are_ignored(self):
        a = self.agent
        await a.configure(plan(10, 20, 30, 40))
        stable, old = a.active[0], a.active[1]
        self.sample(0, stable.generation, 4, 10)
        self.sample(1, old.generation, 7, 20)
        self.sent.clear()
        await a.configure(plan(10, 25, 30, 40))
        self.assertEqual([(cmd, data[0]) for cmd, data in self.sent], [(wire.CMD_GROUP_SET, 1)])
        self.assertIs(stable, a.active[0])
        self.assertNotEqual(old.generation, a.active[1].generation)
        self.sample(1, old.generation, 8, 99)
        self.sample(1, a.active[1].generation, 1, 25)
        self.sample(0, stable.generation, 4, 999)  # Duplicate from the unchanged group.
        self.sample(0, stable.generation, 6, 11)
        self.assertEqual([r[3] for r in a.samples()], [10, 25, 11])
        self.assertEqual(a.counters["sample_gaps"], 1)
        await a.configure(dict(reversed(list(a.current.items()))))
        self.assertEqual(len(self.sent), 1)

    async def test_rejection_after_partial_change_restores_original_plan(self):
        a = self.agent
        await a.configure(plan(10, 20, 30))
        stable = a.active[2]
        published = a.generation
        self.sent.clear()
        fail_once = True

        async def send(command, data):
            nonlocal fail_once
            self.sent.append((command, data))
            if command == wire.CMD_GROUP_SET and fail_once:
                fail_once = False
                raise Rejected(command, wire.STATUS_SUB_FULL)

        a.command.side_effect = send
        with self.assertRaises(Rejected):
            await a.configure(plan(15, 15, 30))
        self.assertTrue(a.online)
        self.assertIs(a.active[2], stable)
        self.assertEqual(a.generation, published)
        self.assertNotEqual(a.active[0].generation, published)
        self.assertEqual(a.current, plan(10, 20, 30))
        self.assertEqual({g.period for g in a.active.values()}, {10, 20, 30})
        self.assertTrue(all(data[0] != 2 for _, data in self.sent))
        self.assertEqual([cmd for cmd, _ in self.sent[:2]], [wire.CMD_GROUP_CLEAR] * 2)

    async def test_group_ids_are_reused_safely_when_a_period_is_removed(self):
        a = self.agent
        await a.configure(plan(1, 2, 3, 4))
        unchanged = a.active[3]
        await a.configure(plan(1, None, 3, 4))
        self.assertNotIn(1, a.active)
        await a.configure(plan(1, None, 3, 4, 5))
        self.assertEqual(a.active[1].period, 5)
        self.assertIs(a.active[3], unchanged)
        await a.configure({})
        self.assertFalse(a.active)
        self.assertFalse(a.samples())

    async def test_unknown_command_result_closes_session_without_replay(self):
        for error in (TimeoutError(), asyncio.CancelledError()):
            self.agent.online = True
            self.agent.command.reset_mock()
            self.agent.command.side_effect = error
            with self.assertRaises(type(error)):
                await self.agent.configure(plan(10))
            self.assertFalse(self.agent.online)
            self.agent.command.assert_awaited_once()
            self.assertFalse(self.agent.current)

    async def test_link_loss_during_send_leaves_no_pending_exception(self):
        agent = SerialTransport("no-hardware", 115200)
        self.addAsyncCleanup(agent.close)
        agent.online = True
        captured = []

        async def failed_send(data, *, deadline=None):
            captured.append(next(iter(agent.pending.values()))[-1])
            agent._lost()
            raise ConnectionError("short write")

        agent._send = failed_send
        with self.assertRaisesRegex(ConnectionError, "short write"):
            await agent.command(wire.CMD_PING)
        self.assertFalse(agent.pending)
        self.assertTrue(captured[0].done())
        self.assertFalse(captured[0]._log_traceback)

    async def test_invalid_plans_do_not_reset_a_live_group(self):
        a = self.agent
        await a.configure(plan(10))
        for invalid in (plan(1, 2, 3, 4, 5), plan(0x10000), plan(*([10] * 33))):
            with self.assertRaises(ValueError):
                await a.configure(invalid)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(a.current, plan(10))


class SerialSelectionTests(unittest.TestCase):
    def test_ambiguous_and_unknown_host_port_rejected(self):
        entry = dict(port="COM1", stable_id="a", name="test")
        self.assertIs(resolve_port([entry], "a", "COM1"), entry)
        for entries in ([], [entry, entry], [dict(entry, port="COM2")], [dict(entry, stable_id="b")]):
            with self.assertRaises(ValueError):
                resolve_port(entries, "a", "COM1")

    def test_fixed_path_cannot_select_a_file_or_a_non_tty_device(self):
        for path in (__file__, "/dev/null", "/dev/mem", "/dev/zero", "/dev/tty", "/dev/console"):
            with self.assertRaises(ValueError):
                resolve_port([], None, path, configured=True)


if __name__ == "__main__":
    unittest.main()
