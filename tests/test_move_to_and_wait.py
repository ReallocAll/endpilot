"""Direct feet steering and independent server observations."""
import asyncio
import math
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client
from native_ground import RegionNativeModel


class DirectFeet(IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor, blocks = RegionNativeModel().fixture()
        self.client = Client("Walker", protocol=2259)
        self.client._live.movement, self.client._live.blocks = self.actor, blocks
        self.sent = asyncio.Event()

        async def wire(packet, before_send=None):
            if before_send:
                before_send()
            self.sent.set()

        self.enterContext(patch.object(self.actor, "_send_typed_input", wire))

    async def test_direct_walk_stops_without_changing_server_position(self):
        client = self.client
        initial = client.position
        target = (1.5, 66., .5)
        await client.move_to(target)
        self.assertFalse(self.sent.is_set())
        self.assertEqual(client.feet_position, client.movement_state.feet_position)
        self.assertAlmostEqual(initial[1] - client.feet_position[1], 1.62)
        feet = await client.move_to_and_wait(target, tolerance=.03, timeout=2)
        self.assertLessEqual(math.dist(feet, target), .03)
        self.assertEqual(feet, client.feet_position)
        self.assertFalse(client.movement_state.moving)
        self.assertEqual(initial, client.last_server_position)
        self.assertEqual(client.find_blocks("air", radius=0).center, (1, 66, 0))
        self.assertEqual(client.find_block("air", center=initial, radius=0).center, (0, 67, 0))

    async def test_server_requires_new_matching_report(self):
        client = self.client
        task = asyncio.create_task(client.move_to_and_wait(client.feet_position, arrival="server", timeout=2))
        await asyncio.wait_for(self.sent.wait(), 1)
        self.assertFalse(task.done())
        self.actor._positions.observe(client.position, "MovePlayer")
        self.assertEqual(await task, client.feet_position)

    async def test_expiry_and_cancellation_release_steering(self):
        client = self.client
        with self.assertRaises(TimeoutError):
            await client.move_to_and_wait(client.feet_position, arrival="server", timeout=.08)
        self.sent.clear()
        task = asyncio.create_task(client.move_to_and_wait((5.5, 66., .5)))
        await asyncio.wait_for(self.sent.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.actor._move_target)
        self.assertIsNone(self.actor._active_done)
        self.assertFalse(any(self.actor.manual_move_vector or ()))
