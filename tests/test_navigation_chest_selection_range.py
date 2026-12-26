"""Specific ordinary chest planning and refill face validation share one budget."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import Bot, BlockInteractionGoal
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks, BlockObservation
from endpilot.collection import _BlockCollector
from endpilot.containers import ContainerWindow
from endpilot.harvest import HarvestToolChest, HarvestTools
from endpilot.navigation import BlockInteractionMatch
from endpilot.protocol import Protocol

CHEST = (-7, -59, 0)
TARGET = (2, -59, 0)
EYE = (-.1, -58.38, .5)
CLICK = (.975, .475000025, .5)


class ChestSelectionRange(IsolatedAsyncioTestCase):
    def fixture(self, number=2259, mode="SURVIVAL"):
        b = object.__new__(Blocks)
        b._protocol = number
        b.packets = SimpleNamespace(protocol=Protocol(number))
        b._custom_blocks = False
        b._verified_vanilla_palette_protocol = number
        b.hashed_runtime_ids = True
        b._player_game_type = mode
        b.dimension_id = 0
        b._mining_epoch = 0
        b._mining_close = None
        b.movement = SimpleNamespace(raycast_pose=(EYE, (0., 90.)))
        stone = _hashes_for_name("minecraft:stone", protocol=number)[0]
        chest = _hashes_for_name("minecraft:chest", protocol=number)[0]
        observations = {
            TARGET: BlockObservation(TARGET, stone, 0, False),
            CHEST: BlockObservation(CHEST, chest, 0, False),
        }
        b.observed_block = lambda pos, layer=0: (observations.get(pos, BlockObservation(pos, None, 0, True))
                                                if layer == 0 else BlockObservation(pos, None, layer, True))
        return b, observations, stone

    async def test_mode_specific_ordinary_chest_range_without_generic_change(self):
        for number, mode, expected in ((2225, "SURVIVAL", 6.7), (2259, "SURVIVAL", 6.7),
                                       (2259, "CREATIVE", 4.5), (2259, None, 4.5)):
            with self.subTest(number=number, mode=mode):
                blocks, _, _ = self.fixture(number, mode)
                self.assertEqual(blocks.ordinary_chest_selection_range, expected)
        blocks, _, _ = self.fixture()
        blocks._protocol = 2193
        self.assertEqual(blocks.ordinary_chest_selection_range, 4.5)
        bot = Bot(protocol=2259)
        bot._blocks, _, _ = self.fixture()
        self.assertEqual(bot.ordinary_chest_selection_range, 6.7)
        self.assertEqual(BlockInteractionGoal(CHEST).max_distance, 5.)

    def test_non_survival_placement_keeps_existing_selection_range(self):
        for number, mode in ((2259, "CREATIVE"), (2225, None), (2193, "SURVIVAL")):
            with self.subTest(number=number, mode=mode):
                blocks, _, _ = self.fixture(2259, mode)
                blocks._protocol = number
                eye = (4.75, 0, 0)
                self.assertFalse(blocks.block_use_in_range((0, 0, 0), (0, 0, 0), eye=eye))
                self.assertTrue(blocks.block_use_in_range((0, 0, 0), (0, 0, 0), eye=eye, placement=True))

    def test_use_checks_integer_position_without_shortening_mining(self):
        from endpilot.navigation import _interaction_probe
        for number in (2225, 2259):
            blocks, _, _ = self.fixture(number)
            eye = (.25, -58.38, .5)
            generic = _interaction_probe(BlockInteractionGoal(CHEST, 6.7), blocks)
            use = _interaction_probe(BlockInteractionGoal(CHEST, 6.7, use_block=True), blocks)
            self.assertEqual(generic(eye).status, "hit")
            self.assertEqual(use(eye).status, "miss")
            self.assertEqual(use(EYE).status, "hit")
            self.assertTrue(blocks.block_use_in_range((0, 0, 0), (.5, 0, 0), eye=(7.2, 0, 0)))
            self.assertFalse(blocks.block_use_in_range((0, 0, 0), (1, 0, 0), eye=(7.205, 0, 0)))
            self.assertFalse(blocks.block_use_in_range((0, 0, 0), (0, 0, 0), eye=(-6.71, 0, 0)))

    async def test_collection_refill_and_actual_chest_face_use_same_budget(self):
        for number, expected in ((2259, 6.7), (2225, 6.7)):
            for occluded in (False, True):
                with self.subTest(number=number, occluded=occluded):
                    blocks, observations, stone = self.fixture(number)
                    point = tuple(a + b for a, b in zip(CHEST, CLICK))
                    hit = blocks.raycast_block_towards(point, expected)
                    self.assertEqual((hit.status, hit.position, hit.face), ("hit", CHEST, 5))
                    self.assertGreater(hit.distance, 5.5)
                    self.assertLess(hit.distance, expected)
                    match = BlockInteractionMatch(CHEST, 5, hit.click_pos)
                    route = SimpleNamespace(status="reached", matches=(match,))
                    movement = SimpleNamespace(_server_disconnected=False,
                                               _navigate_goal=AsyncMock(return_value=route))
                    inventory = SimpleNamespace(slots={}, _request_stream_ended=False, packets=blocks.packets)
                    window = ContainerWindow(2, "CONTAINER", CHEST, -1)
                    containers = SimpleNamespace(window=None, _inventory_open=None, _entity_opening=False,
                                                 _block_open_requests=0, _layout_token=object(),
                                                 wait_for_slots=AsyncMock(return_value={i: SimpleNamespace(id=0, stack_size=0) for i in range(27)}),
                                                 _can_plan_container_slot_write=lambda _: True,
                                                 _observed_window_slot_count=lambda _: 27,
                                                 _observed_window_block_name=lambda _: "minecraft:chest")
                    opened, closed = [], []

                    async def open_window(pos, source, *, face, timeout, _click_pos, _before_click, _on_observed):
                        self.assertEqual(pos, CHEST)
                        self.assertEqual(face, match.face)
                        self.assertEqual(_click_pos, match.click_pos)
                        if occluded:
                            pos = (-3, -59, 0)
                            observations[pos] = BlockObservation(pos, stone, 0, False)
                        _before_click()  # real production guard, before any window can be installed
                        opened.append(window)
                        containers.window = window
                        _on_observed(window)

                    async def close_window(*, timeout, _expected_window):
                        self.assertIs(_expected_window, window)
                        self.assertIs(containers.window, window)
                        closed.append(window)
                        containers.window = None
                        return window

                    containers.open = open_window
                    containers.close_window = close_window
                    harvest = HarvestTools(blocks, inventory, containers, {})
                    bot = SimpleNamespace(_harvest_tools=harvest)
                    collector = _BlockCollector(blocks, movement, None, harvest)
                    with (patch.object(harvest, "_inventory_is_observed", return_value=True),
                          patch.object(harvest, "_best_in_inventory", return_value=None),
                          patch.object(blocks, "raycast_block_towards", wraps=blocks.raycast_block_towards) as ray):
                        result = await collector._refill_tool(
                            bot, HarvestToolChest(CHEST, range(27)), observations[TARGET],
                            dimension=0, epoch=0, ticks=40, search_radius=8, timeout=2, ordered=False)
                    goal = movement._navigate_goal.call_args.args[1]
                    self.assertEqual(goal, BlockInteractionGoal(CHEST, expected, use_block=True))
                    self.assertEqual(ray.call_args.args[1], expected)
                    if occluded:
                        self.assertEqual(result.status, "unobserved")
                        self.assertEqual(opened, [])
                        self.assertEqual(closed, [])
                    else:
                        self.assertEqual(result.status, "tool_unavailable")
                        self.assertIs(result.window, window)
                        self.assertEqual(opened, [window])
                        self.assertEqual(closed, [window])
