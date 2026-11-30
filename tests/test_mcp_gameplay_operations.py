import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from uuid import UUID

from endpilot import Bot, PlayerSimulationControls, simulate_player_step
from endpilot._mcp_scripts import MCPScripts

from test_anvil import DAMAGE_8_USER_DATA, stack_response
import test_container_slot_events
import test_entity_cursor
import test_mcp_scripts
import test_range_transfer
import test_scheduled_input
import test_smithing


PLAYER = test_smithing.PLAYER
CURSOR = "CURSOR_CONTAINER"


class _ScriptFixture:
    start = test_mcp_scripts.MCPScriptTests.start
    wait_for = test_mcp_scripts.MCPScriptTests.wait_for
    completed = test_mcp_scripts.MCPScriptTests.completed
    output_text = staticmethod(test_mcp_scripts.MCPScriptTests.text)

    def open_scripts(self):
        self.scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(self.scripts.close)

    async def result(self, run):
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        return final["result"]


class MCPScriptGameplayOperationsTests(_ScriptFixture, unittest.IsolatedAsyncioTestCase):
    deliver = test_container_slot_events.ContainerSlotEventsTests.deliver
    item = test_container_slot_events.ContainerSlotEventsTests.item
    open_packet = test_container_slot_events.ContainerSlotEventsTests.open_packet
    content = test_container_slot_events.ContainerSlotEventsTests.content
    metadata = test_entity_cursor.EntityCursorPacketTests.metadata
    ready = test_smithing.SmithingTests.ready
    inputs = test_smithing.SmithingTests.inputs
    address = staticmethod(test_smithing.SmithingTests.address)

    async def asyncSetUp(self):
        await test_container_slot_events.ContainerSlotEventsTests.asyncSetUp(self)
        self.open_scripts()

    def requests(self):
        return [request for packet in self.wire.sent if isinstance(packet, self.b.ItemStackRequestPacket)
                for request in packet.requests]

    async def request(self, run, index):
        await self.wait_for(run, lambda _: len(self.requests()) > index)
        return self.requests()[index]

    async def reply(self, request, *rows, result="SUCCESS"):
        verdict = stack_response(self.b, request, *rows, result=result)
        await self.deliver(self.b.ItemStackResponsePacket(responses=[verdict]))
        return {"result": {"name": result}, "client_request_id": {"raw_id": request.client_request_id.raw_id}}

    async def test_smithing_rejection_retry_and_upgrade_readback(self):
        await self.ready()
        run = await self.start("""
async def main(bot, recipe_id):
    recipe = bot.get_recipe(recipe_id)
    try:
        await bot.apply_smithing(32, 3, timeout=5)
    except ValueError as error:
        assert "vanilla netherite upgrade" in str(error)
    else:
        raise AssertionError("smithing accepted the trim recipe")
    rejected = await bot.apply_smithing(recipe.recipe_id, 3, timeout=5)
    assert rejected.result.name == "MISMATCHED_RECIPE_FOR_INPUT_GRID_ITEMS"
    assert [bot.container_slots[index].count for index in (0, 1, 2)] == [1, 3, 2]
    assert bot.inventory_slots[3].count == 0
    applied = await bot.apply_smithing(recipe.net_id, 3, timeout=5)
    return [rejected, applied, bot.inventory_slots[3], [bot.container_slots[index].count for index in (0, 1, 2)]]
""", args=[test_smithing.RECIPE])
        rejected = await self.request(run, 0)
        applied_recipe, output, *consumes, take = rejected.actions
        self.assertEqual(applied_recipe.recipe_net_id, 31)
        self.assertEqual(output.craft_results[0].user_data_buffer, DAMAGE_8_USER_DATA)
        self.assertEqual([self.address(action.source) for action in consumes],
                         [(test_smithing.TEMPLATE, 53, 13), (test_smithing.BASE, 51, 11),
                          (test_smithing.MATERIAL, 52, 12)])
        self.assertEqual(self.address(take.destination), (PLAYER, 3, 0))
        first = await self.reply(rejected, result="MISMATCHED_RECIPE_FOR_INPUT_GRID_ITEMS")
        applied = await self.request(run, 1)
        self.assertNotEqual(applied.client_request_id.raw_id, rejected.client_request_id.raw_id)
        second = await self.reply(applied, (test_smithing.TEMPLATE, 53, 1, 13, "", 0),
                                  (test_smithing.BASE, 51, 0, None, "", 0),
                                  (test_smithing.MATERIAL, 52, 2, 12, "", 0), (PLAYER, 3, 1, 14, "", 8))
        rejected_reply, applied_reply, stack, remaining = await self.result(run)
        self.assertEqual((rejected_reply, applied_reply, remaining), (first, second, [0, 2, 1]))
        self.assertEqual((stack["item_name"], stack["net_id"], stack["user_data_buffer"]),
                         ("minecraft:netherite_axe", 14, DAMAGE_8_USER_DATA.hex()))
        self.assertEqual(len(self.requests()), 2)

    async def test_entity_geometry_box_and_unknown_fields_are_snapshots(self):
        b = self.b
        identity = UUID(int=8)
        await self.deliver(
            b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                action=b.PlayerListPacketType.ADD, uuid=identity, id=108, name="Target",
            )]),
            b.AddPlayerPacket(runtime_id=8, uuid=identity, name="Target", pos=b.Vec3(x=7.5, y=220, z=8.5),
                              unpack=self.metadata(width=0.6, height=1.8),
                              abilities_data=b.SerializedAbilitiesData(target_player=108)),
            b.AddActorPacket(runtime_id=9, entity_id=109, actor_type="minecraft:spider",
                             pos=b.Vec3(x=7.5, y=220, z=9.5), data=self.metadata(width=1.4, height=.9)),
        )
        sent = list(self.wire.sent)
        run = await self.start("""
async def main(bot):
    player = bot.observed_entity_geometry(8)
    spider = bot.observed_entity_geometry(9)
    assert player.entity.name == "Target" and player.entity.runtime_id == 8
    assert spider.entity.actor_type == "minecraft:spider"
    return [player, spider, bot.observed_entity_geometry(100)]
""")
        player, spider, missing = await self.result(run)
        self.assertEqual((player["position_reference"], player["pose"], player["feet_position"]),
                         ("feet", "standing", [7.5, 220, 8.5]))
        self.assertAlmostEqual(player["bounding_box"][0][0], 7.2)
        self.assertAlmostEqual(player["bounding_box"][1][1], 221.8)
        self.assertAlmostEqual(spider["reported_width"], 1.4)
        self.assertIsNone(spider["bounding_box"])
        self.assertIsNone(spider["feet_position"])
        self.assertIsNone(missing)
        self.assertEqual(self.wire.sent, sent)

    async def test_window_actions_keep_native_verdicts_slot_order_and_cancelled_progress(self):
        b = self.b
        paper = test_range_transfer.PAPER
        stick = test_range_transfer.STICK
        data = bytes(10)
        slots = [self.item() for _ in range(13)]
        for slot, item_id, count, net_id in ((0, paper, 3, 99), (5, paper, 7, 77), (9, paper, 62, 33), (12, stick, 4, 91)):
            slots[slot] = self.item(count, net_id, item_id=item_id, user_data=data)
        await self.deliver(
            b.ItemRegistryPacket(items=[b.ItemData(id=paper, name="minecraft:paper"), b.ItemData(id=stick, name="minecraft:stick")]),
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            self.open_packet("INVENTORY"),
            self.content(*slots, inventory_id=b.ContainerID.INVENTORY),
            self.content(self.item(5, 17, item_id=paper, user_data=data), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
        )
        run = await self.start("""
import asyncio

async def main(bot):
    assert await bot.swap_window_slot_with_hotbar(0, 0, timeout=5) is None
    try:
        await bot.distribute_cursor(range(2**100), timeout=5)
    except ValueError:
        pass
    else:
        raise AssertionError("unbounded slot selection was accepted")
    try:
        await bot.collect_to_cursor([2, 2], timeout=5)
    except ValueError as error:
        assert "distinct indices" in str(error)
    else:
        raise AssertionError("duplicate slots were accepted")
    quick = await bot.quick_move_window_slot(5, timeout=5)
    swapped = await bot.swap_window_slot_with_hotbar(12, 0, timeout=5)
    distributed = await bot.distribute_cursor(range(3, 1, -1), mode="one", timeout=5)

    channel = bot._channel
    start = channel.start
    replies = []
    def capture(*args, **kwargs):
        request = start(*args, **kwargs)
        replies.append(request[1])
        return request
    channel.start = capture
    task = asyncio.create_task(bot.collect_to_cursor((2, 3), timeout=5))
    await asyncio.sleep(0)
    assert "value" in replies[0].result(timeout=6)
    task.cancel("cancelled after the host reply")
    try:
        await task
    except asyncio.CancelledError as error:
        assert str(error) == "cancelled after the host reply"
        collected = error.transfer_progress
    else:
        raise AssertionError("expected cancellation")
    return [quick, swapped, distributed, collected, bot.last_cursor_observation.count]
""")
        raw_ids = []
        exchanged = None
        for index, source, destination, amount, corrections in (
            (0, (PLAYER, 5, 77), (PLAYER, 9, 33), 2, ((PLAYER, 5, 5, 77), (PLAYER, 9, 64, 33))),
            (1, (PLAYER, 5, 77), (PLAYER, 10, 0), 5, ()),
            (2, (PLAYER, 12, 91), (PLAYER, 0, 99), None, ((PLAYER, 0, 4, 91), (PLAYER, 12, 3, 99))),
            (3, (CURSOR, 0, 17), (PLAYER, 3, 0), 1, ((CURSOR, 0, 4, 17), (PLAYER, 3, 1, 51))),
            (4, (CURSOR, 0, 17), (PLAYER, 2, 0), 1, ((CURSOR, 0, 3, 17), (PLAYER, 2, 1, 52))),
            (5, (PLAYER, 2, 52), (CURSOR, 0, 17), 1, ((PLAYER, 2, 0, None), (CURSOR, 0, 4, 17))),
            (6, (PLAYER, 3, 51), (CURSOR, 0, 17), 1, ()),
        ):
            request = await self.request(run, index)
            action, = request.actions
            self.assertEqual((self.address(action.source), self.address(action.destination)), (source, destination))
            self.assertEqual(getattr(action, "amount", None), amount)
            raw_ids.append(request.client_request_id.raw_id)
            reply = await self.reply(request, *((*row, "", 0) for row in corrections),
                                     result="SUCCESS" if corrections else "ERROR")
            if index == 2:
                exchanged = reply

        quick, swapped, distributed, collected, cursor_count = await self.result(run)
        self.assertEqual(swapped, exchanged)
        self.assertEqual(cursor_count, 4)
        for transfer, count, reason, indices in (
            (quick, 2, "rejected", (0, 1)), (distributed, 2, "complete", (3, 4)),
            (collected, 1, "rejected", (5, 6)),
        ):
            self.assertEqual((transfer["confirmed_count"], transfer["stop_reason"]), (count, reason))
            self.assertEqual([step["request_id"] for step in transfer["steps"]], [raw_ids[index] for index in indices])
        self.assertEqual(len(self.requests()), 7)


class MCPScriptSimulationTests(_ScriptFixture, unittest.IsolatedAsyncioTestCase):
    join = test_scheduled_input.ScheduledInputTests.join
    observe = test_scheduled_input.ScheduledInputTests.observe
    observe_simulation_player = test_scheduled_input.ScheduledInputTests.observe_simulation_player
    observe_simulation_block = test_scheduled_input.ScheduledInputTests.observe_simulation_block
    observe_simulation_section = test_scheduled_input.ScheduledInputTests.observe_simulation_section

    async def test_captured_state_forks_in_worker_after_bot_disconnect(self):
        self.enterContext(test_scheduled_input.ManualClock().patch_scheduler())
        self.bot = bot = Bot("ScriptOfflineSimulation")
        self.addAsyncCleanup(bot.close)
        wire = await self.join(bot)
        self.open_scripts()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        prepared, disconnected = folder / "prepared", folder / "disconnected"
        run = await self.start("""
import asyncio
from pathlib import Path

from endpilot import PlayerSimulationControls, PlayerSimulationState, simulate_player_step

async def main(bot, prepared, disconnected):
    assert bot.capture_simulation_state() is None
    print("waiting for terrain")
    while not Path(prepared).exists():
        await asyncio.sleep(.01)
    state = bot.capture_simulation_state()
    assert type(state) is PlayerSimulationState
    print("captured")
    while not Path(disconnected).exists():
        await asyncio.sleep(.01)
    assert bot.capture_simulation_state() is None
    east = PlayerSimulationControls(forward=1, yaw=-90)
    jump = PlayerSimulationControls(jump=True)
    stepped = simulate_player_step(state, east)
    first = simulate_player_step(state, jump)
    second = simulate_player_step(first, PlayerSimulationControls())
    lighter = simulate_player_step(state, jump, gravity=.04)
    assert stepped == simulate_player_step(state, east) and first == simulate_player_step(state, jump)
    walking = state
    for _ in range(20):
        walking = simulate_player_step(walking, PlayerSimulationControls(forward=1))
        if walking is None:
            break
    assert walking is None
    return [(branch.feet_position, branch.velocity, branch.on_ground, branch.yaw)
            for branch in (state, stepped, first, second, lighter)]
""", args=[str(prepared), str(disconnected)])
        await self.wait_for(run, lambda status: "waiting for terrain" in self.output_text(status))
        b = bot.protocol.binding
        await self.observe_simulation_player(bot, wire)
        await self.observe_simulation_section(bot, wire)
        for pos, runtime_id in (((6, 219, 8), 6797), ((7, 219, 8), 3317), ((7, 220, 8), 21903)):
            await self.observe_simulation_block(bot, wire, pos, runtime_id)
        await self.observe(bot, wire, b.MovePlayerPacket(
            player_id=1, pos=b.Vec3(x=6.65, y=221.62, z=8.5), on_ground=True,
        ))
        native = bot.capture_simulation_state()
        self.assertIsNotNone(native)
        prepared.touch()
        await self.wait_for(run, lambda status: "captured" in self.output_text(status))
        self.assertEqual(wire.sent, [])
        await self.observe_simulation_block(bot, wire, (6, 219, 8), 3317, layer=1)
        self.assertIsNone(bot.capture_simulation_state())
        await bot.close()
        self.assertTrue(wire.closed)
        disconnected.touch()

        step = simulate_player_step(native, PlayerSimulationControls(forward=1, yaw=-90))
        jump = PlayerSimulationControls(jump=True)
        first = simulate_player_step(native, jump)
        second = simulate_player_step(first, PlayerSimulationControls())
        lighter = simulate_player_step(native, jump, gravity=.04)
        self.assertEqual(step.feet_position[1], 220.5)
        expected = [(branch.feet_position, branch.velocity, branch.on_ground, branch.yaw)
                    for branch in (native, step, first, second, lighter)]
        self.assertEqual(await self.result(run), json.loads(json.dumps(expected)))
