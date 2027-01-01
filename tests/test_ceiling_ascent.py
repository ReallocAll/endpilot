"""A low level roof needs a clipped jump, including on the first live frame."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class CeilingAscent(IsolatedAsyncioTestCase):
    goal = FootGoal((1, 67, 0))
    rules = replace(RULES, search_radius=2, vertical_radius=2)

    def put(self, x, y, name="stone", *, layer=0, z=0):
        value = _hashes_for_name("minecraft:" + name, protocol=2259)[0]
        put_block(self.blocks, (x, y, z, layer), value)

    def prepare(self):
        self.actor, self.blocks = RegionNativeModel().fixture()
        self.bot = Client("Roof", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = self.actor, self.blocks
        # Leave one exit so a detour cannot hide an inadmissible takeoff.
        for x, z in ((-1, 0), (0, -1), (0, 1)):
            for y in (66, 67):
                self.put(x, y, z=z)
        self.put(1, 66)
        self.put(0, 69, "birch_leaves")
        self.put(1, 69)

    def test_only_a_known_dry_roof_can_cover_the_launch(self):
        self.prepare()

        def status():
            return self.bot.plan_navigation(self.goal, rules=self.rules).status

        self.assertEqual(status(), "found")
        for x, y, name, layer in ((0, 68, "stone", 0), (0, 69, "sand", 0), (0, 69, "normal_stone_slab", 0),
                                 (0, 69, "water", 1), (1, 69, "water", 1), (0, 65, "ice", 0)):
            with self.subTest(cell=(x, y), name=name):
                old = self.blocks.observed_block((x, y, 0), layer=layer)
                self.put(x, y, name, layer=layer)
                self.assertEqual(status(), "unreachable")
                put_block(self.blocks, (x, y, 0, layer), old.runtime_id)
        forget_block(self.blocks, (0, 69, 0, 1))
        self.assertEqual(status(), "unknown")

    def test_jump_boost_still_requires_a_clear_arc(self):
        self.prepare()
        self.actor._ascent_jump_boost = lambda: 1
        self.assertEqual(self.bot.plan_navigation(self.goal, rules=self.rules).status, "unreachable")
        self.put(1, 69, "air")
        self.assertEqual(self.bot.plan_navigation(self.goal, rules=self.rules).status, "unreachable")
        self.put(0, 69, "air")
        self.assertEqual(self.bot.plan_navigation(self.goal, rules=self.rules).status, "found")

    async def test_only_predicted_motion_can_take_off_under_the_roof(self):
        for mode in ("missing_pose", "late_roof", "lowered", "both", "launch_only", "ground_cover"):
            with self.subTest(mode=mode):
                self.prepare()
                if mode != "both":
                    self.put(1, 69, "air")
                if mode == "ground_cover":
                    self.put(0, 69)
                    self.put(0, 66, "short_grass")
                    self.put(1, 67, "short_grass")
                if mode in ("missing_pose", "late_roof"):
                    self.actor._observed_feet_ride_epoch = None
                if mode == "late_roof":
                    self.put(0, 69, "air")
                sent = []

                async def send(packet, before_send=None):
                    if mode == "late_roof":
                        self.put(0, 69)
                    if mode == "lowered":
                        self.put(0, 68)
                    before_send()
                    sent.append(packet)

                self.actor._send_typed_input = send
                result = await self.bot.navigate(self.goal, rules=self.rules, ticks=25, timeout=5)
                self.assertFalse(result.input_release_unconfirmed, result)
                if mode in ("missing_pose", "late_roof", "lowered"):
                    self.assertFalse(result.arrived, result)
                    self.assertEqual(result.movement_attempted, mode != "missing_pose")
                    self.assertEqual(result.movement_frames_handed_off, 0)
                    self.assertEqual(sent, [])
                    continue
                self.assertTrue(result.arrived, result)
                apex = max(sent, key=lambda p: p.pos.y).pos
                self.assertAlmostEqual(apex.y - 1.62 + 1.8, 69., places=4)
                self.assertLess(apex.x - .3, 1.)
                self.assertEqual(result.stand_position, self.goal.position)
                self.assertIsNotNone(self.bot.stationary_supported_feet())
