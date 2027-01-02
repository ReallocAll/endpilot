"""Ordinary direction handoffs leave bounded time for their release."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot._movement_intent import ControlIntent, FrameIntent
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block
from endpilot._route_action import NavigationRun
from endpilot._route_input import _ordinary_release_seconds
from endpilot._route_motion import _WalkInterrupted
from endpilot._route_state import CONTROL_RELEASE
import test_navigation_input_receipts as receipts
from test_navigation_route_authority import observe_speed


class NavigationReleaseReserve(IsolatedAsyncioTestCase):
    fixture = receipts.NavigationInputReceipts.fixture

    async def test_walk_on_local_contact_reserves_release_after_a_settled_hop(self):
        for seconds, delayed in ((.23, False), (.32, False), (.32, True), (2., False)):
            with self.subTest(seconds=seconds, delayed=delayed):
                actor, blocks, bot, _ = self.fixture()
                b = bot.protocol.binding
                packets, landed = [], []
                original = NavigationRun._start

                async def send(packet, before_send=None):
                    before_send()
                    packets.append(packet)

                def event(record):
                    if record.kind == "transition_completed":
                        landed.append(len(packets))

                def start(run):
                    original(run)

                    def now():
                        if not landed:
                            return run.budget.deadline - 5
                        elapsed = (len(packets) - landed[0]) * (.4 if delayed else .05)
                        return run.budget.deadline - seconds + elapsed

                    run.budget.loop = SimpleNamespace(time=now)

                # The most recent correction is still airborne as we settle,
                # climb a dry step, then walk across the new floor.
                actor._send_typed_input = send
                actor._tick = 7
                actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                    tick=6, on_ground=False, pos=b.Vec3(x=.5, y=68.48, z=.5),
                    pos_delta=b.Vec3(x=0., y=-.4475, z=0.))))
                for _ in range(12):
                    await actor._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True)))
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(1, 6):
                    for z in range(-2, 3):
                        put_block(blocks, (x, 66, z, 0), stone)
                rules = replace(RULES, vertical_radius=1, prefer_feasible_ordinary=True)
                with patch.object(NavigationRun, "_start", start):
                    result = await bot.navigate(FootGoal((2, 67, 0)), rules=rules, ticks=60, timeout=5, on_event=event)
                self.assertIs(actor.state.on_ground, False)
                self.assertEqual(result.status, "reached" if seconds == 2. else "budget", result)
                self.assertEqual(result.input_release_unconfirmed, delayed)
                self.assertEqual(result.cleanup_ticks_charged, int(delayed))
                self.assertEqual(len(landed), 1)
                walk = list(map(receipts.directional, packets[landed[0]:]))
                if seconds == .23:
                    self.assertEqual(walk, [])
                    self.assertEqual(actor.state.velocity, (0., 0., 0.))
                elif seconds == .32:
                    self.assertEqual(walk, [True, False] if delayed else [True, False, False])
                    self.assertEqual(result.release_frames_handed_off, 1 if delayed else 2)

    async def test_first_snow_stride_checks_time_again_at_handoff(self):
        for ground, late in ((True, True), (None, True), (None, False)):
            with self.subTest(ground=ground, late=late):
                actor, blocks = RegionNativeModel().fixture(2259)
                actor._reports.observed_ground = ground
                bot = Client("Snow", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                snow = _hashes_for_name("minecraft:snow_layer", protocol=2259)[2]
                put_block(blocks, (1, 66, 0, 0), snow)
                original = NavigationRun._start
                packets = []
                left = 3.

                def start(run):
                    original(run)
                    run.budget.loop = SimpleNamespace(time=lambda: run.budget.deadline - left)

                async def send(packet, before_send=None):
                    nonlocal left
                    if late and receipts.directional(packet):
                        left = .08
                    before_send()
                    packets.append(packet)
                    left -= .05

                actor._send_typed_input = send
                with patch.object(NavigationRun, "_start", start):
                    result = await bot.navigate(FootGoal((1, 66, 0)), rules=RULES, ticks=60, timeout=5)
                self.assertEqual(result.status, "budget" if late else "reached", result)
                self.assertEqual(any(map(receipts.directional, packets)), not late)
                self.assertFalse(result.input_release_unconfirmed)

    async def test_sprint_leaves_room_for_neutral_inputs_at_link_handoff(self):
        cases = ((2259, "steady"), (2225, "queued"), (2259, "short"),
                 (2259, "entered"), (2259, "changed"), (2225, "three_ticks"))
        for protocol, case in cases:
            with self.subTest(protocol=protocol, case=case):
                actor, blocks = RegionNativeModel().fixture(protocol)
                bot = Client("Sprint", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._navigation_hunger = lambda: 20
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
                packets = []
                original = NavigationRun._start
                left = .13 if case == "short" else .6
                ticks = 3 if case == "three_ticks" else 120

                def start(run):
                    original(run)
                    run.budget.loop = SimpleNamespace(time=lambda: run.budget.deadline - left)

                async def send(packet, before_send=None):
                    nonlocal left
                    if len(packets) == 1 and receipts.directional(packet):
                        if case == "queued":
                            left = .19
                        elif case == "changed":
                            # The same speed without the stock sprint modifier
                            # cannot authorize the queued direction.
                            observe_speed(bot, actor, packets[0].client_tick, True, vanilla=False)
                    before_send()
                    packets.append(packet)
                    left -= .05
                    if flags.START_SPRINTING in packet.input_data:
                        if case == "entered":
                            left = -.01
                        asyncio.get_running_loop().call_soon(observe_speed, bot, actor, packet.client_tick, True)
                    if flags.STOP_SPRINTING in packet.input_data:
                        asyncio.get_running_loop().call_soon(observe_speed, bot, actor, packet.client_tick, False)

                actor._send_typed_input = send
                with patch.object(NavigationRun, "_start", start):
                    result = await bot.navigate(FootGoal((8, 66, 0)), ticks=ticks, timeout=10,
                                                rules=replace(RULES, allow_sprinting=True))
                self.assertEqual(result.status, "unknown" if case == "changed" else "budget", result)
                self.assertEqual(result.input_release_unconfirmed, case == "entered", result)
                if case == "short":
                    self.assertEqual(packets, [])
                    continue
                self.assertIn(flags.START_SPRINTING, packets[0].input_data)
                if case == "entered":
                    self.assertEqual(result.reason, "input_release_unconfirmed")
                    continue
                self.assertIn(flags.STOP_SPRINTING, packets[-2].input_data)
                self.assertFalse(any(map(receipts.directional, packets[-2:])))
                self.assertEqual(result.release_frames_handed_off, 2)
                self.assertEqual(result.cleanup_ticks_charged, 0)
                self.assertGreater(left, 0)
                if case in ("queued", "changed", "three_ticks"):
                    self.assertEqual(result.frames, 1)

    async def test_ice_walk_brakes_before_the_wall_clock_expires(self):
        for overrun in (False, True):
            with self.subTest(overrun=overrun):
                actor, blocks, bot, rules = self.fixture()
                ice, = _hashes_for_name("minecraft:ice", protocol=2259)
                for x in range(6):
                    put_block(blocks, (x, 65, 0, 0), ice)
                packets = []
                original = NavigationRun._start

                def start(run):
                    original(run)
                    # Plenty of ticks, but only twelve more 20 Hz slots.
                    # A delayed first write can also consume all of them.
                    def now():
                        elapsed = .7 if overrun and packets else .05 * len(packets)
                        return run.budget.deadline - .6 + elapsed

                    run.budget.loop = SimpleNamespace(time=now)

                async def send(packet, before_send=None):
                    before_send()
                    packets.append(packet)

                actor._send_typed_input = send
                with patch.object(NavigationRun, "_start", start):
                    result = await bot.navigate(FootGoal((5, 66, 0)), ticks=120, timeout=10,
                                                rules=replace(rules, preserve_ordinary_route=True))
                self.assertEqual(result.status, "budget", result)
                self.assertEqual(result.input_release_unconfirmed, overrun, result)
                if overrun:
                    self.assertEqual(result.reason, "input_release_unconfirmed")
                    continue
                braking = [i for i, p in enumerate(packets) if p.move.y < -.5]
                self.assertTrue(braking)
                self.assertFalse(any(p.move.y > .01 for p in packets[braking[0]:]))
                self.assertEqual(result.release_frames_handed_off, 2)
                self.assertTrue(all(not receipts.directional(p) for p in packets[-2:]))
                self.assertEqual(actor.state.velocity, (0, 0, 0))
                self.assertLessEqual(result.charged_ticks, 12)
                self.assertEqual(result.cleanup_ticks_charged, 0)

    async def test_real_route_admission_reserves_coast_and_allows_first_input(self):
        actor, _, bot, rules = self.fixture()
        runs, checks = [], []
        original = NavigationRun._start

        def start(run):
            original(run)
            runs.append(run)

        def guard(route):
            if route.phase != "adopted":
                return True
            if checks:
                return False
            run = runs[-1]
            budget = run.budget
            old_loop, old_deadline = budget.loop, budget.deadline
            old_velocity = actor._motion.velocity
            budget.loop, budget.deadline = SimpleNamespace(time=lambda: 99.8), 100.
            budget.input_frames_handed_off = budget.movement_frames_handed_off = 1
            run.retain_release(CONTROL_RELEASE)
            actor._motion.velocity = (.1, 0., 0.)
            submission = run._account_frame(None, True, business=True)
            try:
                try:
                    submission.check(1)
                    blocked = False
                except _WalkInterrupted as error:
                    blocked = error.result.status == "budget"
                budget.loop = SimpleNamespace(time=lambda: 99.5)
                submission.check(1)
                enough_time = True
                budget.loop = SimpleNamespace(time=lambda: 99.8)
                budget.input_frames_handed_off = budget.movement_frames_handed_off = 0
                submission.check(1)
                first_input = True
                checks.append((blocked, enough_time, first_input))
            finally:
                budget.loop, budget.deadline = old_loop, old_deadline
                budget.input_frames_handed_off = budget.movement_frames_handed_off = 0
                actor._motion.velocity = old_velocity
                run.controls.acknowledge_release()
            return False

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        with patch.object(NavigationRun, "_start", start), patch.object(actor, "_send_typed_input", side_effect=send):
            await bot.navigate(FootGoal((3, 66, 0)), rules=rules, ticks=100, timeout=5, route_guard=guard)
        self.assertEqual(checks, [(True, True, True)])
        self.assertLess(_ordinary_release_seconds(.01), _ordinary_release_seconds(.2))
        self.assertEqual(_ordinary_release_seconds(0), .1)
        self.assertLessEqual(_ordinary_release_seconds(100), .4)

    async def test_walk_after_rise_keeps_enough_ticks_to_coast(self):
        for ticks, status in ((28, "budget"), (40, "budget"), (80, "reached")):
            with self.subTest(ticks=ticks):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Rise", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(3, 10):
                    for z in range(-4, 5):
                        put_block(blocks, (x, 66, z, 0), stone)
                inputs = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    inputs.append(bool(packet.move.x or packet.move.y))

                actor._send_typed_input = send
                rules = replace(RULES, vertical_radius=1, preserve_ordinary_route=False)
                result = await bot.navigate(FootGoal((8, 67, 0)), rules=rules, ticks=ticks, timeout=10)
                self.assertEqual(result.status, status)
                self.assertEqual(actor.state.feet_position[1], 67)
                self.assertEqual(actor.state.velocity, (0, 0, 0))
                self.assertFalse(result.input_release_unconfirmed)
                self.assertLessEqual(result.charged_ticks, ticks)
                self.assertEqual(result.cleanup_ticks_charged, 0)
                self.assertEqual(inputs[-2:], [False, False])
