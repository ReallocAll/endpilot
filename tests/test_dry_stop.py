"""Drive the public dry action with a bounded compiler and a controlled link."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot._navigation_motion import DryFrame
from endpilot._navigation_owned_session import OwnedDrySession
from endpilot._navigation_program import DryProgram, Leg
from endpilot.movement import Movement


class Program(DryProgram):
    def compile(self, plan, goal, ticks):
        self.limit = ticks
        forward = DryFrame((0., 0.), (0., 2., .1), (0., 0., .1), 1.)
        rest = DryFrame((0., 0.), (0., 2., .2), (0., 0., 0.), 0.)
        yield Leg((forward, rest))
        yield Leg((forward,) * 5 + (rest,))


class Session(OwnedDrySession):
    def __init__(self, bot, boundary):
        self.protocol = bot.protocol
        self.terrain = SimpleNamespace(protocol=self.protocol, result=lambda: None, retire=lambda: None)
        self._reason = self._plan_failure = self._writing = self._placement = None
        self._retired = self._used = False
        self._last_clock_tick = 0
        self._unsubscribe = []
        self._changed, self._invalidated, self._action_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.program = Program(None, self.terrain, self._current)
        self.movement = Movement(SimpleNamespace(protocol=self.protocol), 1)
        self.movement._tick = 1
        self.movement._last_input_ns = 0
        self.movement._send_typed_input = self.send
        self.boundary = boundary

    def _current(self):
        return self._reason is None

    def _opening_plan(self, goal):
        return None

    async def _wait_boundary(self):
        if self.boundary == "before":
            await self.stop(wait=False)
            raise PermissionError

    async def _wait_input_slot(self, *args, **kwargs):
        return self.program.sent + 1, 0, 0

    async def send(self, packet, *, before_send):
        if self.boundary == "reject":
            raise PermissionError("rejected")
        self._writing.entered = True
        before_send()
        direction = bool(packet.move.y)
        if self.boundary == "disconnect" and not direction:
            raise ConnectionError
        if self.boundary == "cancel":
            raise asyncio.CancelledError
        if self.boundary == "timeout":
            raise TimeoutError
        if self.boundary == "budget":
            return
        if direction == (self.boundary in ("moving", "uncertain")):
            await self.stop(wait=False)
            if self.boundary == "uncertain":
                raise ConnectionError


class DryStop(IsolatedAsyncioTestCase):
    async def run_action(self, boundary):
        bot = Client("DryStop", protocol=2225)
        session = Session(bot, boundary)
        bot._live.owned_dry_session = session
        return await bot.navigate(FootGoal((0, 1, 1)), ticks=6, timeout=2)

    async def test_stop_uses_only_this_actions_handoffs(self):
        old = await self.run_action("moving")
        self.assertEqual((old.frames, old.charged_ticks), (1, 1))
        self.assertTrue(old.input_release_unconfirmed)
        for boundary, charged in (("before", 0), ("neutral", 2)):
            result = await self.run_action(boundary)
            self.assertEqual(result.charged_ticks, charged)
            self.assertTrue(result.stop_confirmed)
            self.assertFalse(result.arrived)
        self.assertFalse(old.stop_confirmed)
        rejected = await self.run_action("reject")
        self.assertEqual(rejected.charged_ticks, 0)
        self.assertFalse(rejected.input_release_unconfirmed)
        self.assertTrue(rejected.input_attempted)
        exhausted = await self.run_action("budget")
        self.assertEqual((exhausted.reason, exhausted.charged_ticks), ("input_budget", 2))
        self.assertFalse(exhausted.input_release_unconfirmed)
        self.assertFalse(exhausted.stop_confirmed)

    async def test_unknown_direction_or_tail_never_proves_release(self):
        for boundary, completed in (("uncertain", 0), ("disconnect", 1), ("timeout", 0)):
            result = await self.run_action(boundary)
            self.assertEqual((result.frames, result.charged_ticks), (completed, completed + 1))
            self.assertFalse(result.stop_confirmed)
            self.assertTrue(result.input_release_unconfirmed)
        with self.assertRaises(asyncio.CancelledError) as caught:
            await self.run_action("cancel")
        self.assertTrue(caught.exception.navigation_result.input_release_unconfirmed)
