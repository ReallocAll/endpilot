import asyncio
from dataclasses import asdict
from hashlib import sha256
from itertools import product
import json
from math import isnan
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import PropertyMock, patch
from uuid import UUID

from bedrock_protocol import nbt

from endpilot import BlockSearchResult, Bot, CollectionStorage, RangeTransferResult, RangeTransferStep, _mcp_scripts
from endpilot._mcp_scripts import MCPScripts, _MAX_FRAME
from endpilot.beds import SleepRejected
from endpilot.blocks import MiningFaceUnavailable
from endpilot.chat import ChatMessage
from endpilot.collection import BlockCollection, BlockCollectionBatch
from endpilot.collection_storage import CollectionStorageResult
from endpilot.entities import EntityState
from endpilot.mcp_server import MCPPlayer
from endpilot.protocol import RawPacket, write_batch
from endpilot.world_environment import WorldClock, WorldTime
import test_creative_inventory
import test_placement
import test_recipe_auto_tags
import test_scheduled_input
import test_trading
from test_world_feedback import CREAKING_CRUMBLE, vibration_payload


class MCPScriptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("ScriptFixture")
        self.addAsyncCleanup(self.bot.close)
        self.wire = await test_scheduled_input.ScheduledInputTests().join(self.bot, position=(0.5, 101.62, 0.5))
        self.player = SimpleNamespace(connected_bot=lambda: self.bot)
        self.scripts = MCPScripts(self.player)
        self.addAsyncCleanup(self.scripts.close)

    async def start(self, source=None, **kwargs):
        return (await self.scripts.run_script(source=source, **kwargs))["run_id"]

    async def wait_for(self, run, predicate, *, timeout=7):
        async with asyncio.timeout(timeout):
            while True:
                status = await self.scripts.observe_script(run)
                if predicate(status):
                    return status
                if status["state"] != "running":
                    self.fail(status)
                await asyncio.sleep(0.005)

    async def completed(self, run, *, timeout=7):
        return await self.wait_for(run, lambda status: status["state"] != "running", timeout=timeout)

    @staticmethod
    def text(status, stream="stdout"):
        return "".join(chunk["text"] for chunk in status["output"] if chunk["stream"] == stream)

    async def update_block(self, position, runtime_id, *, layer=0):
        b = self.bot.protocol.binding
        packet = b.UpdateBlockPacket(pos=b.BlockPos(x=position[0], y=position[1], z=position[2]),
                                     runtime_id=runtime_id, layer=layer)
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)

    async def air_sections(self, sections):
        b = self.bot.protocol.binding
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=0, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=x, y=y, z=z),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            ) for x, y, z in sections],
        ))

    async def test_block_filters_preserve_native_order_values_and_coverage(self):
        from test_block_light import STONE

        options = {"radius": 2, "center": (8.25, 103.5, 8.75)}
        center, left, back, unknown = (8, 103, 8), (7, 103, 8), (8, 103, 7), (9, 103, 8)
        await self.air_sections([(0, 6, 0)])
        for position in (center, back, left):
            await self.update_block(position, STONE[0])
        await self.update_block(unknown, 0x12345678)

        def capture(query, *args, **kwargs):
            seen = []

            def select(candidate):
                seen.append(asdict(candidate))
                if candidate.name is None:
                    return None
                return candidate.name == "minecraft:stone" and candidate.distance_squared > 0

            return [asdict(query(*args, **options, **kwargs, predicate=select)), seen]

        expected = [capture(self.bot.find_blocks), capture(self.bot.find_block, STONE[0]),
                    capture(self.bot.find_blocks, limit=0),
                    asdict(self.bot.find_block(STONE[0], **options))]
        self.assertEqual(tuple(item["position"] for item in expected[0][0]["matches"]), (left, back))
        self.assertFalse(expected[0][0]["complete"])
        self.assertFalse(expected[1][0]["complete"])
        self.assertEqual(expected[1][0]["matches"][0]["position"], left)
        self.assertEqual(expected[2][0]["matches"], ())
        self.assertEqual(expected[2][1], expected[0][1])
        self.assertIn(unknown, [item["position"] for item in expected[0][1] if item["name"] is None])

        report = await self.completed(await self.start("""
import threading

async def main(bot, options, stone):
    caller = threading.get_ident()

    def capture(query, *args, **kwargs):
        seen = []

        def select(candidate):
            assert threading.get_ident() == caller
            seen.append(dict(vars(candidate)))
            if candidate.name is None:
                return None
            selected = candidate.name == 'minecraft:stone' and candidate.distance_squared > 0
            if candidate.distance_squared == 0:
                observed = bot.observed_block(candidate.position)
                assert observed.runtime_id == candidate.runtime_id
                nested = bot.find_block(radius=0, center=candidate.position,
                                        predicate=lambda block: block.name == candidate.name)
                assert nested.matches[0].position == candidate.position
            candidate.name = 'local edit'
            candidate.position = [0, 0, 0]
            return selected

        return [query(*args, **options, **kwargs, predicate=select), seen]

    return [capture(bot.find_blocks), capture(bot.find_block, stone),
            capture(bot.find_blocks, limit=0), bot.find_block(stone, **options, predicate=None)]
""", args=[options, STONE[0]]))
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], json.loads(json.dumps(expected)))

    async def test_block_filter_uses_captured_candidates_during_a_terrain_update(self):
        from test_block_light import STONE

        await self.air_sections([(0, 6, 0)])
        target = (10, 104, 8)
        with patch.object(_mcp_scripts, "_MAX_FRAME", 1024):
            run = await self.start("""
from time import sleep

async def main(bot, target, stone):
    def select(candidate):
        if candidate.position == [6, 104, 8]:
            print('update terrain')
            while bot.observed_block(target).runtime_id != stone:
                sleep(0.005)
        return candidate.position == target

    result = bot.find_blocks(radius=2, center=(8, 104, 8), predicate=select)

    failure = ValueError('last candidate')

    def late_failure(candidate):
        if candidate.position == target:
            raise failure
        return True

    try:
        bot.find_blocks(radius=2, center=(8, 104, 8), predicate=late_failure)
    except ValueError as error:
        assert error is failure
    else:
        raise AssertionError('missing late callback failure')

    try:
        bot.find_blocks(radius=2, center=(8, 104, 8), limit=8, predicate=lambda _: True)
    except ValueError as error:
        assert 'frame limit' in str(error)
    else:
        raise AssertionError('oversized limited result should fail')

    return [result.matches[0].name, bot.observed_block_state(target).name]
""", args=[target, STONE[0]])
            await self.wait_for(run, lambda status: "update terrain" in self.text(status))
            await self.update_block(target, STONE[0])
            report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], ["minecraft:air", "minecraft:stone"])

    async def test_dense_block_filter_pulls_multiple_pages_and_keeps_the_reply_limit(self):
        await self.air_sections(product(range(-1, 2), range(5, 8), range(-1, 2)))
        options = {"radius": 20, "center": (8, 104, 8)}
        digest = sha256()
        size = count = 0

        def select(candidate):
            nonlocal size, count
            count += 1
            size += len(_mcp_scripts._encode(_mcp_scripts._project(candidate)))
            digest.update(repr(candidate.position).encode())
            return candidate.position[1] == 104

        native = self.bot.find_blocks(**options, limit=5, predicate=select)
        self.assertTrue(native.complete)
        self.assertGreater(size, _MAX_FRAME)

        project = _mcp_scripts._project

        def guard_large_result(value, registry=None):
            if isinstance(value, BlockSearchResult):
                self.assertLessEqual(len(value.matches), 5)
            return project(value, registry)

        with patch.object(_mcp_scripts, "_project", guard_large_result):
            run = await self.start("""
from hashlib import sha256

async def main(bot, options):
    digest = sha256()
    count = 0

    def select(candidate):
        nonlocal count
        count += 1
        digest.update(repr(tuple(candidate.position)).encode())
        return candidate.position[1] == 104

    ranked = bot.find_blocks(**options, limit=5, predicate=select)
    try:
        bot.find_blocks(**options, predicate=lambda _: True)
    except ValueError as error:
        assert 'frame limit' in str(error)
    else:
        raise AssertionError('oversized result should fail')
    return [ranked, count, digest.hexdigest(), bot.find_block('air', **options).complete]
""", args=[options])
            report = await self.completed(run, timeout=15)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], json.loads(json.dumps([asdict(native), count, digest.hexdigest(), True])))
        self.assertEqual(self.scripts._get(run)._filters, {})

    async def test_filters_preserve_worker_exception_identity_and_release_the_scan(self):
        b = self.bot.protocol.binding
        await self.air_sections([(0, 6, 0)])
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, b.AddActorPacket(
            entity_id=12, runtime_id=22, actor_type="minecraft:cow", pos=b.Vec3(x=1, y=100, z=2),
        ))
        failure = StopIteration("native StopIteration")

        def stop(_):
            raise failure

        with self.assertRaisesRegex(RuntimeError, "generator raised StopIteration") as block_error:
            self.bot.find_block("air", radius=0, center=(8, 104, 8), predicate=stop)
        self.assertIs(block_error.exception.__cause__, failure)
        with self.assertRaises(StopIteration) as entity_error:
            self.bot.nearest_entity(stop)
        self.assertIs(entity_error.exception, failure)

        with (patch.object(_mcp_scripts, "_MAX_FILTER_SCANS", 1),
              patch.object(_mcp_scripts, "_MAX_BLOCK_FILTER_CANDIDATES", 7)):
            report = await self.completed(await self.start("""
class SelectionFailed(Exception):
    pass

async def main(bot):
    try:
        bot.find_blocks('air', radius=2, center=(8, 104, 8), predicate=lambda _: True)
    except ValueError as error:
        assert 'too many observed blocks' in str(error)
    else:
        raise AssertionError('candidate limit was not enforced')

    failure = SelectionFailed('same worker exception')

    def fail(_):
        raise failure

    for invoke in (lambda: bot.find_block('air', radius=0, center=(8, 104, 8), predicate=fail),
                   lambda: bot.nearest_entity(fail)):
        try:
            invoke()
        except SelectionFailed as error:
            assert error is failure
        else:
            raise AssertionError('callback exception lost')

    failure = StopIteration('local StopIteration')
    try:
        bot.find_block('air', radius=0, center=(8, 104, 8), predicate=fail)
    except RuntimeError as error:
        assert str(error) == 'generator raised StopIteration' and error.__cause__ is failure
    else:
        raise AssertionError('block callback StopIteration was not wrapped')
    try:
        bot.nearest_entity(fail)
    except StopIteration as error:
        assert error is failure
    else:
        raise AssertionError('entity callback StopIteration was lost')

    calls = []
    try:
        bot.find_blocks('air', center=(8, 104, 8), radius=1, limit=0,
                        predicate=lambda candidate: calls.append(candidate) or 1)
    except TypeError as error:
        assert 'True, False, or None' in str(error)
    else:
        raise AssertionError('integer accepted as a block decision')
    assert len(calls) == 1
    return [bot.nearest_entity(lambda _: 'truthy').entity_id,
            bot.find_block('air', center=(8, 104, 8), radius=0, predicate=lambda _: True).complete]
"""))
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [12, True])

    async def test_entity_filters_preserve_native_player_feet_order_and_ties(self):
        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()
        for runtime, unique, x in ((11, 102, 1.5), (12, 101, -0.5), (13, 103, 0.5)):
            if runtime != 13:
                await fixture.observe(self.bot, self.wire, b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                    action=b.PlayerListPacketType.ADD, uuid=UUID(int=unique), id=unique, name=str(unique),
                )]))
            await fixture.observe(self.bot, self.wire, b.AddPlayerPacket(
                uuid=UUID(int=unique), runtime_id=runtime, pos=b.Vec3(x=x, y=100, z=0.5),
            ))
            await fixture.observe(self.bot, self.wire, b.MovePlayerPacket(
                player_id=runtime, pos=b.Vec3(x=x, y=101.62, z=0.5),
            ))
        await fixture.observe(self.bot, self.wire, b.AddActorPacket(
            entity_id=-20, runtime_id=20, actor_type="minecraft:cow", pos=b.Vec3(x=1.75, y=100, z=0.5),
        ))

        def capture(query):
            seen = []

            def select(actor):
                seen.append((actor.runtime_id, actor.entity_id))
                return "truthy"

            return [query(select).entity_id, seen]

        expected = [capture(self.bot.nearest_entity), capture(self.bot.nearest_player)]
        self.assertEqual(expected, [[101, [(11, 102), (12, 101), (20, -20)]],
                                    [101, [(11, 102), (12, 101)]]])
        report = await self.completed(await self.start("""
async def main(bot):
    def capture(query):
        seen = []

        def select(actor):
            assert actor.runtime_id in [candidate.runtime_id for candidate in bot.observed_entities]
            seen.append([actor.runtime_id, actor.entity_id])
            actor.entity_id = 1
            return 'truthy'

        return [query(select).entity_id, seen]

    assert bot.nearest_entity().entity_id == bot.nearest_player(match=None).entity_id
    return [capture(bot.nearest_entity), capture(lambda select: bot.nearest_player(match=select))]
"""))
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], json.loads(json.dumps(expected)))

    async def test_entity_filter_rechecks_live_identity_and_discards_removed_matches(self):
        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()

        def actor(unique, runtime, x, actor_type="minecraft:cow"):
            return b.AddActorPacket(entity_id=unique, runtime_id=runtime, actor_type=actor_type,
                                    pos=b.Vec3(x=x, y=100, z=0.5))

        for runtime, x in ((11, 0.75), (12, 1.25), (13, 2.5), (14, 3.5)):
            await fixture.observe(self.bot, self.wire, actor(-runtime, runtime, x))
        run = await self.start("""
from time import sleep

async def main(bot):
    seen = []

    def select(candidate):
        seen.append(candidate.entity_id)
        if candidate.entity_id == -11:
            print('replace')
            while bot.nearest_entity().actor_type != 'minecraft:sheep':
                sleep(0.005)
        if candidate.entity_id == -14:
            print('remove')
            while any(actor.entity_id == -12 for actor in bot.observed_entities):
                sleep(0.005)
            return False
        return True

    return [bot.nearest_entity(select).entity_id, seen, bot.nearest_entity().actor_type]
""")
        await self.wait_for(run, lambda status: "replace" in self.text(status))
        await fixture.observe(self.bot, self.wire, actor(-11, 11, 0.625, "minecraft:sheep"))
        await self.wait_for(run, lambda status: "remove" in self.text(status))
        await fixture.observe(self.bot, self.wire, b.RemoveActorPacket(entity_id=-12))
        report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [-13, [-11, -12, -13, -14], "minecraft:sheep"])

    async def test_entity_filter_ends_on_a_dimension_change_and_keeps_unjoined_behavior(self):
        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()
        for runtime in (11, 12):
            await fixture.observe(self.bot, self.wire, b.AddActorPacket(
                entity_id=runtime, runtime_id=runtime, actor_type="minecraft:cow",
                pos=b.Vec3(x=runtime, y=100, z=0.5),
            ))
        run = await self.start("""
from time import sleep

async def main(bot):
    seen = []

    def select(actor):
        seen.append(actor.entity_id)
        print('change dimension')
        while bot.observed_entities:
            sleep(0.005)
        return False

    return [bot.nearest_entity(select), seen]
""")
        await self.wait_for(run, lambda status: "change dimension" in self.text(status))
        await fixture.observe(self.bot, self.wire, b.ChangeDimensionPacket(dimension_id=1, loading_screen_id=0))
        report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [None, [11]])

        unjoined = Bot("Unjoined")
        self.addAsyncCleanup(unjoined.close)
        with patch.object(self.player, "connected_bot", return_value=unjoined):
            report = await self.completed(await self.start("""
async def main(bot):
    def select(_):
        raise AssertionError('unjoined callback')

    assert bot.nearest_entity(select) is None
    try:
        bot.nearest_player(select)
    except RuntimeError as error:
        return str(error)
"""))
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], "player has not joined")

    async def test_stop_releases_a_suspended_filter_and_keeps_the_resident_bot(self):
        await self.air_sections([(0, 6, 0)])
        run = await self.start("""
async def main(bot):
    def select(_):
        print('in filter')
        while True:
            pass

    bot.find_blocks('air', radius=3, center=(8, 104, 8), predicate=select)
""")
        await self.wait_for(run, lambda status: "in filter" in self.text(status))
        self.assertEqual(len(self.scripts._get(run)._filters), 1)
        self.assertEqual((await self.scripts.stop_script(run))["state"], "stopped")
        self.assertEqual(self.scripts._get(run)._filters, {})

        eof = await self.start("""
import os

async def main(bot):
    bot.find_block('air', radius=0, center=(8, 104, 8), predicate=lambda _: os._exit(17))
""")
        failed = await self.completed(eof)
        self.assertEqual(failed["state"], "failed", failed)
        self.assertIn("exited without a result", failed["error"]["message"])
        self.assertEqual(self.scripts._get(eof)._filters, {})

        following = await self.completed(await self.start("""
async def main(bot):
    return bot.find_block('air', radius=0, center=(8, 104, 8), predicate=lambda _: True).complete
"""))
        self.assertEqual(following["state"], "succeeded", following)
        self.assertIs(following["result"], True)

    async def test_manual_move_vector_reads_held_input(self):
        run = await self.start("""
async def main(bot):
    assert bot.manual_move_vector is None
    await bot.set_move_vector(0, 0)
    assert tuple(bot.manual_move_vector) == (0.0, 0.0)
    await bot.set_move_vector(-0.25, 0.75)
    return bot.manual_move_vector
""")
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [-0.25, 0.75])

    async def test_movement_prediction_switch_crosses_the_worker(self):
        await test_scheduled_input.ScheduledInputTests().prepare_stationary_jump(self.bot, self.wire)
        run = await self.start("""
import asyncio

async def main(bot):
    await bot.wait_for_position_sync()
    await bot.wait_ticks(3)
    assert bot.movement_prediction_enabled
    await bot.set_movement_prediction_enabled(False)
    assert not bot.movement_prediction_enabled
    submitted, steps = [], []
    landings = asyncio.Queue()
    stop_input = bot.subscribe_movement_inputs(submitted.append)
    stop_steps = bot.subscribe_prediction_steps(steps.append)
    stop_landings = bot.subscribe_predicted_landings(landings.put_nowait)
    waiting = asyncio.create_task(bot.wait_for_prediction_steps(2, timeout=3))
    try:
        await bot.wait_ticks(4)
        assert not waiting.done() and not steps and landings.empty()
        assert submitted and all(frame.pos_delta == [0, 0, 0] for frame in submitted)
        try:
            await bot.jump()
        except RuntimeError as error:
            assert "prediction is disabled" in str(error)
        else:
            raise AssertionError("jump")
        paused_tick = submitted[-1].client_tick
        await bot.set_movement_prediction_enabled(True)
        resumed = await waiting
        assert resumed.input_tick == steps[1].input_tick and steps[0].input_tick > paused_tick
        launch = await bot.jump()
        landing = await asyncio.wait_for(landings.get(), 3)
        assert landing.jump_tick == launch
        return [paused_tick, resumed, landing]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        stop_landings()
        stop_steps()
        stop_input()
""")
        result = await self.completed(run)
        self.assertEqual(result["state"], "succeeded", result)
        paused_tick, resumed, landing = result["result"]
        self.assertGreater(resumed["input_tick"], paused_tick)
        self.assertGreater(landing["jump_tick"], resumed["input_tick"])
        self.assertEqual(landing["landing_tick"], landing["jump_tick"] + 11)

    async def test_scripts_can_hold_read_and_clear_manual_controls(self):
        run = await self.start("""
async def main(bot):
    await bot.set_control_state("forward", True)
    await bot.set_control_state("back", True)
    assert bot.get_control_state("forward") and bot.get_control_state("back")
    assert tuple(bot.manual_move_vector) == (0, 0)
    await bot.set_control_state("back", False)
    await bot.set_control_state("sprint", True)
    await bot.clear_control_states()
    return [bot.get_control_state(key) for key in ("forward", "back", "sprint")]
""")
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [False, False, False])
        flags = self.bot.protocol.binding.PlayerAuthInputPacket.InputData
        frames = [set(frame.input_data) for frame in self.wire.sent]
        self.assertTrue(any({flags.UP, flags.START_SPRINTING, flags.SPRINT_DOWN} <= frame for frame in frames))
        self.assertTrue(any(flags.STOP_SPRINTING in frame and flags.SPRINT_DOWN not in frame for frame in frames))

    async def test_horse_input_crosses_the_worker_and_requires_a_driver_seat(self):
        rejected = await self.completed(await self.start('async def main(bot): await bot.set_horse_input("forward")'))
        self.assertEqual(rejected["state"], "failed", rejected)
        self.assertEqual(rejected["error"]["error_type"], "RuntimeError")
        self.assertIn("driver seat", rejected["error"]["message"])

        b = self.bot.protocol.binding
        flags = (1 << b.ActorFlags.TAMED) | (1 << b.ActorFlags.SADDLED)
        horse = b.AddActorPacket(entity_id=-4001, runtime_id=50, actor_type="minecraft:horse",
                                 pos=b.Vec3(x=.5, y=100, z=.5),
                                 data=b.SynchedActorData.CopyableDataList(data=[
                                     b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=flags)),
                                 ]), links=[b.ActorLink(a=-4001, b=1, type=b.ActorLinkType.RIDING)])
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, horse)
        start = len(self.wire.sent)
        final = await self.completed(await self.start("""
async def main(bot):
    await bot.set_horse_input("forward")
    await bot.wait_ticks(4)
    await bot.set_horse_input(direction="backward", strafe="left")
    await bot.wait_ticks(4)
    await bot.set_horse_input(strafe="right")
    await bot.wait_ticks(4)
    await bot.set_horse_input("forward", strafe="right")
    await bot.wait_ticks(4)
    await bot.set_horse_input()
    await bot.wait_ticks(4)
    return "released"
"""))
        self.assertEqual((final["state"], final["result"]), ("succeeded", "released"), final)
        phases = []
        directions = b.PlayerAuthInputPacket.InputData
        for frame in self.wire.sent[start:]:
            if not isinstance(frame, b.PlayerAuthInputPacket):
                continue
            axes = (frame.move.x, frame.move.y)
            for vector in (frame.move, frame.analog_move_vector, frame.raw_move_vector):
                self.assertEqual((vector.x, vector.y), axes)
            self.assertEqual(directions.UP in frame.input_data, axes[1] > 0)
            self.assertEqual(directions.DOWN in frame.input_data, axes[1] < 0)
            self.assertEqual(directions.LEFT in frame.input_data, axes[0] > 0)
            self.assertEqual(directions.RIGHT in frame.input_data, axes[0] < 0)
            self.assertIsNone(frame.client_predicted_vehicle)
            if not phases or phases[-1] != axes:
                phases.append(axes)
        if phases and phases[0] == (0, 0):
            del phases[0]
        self.assertEqual(phases, [(0, 1), (1, -1), (-1, 0), (-1, 1), (0, 0)])

    async def test_position_observation_returns_one_detached_snapshot(self):
        await self.bot.close()
        scheduled = test_scheduled_input.ScheduledInputTests()
        wire = await scheduled.join(self.bot)
        run = await self.start("""
import asyncio

async def main(bot):
    assert bot.position_observation is None
    try:
        bot.position_observation = None
    except AttributeError:
        pass
    else:
        raise AssertionError("position observation should be read-only")
    print("waiting for the first report")
    await bot.wait_for_position_sync()
    original = bot.position_observation
    print("first report read")
    while (updated := bot.position_observation).sequence == original.sequence:
        await asyncio.sleep(0)
    return [original, updated]
""")
        await self.wait_for(run, lambda result: "waiting for the first report" in self.text(result))
        scheduled.teleport(wire, (0.5, 101.5, 0.5))
        await self.wait_for(run, lambda result: "first report read" in self.text(result))
        b = self.bot.protocol.binding
        await scheduled.observe(self.bot, wire, b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=2.5, y=101.5, z=0.5)))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [
            {"position": [0.5, 101.5, 0.5], "source": "MovePlayer", "sequence": 1},
            {"position": [2.5, 101.5, 0.5], "source": "ServerPlayerPostMovePosition", "sequence": 2},
        ])

    async def test_look_at_and_wait_preserves_tick_none_timeout_and_cancellation(self):
        await self.bot.close()
        clock = test_scheduled_input.ManualClock()
        with clock.patch_scheduler():
            wire = await test_scheduled_input.ScheduledInputTests().join(self.bot, position=(0.5, 101.62, 0.5))
            await self.bot.wait_for_position_sync()
            gate = asyncio.Event()
            wire.before_send = gate.wait
            try:
                run = await self.start("""
import asyncio

async def main(bot):
    x, y, z = await bot.wait_for_position_sync()
    first = asyncio.create_task(bot.look_at_and_wait((x + 2, y, z), timeout=None))
    while tuple(bot.rotation) != (0, -90):
        await asyncio.sleep(0)
    await bot.set_rotation(0, -45)
    superseded = await first

    try:
        await bot.look_at_and_wait((x, y, z + 2), timeout=0)
    except TimeoutError as error:
        timed_out = type(error).__name__
    else:
        raise AssertionError("the look unexpectedly completed without a frame")
    assert tuple(bot.rotation) == (0, 0)

    pending = asyncio.create_task(bot.look_at_and_wait((x - 2, y, z), timeout=None))
    while tuple(bot.rotation) != (0, 90):
        await asyncio.sleep(0)
    pending.cancel("worker cancelled look")
    try:
        await pending
    except asyncio.CancelledError as error:
        cancelled = [type(error).__name__, str(error)]
    else:
        raise AssertionError("the cancelled look unexpectedly returned")
    assert tuple(bot.rotation) == (0, 90)

    head_errors = []
    for look in (bot.look_at, bot.look_at_and_wait):
        try:
            await look((x, y, z + 2), source="head")
        except RuntimeError as error:
            head_errors.append(str(error))
        else:
            raise AssertionError("head origin unexpectedly available")
    assert tuple(bot.rotation) == (0, 90)

    tick = await bot.look_at_and_wait((x + 2, y - 2, z), source="input", timeout=5)
    return dict(superseded=superseded, timed_out=timed_out, cancelled=cancelled, tick=tick, head_errors=head_errors)
""")
                await self.wait_for(run, lambda _: self.bot.rotation == (45, -90))
                await clock.wake_at(50)
                self.assertEqual(wire.sent, [])
                self.assertEqual((await self.scripts.observe_script(run))["state"], "running")
                gate.set()
                final = await self.completed(run)
                frame, = wire.sent
                self.assertEqual((frame.rot.x, frame.rot.y), (45, -90))
                self.assertEqual(final["state"], "succeeded", final)
                self.assertEqual(final["result"], {
                    "superseded": None, "timed_out": "TimeoutError",
                    "cancelled": ["CancelledError", "worker cancelled look"], "tick": frame.client_tick,
                    "head_errors": ["observed head position is unavailable"] * 2,
                })
            finally:
                gate.set()
                await self.bot.close()

    async def test_gradual_aim_methods_submit_through_the_resident_input_stream(self):
        await self.bot.close()
        clock = test_scheduled_input.ManualClock()
        with clock.patch_scheduler():
            wire = await test_scheduled_input.ScheduledInputTests().join(self.bot, position=(0.5, 101.62, 0.5))
            try:
                run = await self.start("""
async def main(bot):
    x, y, z = await bot.wait_for_position_sync()
    first = await bot.set_rotation_and_wait(0, 90, max_step=(10, 30))
    print("absolute turn submitted")
    second = await bot.look_at_and_wait((x, y, z + 2), max_step=(10, 45), source="input")
    return [first, second]
""")
                await self.wait_for(run, lambda _: self.bot._movement._look_submission is not None)
                for ms in (50, 100, 150):
                    await clock.wake_at(ms)
                await self.wait_for(run, lambda status: "absolute turn submitted" in self.text(status)
                                    and self.bot._movement._look_submission is not None)
                for ms in (200, 250):
                    await clock.wake_at(ms)
                final = await self.completed(run)
                self.assertEqual(final["state"], "succeeded", final)
                self.assertEqual([(frame.rot.x, frame.rot.y) for frame in wire.sent],
                                 [(0, 30), (0, 60), (0, 90), (0, 45), (0, 0)])
                self.assertEqual(final["result"], [wire.sent[2].client_tick, wire.sent[4].client_tick])
            finally:
                await self.bot.close()

    async def test_queries_actions_and_streams_use_the_resident_connection(self):
        await self.update_block((1, 100, 2), 42)
        await self.update_block((1, 100, 3), 8)
        script = """
import logging
import os
import sys

async def main(bot, expected_host_pid, label):
    assert os.getpid() != expected_host_pid
    assert bot.player_id == 1
    block = bot.observed_block((1, 100, 2))
    assert block.runtime_id == 42
    candle = bot.observed_block_state((1, 100, 3))
    assert candle.name == 'minecraft:blue_candle' and candle.light_emission == 9
    assert candle.light_filter == 0
    print('first', label)
    logging.warning('script log')
    sys.stderr.write('script stderr')
    await bot.wait_ticks(4)
    await bot.send_chat(label)
    print('second', label)
    return {'player_id': bot.player_id, 'block': block.runtime_id, 'position': block.position}
"""
        run = await self.start(script, args=[os.getpid(), "fixture chat"])
        initial = await self.scripts.observe_script(run)
        self.assertEqual(initial["output"], [])
        observed = await self.wait_for(run, lambda status: bool(self.text(status, "stderr")))
        self.assertEqual(observed["state"], "running")
        self.assertEqual(self.text(observed), "first fixture chat\n")
        self.assertIn("script log", self.text(observed, "log"))
        self.assertEqual(self.text(observed, "stderr"), "script stderr")
        await self.completed(run)
        final = await self.scripts.observe_script(run, observed["cursor"])
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], {"player_id": 1, "block": 42, "position": [1, 100, 2]})
        self.assertEqual(self.text(final), "second fixture chat\n")
        self.assertTrue(any(isinstance(packet, self.bot.protocol.binding.TextPacket)
                            and packet.body.message == "fixture chat" for packet in self.wire.sent))

    async def test_block_light_uses_host_terrain_and_preserves_zero_and_unknown(self):
        from test_block_light import AIR, STONE

        target = (1, 100, 3)
        neighbors = ((0, 100, 3), (2, 100, 3), (1, 99, 3), (1, 101, 3), (1, 100, 2), (1, 100, 4))
        await self.update_block(target, AIR[0])
        await self.update_block(target, AIR[0], layer=1)
        for position in neighbors:
            await self.update_block(position, STONE[0])
            await self.update_block(position, AIR[0], layer=1)
        expected = [self.bot.block_light(target), self.bot.block_light((1, 100, 5))]
        self.assertEqual(expected, [0, None])
        sent = len(self.wire.sent)
        run = await self.start("""
import os

async def main(bot, host_pid):
    assert os.getpid() != host_pid
    light = bot.block_light([1, 100, 3])
    assert type(light) is int
    assert bot.block_light((1, 100, 3)) == light
    assert bot.block_light([1.0, 100, 3]) is None
    assert bot.block_light([True, 100, 3]) is None
    assert bot.block_light([1, 100]) is None
    try:
        bot.block_light()
    except TypeError as error:
        assert 'position' in str(error)
    else:
        raise AssertionError('expected the missing position error')
    return [light, bot.block_light(position=[1, 100, 5])]
""", args=[os.getpid()])
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], expected)
        b = self.bot.protocol.binding
        self.assertEqual([type(packet).__name__ for packet in self.wire.sent[sent:]
                          if not isinstance(packet, b.PlayerAuthInputPacket)], [])

    async def test_sky_light_uses_resident_terrain_and_preserves_zero_and_unknown(self):
        from test_block_light import STONE

        b = self.bot.protocol.binding
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=19, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        await self.update_block((7, 319, 8), STONE[0])
        expected = [self.bot.sky_light(point) for point in ((6, 319, 8), (7, 319, 8), (32, 319, 8))]
        self.assertEqual(expected, [15, 0, None])
        sent = len(self.wire.sent)
        run = await self.start("""
async def main(bot):
    exposed = bot.sky_light([6, 319, 8])
    blocked = bot.sky_light(position=(7, 319, 8))
    unknown = bot.sky_light((32, 319, 8))
    assert type(exposed) is int and type(blocked) is int and unknown is None
    assert bot.sky_light([False, 319, 8]) is None
    try:
        bot.sky_light()
    except TypeError as error:
        assert 'position' in str(error)
    else:
        raise AssertionError('expected the missing position error')
    return [exposed, blocked, unknown]
""")
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], expected)
        self.assertEqual([packet for packet in self.wire.sent[sent:]
                          if not isinstance(packet, b.PlayerAuthInputPacket)], [])

    async def test_can_see_block_uses_resident_terrain_and_preserves_three_results(self):
        from test_block_light import STONE

        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()
        fixture.teleport(self.wire, (6.5, 101.62, 8.5))
        await fixture.observe(self.bot, self.wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        await self.update_block((8, 101, 8), STONE[0])
        rotation = self.bot.rotation
        sent = len(self.wire.sent)
        run = await self.start("""
async def main(bot):
    visible = bot.can_see_block([7, 101, 8])
    blocked = bot.can_see_block(position=(10, 101, 8))
    unknown = bot.can_see_block((20, 101, 8))
    assert visible is True and blocked is False and unknown is None
    return [visible, blocked, unknown]
""")
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [True, False, None])
        self.assertEqual(self.bot.rotation, rotation)
        self.assertEqual([packet for packet in self.wire.sent[sent:]
                          if not isinstance(packet, b.PlayerAuthInputPacket)], [])

    async def test_block_ray_sources_pass_through_the_script_entry_points(self):
        from test_block_light import STONE

        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()
        fixture.teleport(self.wire, (6.5, 101.62, 8.5))
        await fixture.observe(self.bot, self.wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        await self.update_block((8, 101, 8), STONE[0])
        await self.bot.set_rotation(0, -90)
        sent = len(self.wire.sent)
        final = await self.completed(await self.start("""
async def main(bot):
    facing = bot.raycast_block(source='input', max_distance=3)
    towards = bot.raycast_block_towards(point=[10, 101.62, 8.5], source='input', max_distance=3)
    head_facing = bot.raycast_block(source='head', max_distance=3)
    head_towards = bot.raycast_block_towards([10, 101.62, 8.5], source='head', max_distance=3)
    for result in (facing, towards):
        assert (result.status, tuple(result.position), result.face) == ('hit', (8, 101, 8), 4), repr(result)
        assert abs(result.distance - 1.5) < 0.00001, repr(result)
    assert head_facing.status == head_towards.status == 'unknown', repr((head_facing, head_towards))
    return [facing.status, towards.status, head_facing.status, head_towards.status]
"""))
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], ["hit", "hit", "unknown", "unknown"])
        self.assertEqual(self.bot.rotation, (0, -90))
        self.assertEqual([packet for packet in self.wire.sent[sent:]
                          if not isinstance(packet, b.PlayerAuthInputPacket)], [])

    async def test_world_entity_interaction_uses_the_resident_connection(self):
        b = self.bot.protocol.binding
        await test_scheduled_input.ScheduledInputTests().observe(
            self.bot, self.wire, b.AddActorPacket(
                entity_id=42, runtime_id=77, actor_type="minecraft:armor_stand",
                pos=b.Vec3(x=2.5, y=100, z=0.5),
            ),
        )
        script = """
async def main(bot):
    result = await bot.interact_entity_at(77, position=(2.625, 100.375, 0.125))
    return {"interaction": result}
"""
        status = await self.completed(await self.start(script))
        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], {"interaction": None})
        txn, = [packet.variant_transaction for packet in self.wire.sent
                if isinstance(packet, b.InventoryTransactionPacket)]
        self.assertEqual((txn.runtime_id, txn.action_type.name), (77, "INTERACT"))
        self.assertEqual((txn.hit_pos.x, txn.hit_pos.y, txn.hit_pos.z), (2.625, 100.375, 0.125))

    async def test_command_output_preserves_ordered_packet_fields_and_zero_success(self):
        b = self.bot.protocol.binding
        data = ' \n{"键":"猫 🌱","accent":"e\u0301"} '
        cases = [
            ("/list", b.CommandOutputType.ALL_OUTPUT, 1, None, "",
             [("commands.players.list", True, ["1", "7"]),
              ("commands.players.list.names", True, ["ScriptFixture"])]),
            ("/packstack bogus verbose", b.CommandOutputType.DATA_SET, 0, data, "応答",
             [("commands.generic.syntax", False, ["", "猫", "e\u0301", "🌱", " verbose"]),
              ("commands.generic.unknown", False, [])]),
            ("/help", b.CommandOutputType.SILENT, 1, None, "",
             [("commands.help.header", True, ["1", "3"]),
              ("commands.help.header", True, ["1", "3"])]),
            ("/help", b.CommandOutputType.NONE, 0, None, "", []),
        ]
        requests = []
        send = self.wire.send

        async def respond(batch):
            await send(batch)
            request = self.wire.sent[-1]
            if not isinstance(request, b.CommandRequestPacket):
                return
            command, kind, success_count, opaque_data, request_id, messages = cases[len(requests)]
            self.assertEqual(request.command, command)
            requests.append(request)
            self.wire.push(b.CommandOutputPacket(
                origin_data=b.CommandOriginData(type=b.CommandOriginType.PLAYER, uuid=request.origin.uuid,
                                                request_id=request_id, player_id=0),
                output=b.CommandOutput(type=kind, success_count=success_count, data=opaque_data, messages=[
                    b.CommandOutputMessage(message_id=message_id, successful=successful, params=params)
                    for message_id, successful, params in messages
                ]),
            ))
            if len(requests) == len(cases):
                self.wire.push(b.TextPacket(body=b.TextPacket.AuthorAndMessage(
                    type=b.TextPacketType.CHAT, author="Fixture", message="command output barrier",
                )))

        script = """
import asyncio

async def main(bot):
    seen = []
    barrier = asyncio.Event()

    def record(event):
        if event.kind == "command":
            seen.append([event.author, event.translation_key, event.params])
        elif event.message == "command output barrier":
            barrier.set()

    unsubscribe = bot.subscribe_chat(record)
    try:
        await bot.execute_command_output("expired", timeout=0)
    except TimeoutError:
        pass
    else:
        raise AssertionError("nonpositive timeout should fail")
    replies = []
    for command in ("list", "/packstack bogus verbose", "help", "help"):
        reply = await bot.execute_command_output(command, timeout=3)
        assert isinstance(reply.origin_data.uuid, str)
        assert not hasattr(reply, "ID")
        assert all(not hasattr(message, "raw_message") for message in reply.output.messages)
        replies.append(reply)
    await asyncio.wait_for(barrier.wait(), 3)
    unsubscribe()
    return {"typed": replies, "chat": seen}
"""
        with patch.object(self.wire, "send", side_effect=respond):
            observed = await self.completed(await self.start(script))

        self.assertEqual(observed["state"], "succeeded", observed)
        self.assertEqual([request.command for request in requests], [case[0] for case in cases])
        self.assertEqual(len({request.origin.uuid for request in requests}), len(cases))
        expected = [
            {"origin_data": {"type": "PLAYER", "uuid": str(request.origin.uuid), "request_id": request_id,
                             "player_id": 0},
             "output": {"type": kind.name, "success_count": success_count, "data": opaque_data,
                        "messages": [{"message_id": message_id, "successful": successful, "params": params}
                                     for message_id, successful, params in messages]}}
            for request, (_, kind, success_count, opaque_data, request_id, messages) in zip(requests, cases, strict=True)
        ]
        self.assertEqual(observed["result"], {
            "typed": expected,
            "chat": [[None, key, params] for *_, messages in cases for key, _, params in messages],
        })

    async def test_form_reply_encoding_failure_leaves_the_script_usable(self):
        b = self.bot.protocol.binding
        scheduled = test_scheduled_input.ScheduledInputTests()
        frames = (
            json.dumps({"type": "modal", "content": "large form " + "x" * _MAX_FRAME}),
            '{"type":"modal","content":1e999}',
            '{"type":"modal","content":"usable form"}',
        )
        for form_id, frame in enumerate(frames, 1):
            await scheduled.observe(self.bot, self.wire, b.ModalFormRequestPacket(form_id=form_id, form_json=frame))
        run = await self.start("""
async def main(bot):
    for form_id in (1, 2):
        try:
            bot.get_pending_form(form_id)
        except ValueError as error:
            assert len(str(error)) < 200 and 'large form' not in str(error)
        else:
            raise AssertionError(f'expected an encoding error for form {form_id}')
    assert bot.get_pending_form(3)['form']['content'] == 'usable form'
    return bot.get_tick()
""")
        report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertIsInstance(report["result"], int)

    async def test_oversized_error_reply_has_a_bounded_fallback(self):
        with patch.object(self.bot, "send_chat", side_effect=ValueError("oversized detail " + "x" * _MAX_FRAME)):
            run = await self.start("""
async def main(bot):
    try:
        await bot.send_chat('fixture')
    except ValueError as error:
        assert len(str(error)) < 200 and 'oversized detail' not in str(error)
        return bot.get_tick()
""")
            report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertIsInstance(report["result"], int)

    async def test_file_and_keyword_arguments_are_pinned_at_admission(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".test-script-") as directory:
            script = Path(directory) / "fixtures.py"
            script.write_bytes(b"# coding: latin-1\nasync def main(bot, *, value):\n    return ['\xe9', value]\n")
            args = {"value": ["original"]}
            run = await self.start(path=str(script.relative_to(Path.cwd())), args=args)
            script.write_text("async def main(bot, *, value): return ['changed', value]", encoding="utf-8")
            args["value"][0] = "modified"
            result = await self.completed(run)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"], ["é", ["original"]])

    async def test_navigation_goals_and_plan_are_structured_gameplay_values(self):
        await self.bot.wait_for_position_sync()
        for x in range(-1, 2):
            for z in range(-1, 2):
                await self.update_block((x, 99, z), 3317)
                for y in (100, 101):
                    await self.update_block((x, y, z), 18894)
                    await self.update_block((x, y, z), 18894, layer=1)
        run = await self.start("""
from endpilot import AllGoal, FootGoal, NavigationCosts, NavigationRules, XZGoal

async def main(bot):
    rules = NavigationRules(search_radius=1, vertical_radius=0, costs=NavigationCosts(walk=1.5))
    goal = AllGoal((FootGoal((1, 100, 0)), XZGoal((1, 0))))
    found = bot.plan_navigation(goal, rules=rules)
    unresolved = bot.plan_navigation(FootGoal((5, 100, 0)), rules=rules)
    return {'position': found.goal.goals[0].position, 'endpoint': found.endpoint, 'status': found.status,
            'cost': [found.cost.numerator, found.cost.denominator], 'walk': found.rules.costs.walk,
            'unresolved': [unresolved.status, unresolved.cost]}
""")
        result = await self.completed(run)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"], {"position": [1, 100, 0], "endpoint": [1, 100, 0], "status": "found",
                                            "cost": [3, 2], "walk": 1.5, "unresolved": ["unknown", None]})

    async def test_conditional_navigation_plan_projects_edits_and_passages_and_decodes_rules(self):
        from endpilot import AllGoal, FootGoal, NavigationEdit, NavigationPassage, NavigationPlan, NavigationResult, NavigationRules, XZGoal

        start, end = (0, 100, 0), (2, 100, 0)
        target = (1, 100, 0)
        expected_goal = AllGoal((FootGoal(end), XZGoal((2, 0))))
        expected_rules = NavigationRules(max_digs=1, max_placements=2, dig_blocks=("minecraft:stone",),
                                         support_block="minecraft:cobblestone", open_passages=(target,))

        def plan(goal, *, rules):
            self.assertEqual((goal, rules), (expected_goal, expected_rules))
            return NavigationPlan(goal, rules, 0, start, "found", (start, target, end), edits=(
                NavigationEdit("dig", start, target, "minecraft:stone"),
                NavigationEdit("place", target, (2, 99, 0), "minecraft:cobblestone"),
            ), passages=(NavigationPassage(start, target, (1832207010, 2887513581)),))

        async def navigate(goal, *, rules):
            self.assertEqual((goal, rules), (expected_goal, expected_rules))
            return NavigationResult("rejected", 0, reason="build_permission")

        with (patch.object(self.bot, "plan_navigation", new=plan),
              patch.object(self.bot, "navigate", new=navigate)):
            result = await self.completed(await self.start("""
from endpilot import AllGoal, FootGoal, NavigationRules, XZGoal

async def main(bot):
    goal = AllGoal((FootGoal((2, 100, 0)), XZGoal((2, 0))))
    rules = NavigationRules(max_digs=1, max_placements=2, dig_blocks=("minecraft:stone",),
                            support_block="minecraft:cobblestone", open_passages=((1, 100, 0),))
    plan = bot.plan_navigation(goal, rules=rules)
    result = await bot.navigate(goal, rules=rules)
    return {"edits": [[edit.kind, edit.stance, edit.position, edit.block_name] for edit in plan.edits],
            "passages": [[action.stance, action.position, action.runtime_ids] for action in plan.passages],
            "outcome": [result.status, result.reason]}
"""))
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"], {
            "edits": [
                ["dig", [0, 100, 0], [1, 100, 0], "minecraft:stone"],
                ["place", [1, 100, 0], [2, 99, 0], "minecraft:cobblestone"],
            ],
            "outcome": ["rejected", "build_permission"],
            "passages": [[[0, 100, 0], [1, 100, 0], [1832207010, 2887513581]]],
        })

    async def test_errors_and_path_validation(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            await self.start()
        with tempfile.NamedTemporaryFile() as outside:
            with self.assertRaisesRegex(ValueError, "under the workspace"):
                await self.start(path=outside.name)
        for source, name, message in (
            ("def main(bot): pass", "TypeError", "async main"),
            ("def x(:", "SyntaxError", "invalid syntax"),
            ("async def main(bot): raise ValueError('script error')", "ValueError", "script error"),
            ("async def main(bot): raise SystemExit('script exit')", "SystemExit", "script exit"),
        ):
            with self.subTest(name=name, message=message):
                failed = await self.completed(await self.start(source))
                self.assertEqual(failed["state"], "failed", failed)
                self.assertEqual(failed["error"]["error_type"], name)
                self.assertIn(message, failed["error"]["message"])

    async def test_supported_sdk_errors_keep_types_and_only_public_attributes(self):
        sleep = SleepRejected("tile.bed.notSafe")
        sleep.secret = "fixture-only"
        partial = RuntimeError("collection fixture failed")
        partial.collection_progress = BlockCollectionBatch(0, ((2, 100, 3),), (),
                                                           BlockCollection((2, 100, 3), "inventory_unconfirmed", None))
        with (
            patch.object(self.bot, "sleep", side_effect=sleep),
            patch.object(self.bot, "mine_block", side_effect=MiningFaceUnavailable("no_sample")),
            patch.object(self.bot, "collect_targets", side_effect=partial),
        ):
            run = await self.start("""
from endpilot.beds import SleepRejected
from endpilot.blocks import MiningFaceUnavailable

async def main(bot):
    values = []
    try:
        await bot.sleep((2, 100, 3))
    except SleepRejected as error:
        assert not hasattr(error, 'secret')
        values.append([type(error).__name__, error.translation_key, str(error)])
    try:
        await bot.mine_block((2, 100, 3), face=None)
    except MiningFaceUnavailable as error:
        values.append([type(error).__name__, error.status, str(error)])
    try:
        await bot.collect_targets([(2, 100, 3)])
    except RuntimeError as error:
        values.append([type(error).__name__, error.collection_progress.active.position,
                       error.collection_progress.active.status, str(error)])
    return values
""")
            report = await self.completed(run)
            failed = await self.completed(await self.start("async def main(bot): await bot.sleep((2, 100, 3))"))
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [
            ["SleepRejected", "tile.bed.notSafe", "tile.bed.notSafe"],
            ["MiningFaceUnavailable", "no_sample", "automatic mining face unavailable: no_sample"],
            ["RuntimeError", [2, 100, 3], "inventory_unconfirmed", "collection fixture failed"],
        ])
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(failed["error"], {"error_type": "SleepRejected", "message": "tile.bed.notSafe",
                                          "attributes": {"translation_key": "tile.bed.notSafe"}})

    async def test_collection_storage_preflight_flag_crosses_the_worker_for_each_collection_method(self):
        self.enterContext(test_scheduled_input.ManualClock().patch_scheduler())
        before = len(self.wire.sent)
        b = self.bot.protocol.binding
        dirt = 13
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=dirt, name="minecraft:dirt"), b.ItemData(id=4, name="minecraft:cobblestone"),
        ]))
        decode = _mcp_scripts._collection_storage
        received = []

        def observe_storage(value):
            storage = decode(value)
            received.append((value["fields"]["item"], storage))
            return storage

        with patch.object(_mcp_scripts, "_collection_storage", observe_storage):
            run = await self.start("""
from endpilot import CollectionStorage

async def main(bot, item_id):
    entries = (
        lambda storage: bot.collect_targets([(1, 100, 3)], count=0, storage=storage),
        lambda storage: bot.collect_by_count('minecraft:netherite_block', item_id=item_id, count=1, storage=storage),
        lambda storage: bot.collect_vein_by_count((70, 100, 70), item_id=item_id, count=1, storage=storage),
    )
    chest, backup = (1, 100, 4), (1, 100, 5)

    def authorization(item, **options):
        return CollectionStorage(chest, item, inventory_slots=range(2, 4), chest_slots=range(0, 2),
                                 additional_positions=(backup,), **options)

    for entry in entries:
        for item in (item_id, 'minecraft:dirt', ('minecraft:cobblestone', item_id)):
            assert not (await entry(authorization(item))).results
            assert not (await entry(authorization(item, before_dig_when_full=True))).results
        try:
            await entry(authorization((item_id, 'not:a_registered_item'), before_dig_when_full=True))
        except ValueError as error:
            assert 'exact registered' in str(error), str(error)
        else:
            raise AssertionError('storage accepted an unregistered tail member')

    def bounds(start, stop):
        return {'$endpilot': 'range', 'start': start, 'stop': stop, 'step': 1}
    legacy = {'position': chest, 'item': item_id, 'inventory_slots': bounds(2, 4), 'chest_slots': bounds(0, 2),
              'additional_positions': [backup]}
    def record(fields):
        return {'$endpilot': 'record', 'type': 'CollectionStorage', 'fields': fields}
    assert not (await entries[0](record(legacy))).results
    for entry in entries:
        try:
            await entry(record(legacy | {'item': [item_id, True]}))
        except (TypeError, ValueError):
            pass
        else:
            raise AssertionError('storage accepted a boolean tail member')
    for invalid in (1, 0, 'true', None, []):
        for entry in entries:
            try:
                await entry(record(legacy | {'before_dig_when_full': invalid}))
            except (TypeError, ValueError) as error:
                assert 'before_dig_when_full' in str(error), str(error)
            else:
                raise AssertionError('storage accepted a non-bool flag')
    return 'validated'
""", args=[dirt])
            finished = await self.completed(run)
        self.assertEqual(finished["state"], "succeeded", finished)
        self.assertEqual(finished["result"], "validated")
        per_entry = [
            (item, flag)
            for item in (dirt, "minecraft:dirt", ("minecraft:cobblestone", dirt))
            for flag in (False, True)
        ] + [((dirt, "not:a_registered_item"), True)]
        expected = per_entry * 3 + [(dirt, False)]
        self.assertEqual([raw for raw, _ in received],
                         [list(item) if type(item) is tuple else item for item, _ in expected])
        self.assertEqual([storage for _, storage in received], [
            CollectionStorage((1, 100, 4), item, inventory_slots=range(2, 4), chest_slots=range(0, 2),
                              additional_positions=((1, 100, 5),), before_dig_when_full=flag)
            for item, flag in expected
        ])
        self.assertIsNone(self.bot.open_window)
        self.assertEqual(self.wire.sent[before:], [])

    async def test_collection_storage_preflight_keeps_ordered_same_chest_attempts_in_worker_results(self):
        target, chest = (1, 100, 3), (1, 100, 4)
        complete = CollectionStorageResult("complete", RangeTransferResult(
            64, (RangeTransferStep(2, 0, 64, 64, -1, "SUCCESS"),), "complete",
        ))
        uncertain = CollectionStorageResult("unconfirmed", RangeTransferResult(
            64, (RangeTransferStep(3, 1, 64, None, -3, None),), "unconfirmed",
        ))
        attempt = BlockCollection(target, "storage_unconfirmed", None, storage_attempt=uncertain,
                                  storage_attempts=((chest, complete), (chest, uncertain)))
        last = BlockCollectionBatch(0, (target,), (attempt,))
        entered = asyncio.Event()

        async def result(positions, *, storage):
            self.assertTrue(storage.before_dig_when_full)
            self.assertEqual(storage.position, chest)
            if positions == (target,):
                return last
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as error:
                error.collection_progress = BlockCollectionBatch(0, (target,), (), active=attempt)
                raise

        script = """
import asyncio
import os
from endpilot import CollectionStorage

async def main(bot, mode, host_pid):
    assert os.getpid() != host_pid
    storage = CollectionStorage((1, 100, 4), "minecraft:dirt", inventory_slots=range(2, 4),
                                chest_slots=range(0, 2), before_dig_when_full=True)
    target = (1, 100, 3) if mode != 'pending' else (1, 100, 6)
    if mode == 'normal':
        return await bot.collect_targets([target], storage=storage)
    if mode == 'settled':
        channel = bot._channel
        start = channel.start
        replies = []
        def capture(*args, **kwargs):
            started = start(*args, **kwargs)
            replies.append(started[1])
            return started
        channel.start = capture
    collecting = asyncio.create_task(bot.collect_targets([target], storage=storage))
    await asyncio.sleep(0)
    if mode == 'settled':
        assert 'value' in replies[0].result(timeout=5)
    else:
        await bot.wait_for_inventory_item_count(999, 1)
    collecting.cancel(mode + ' storage cancellation')
    try:
        await collecting
    except asyncio.CancelledError as error:
        progress = error.collection_progress
        row = progress.active if mode == 'pending' else progress.results[0]
        assert [current.transfer.confirmed_count for _, current in row.storage_attempts] == [64, 0]
        raise
"""
        def check_attempt(row):
            self.assertEqual(row["status"], "storage_unconfirmed")
            self.assertEqual([position for position, _ in row["storage_attempts"]], [list(chest)] * 2)
            transfers = [entry["transfer"] for _, entry in row["storage_attempts"]]
            self.assertEqual([entry["confirmed_count"] for entry in transfers], [64, 0])
            self.assertEqual([entry["steps"] for entry in transfers], [
                [{"source_slot": 2, "destination_slot": 0, "requested": 64, "confirmed": 64,
                  "request_id": -1, "verdict": "SUCCESS"}],
                [{"source_slot": 3, "destination_slot": 1, "requested": 64, "confirmed": None,
                  "request_id": -3, "verdict": None}],
            ])
            self.assertEqual(row["storage_attempt"], row["storage_attempts"][1][1])

        with patch.object(self.bot, "collect_targets", result):
            normal = await self.completed(await self.start(script, args=["normal", os.getpid()]))
            self.assertEqual(normal["state"], "succeeded", normal)
            check_attempt(normal["result"]["results"][0])

            settled = await self.completed(await self.start(script, args=["settled", os.getpid()]))
            self.assertEqual(settled["state"], "failed", settled)
            self.assertEqual(settled["error"]["message"], "settled storage cancellation")
            self.assertEqual(settled["error"]["attributes"]["collection_progress"], normal["result"])

            run = await self.start(script, args=["pending", os.getpid()])
            await asyncio.wait_for(entered.wait(), 7)
            b = self.bot.protocol.binding
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, b.InventorySlotPacket(
                inventory_id=b.ContainerID.INVENTORY, slot=35,
                item=b.SerializedNetworkItemStackDescriptor(id=999, stack_size=1, net_id_variant=910),
            ))
            pending = await self.completed(run)
        self.assertEqual(pending["state"], "failed", pending)
        self.assertEqual(pending["error"]["error_type"], "CancelledError")
        self.assertEqual(pending["error"]["message"], "pending storage cancellation")
        progress = pending["error"]["attributes"]["collection_progress"]
        self.assertEqual(progress["results"], [])
        check_attempt(progress["active"])
        self.assertFalse(self.wire.closed)

    async def test_script_can_stop_another_mining_call_and_catch_mining_aborted(self):
        await self.update_block((1, 100, 0), 42)
        run = await self.start("""
import asyncio
from endpilot import MiningAborted

async def main(bot):
    mining = asyncio.create_task(bot.mine_block((1, 100, 0), face=4, timeout=4))
    async with asyncio.timeout(2):
        while bot.mining_target is None:
            await asyncio.sleep(0.01)
    released = await bot.stop_mining()
    try:
        await mining
    except MiningAborted as error:
        return [type(error).__name__, released]
""")
        report = await self.completed(run)
        actions = [(packet.client_tick, [action.player_action_type.name for action in packet.player_block_actions])
                   for packet in self.wire.sent if getattr(packet, "player_block_actions", None)]
        start, release = actions
        self.assertEqual(start[1], ["START_DESTROY_BLOCK"])
        self.assertEqual(release[1], ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], ["MiningAborted", release[0]])

    async def test_world_time_and_entity_properties_are_projected_as_snapshots(self):
        clocks = (WorldClock(1, "minecraft:overworld", 120_001, False),)
        world_time = WorldTime(daylight_ticks=48_123, clocks=clocks)
        entities = (EntityState(1, 2, "minecraft:sheep", (0, 0, 0), visible_effects_value=404,
                                pitch=-12.25, yaw=0.0, head_yaw=137.75),
                    EntityState(3, 4, "minecraft:sheep", (1, 0, 0), visible_effects_value=0),
                    EntityState(5, 6, "minecraft:villager_v2", (2, 0, 0), trade_tier=1, trade_experience=10),
                    EntityState(7, 8, "minecraft:villager_v2", (3, 0, 0), trade_tier=0))
        with (
            patch.object(Bot, "world_time", new_callable=PropertyMock, return_value=world_time),
            patch.object(Bot, "observed_entities", new_callable=PropertyMock, return_value=entities),
        ):
            run = await self.start("""
async def main(bot):
    time = bot.world_time
    entities = bot.observed_entities
    return [time.daytime, time.day, time.observed_moon_phase,
            [entity.visible_effects_value for entity in entities],
            [entity.visible_effect_ids for entity in entities],
            [[entity.trade_tier, entity.trade_experience] for entity in entities],
            [[entity.pitch, entity.yaw, entity.head_yaw] for entity in entities]]
""")
            report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [
            123, 2, 5, [404, 0, None, None], [[10, 1], [], None, None], [[None, None], [None, None], [1, 10], [0, None]],
            [[-12.25, 0.0, 137.75], [None, None, None], [None, None, None], [None, None, None]],
        ])

    async def test_ability_speeds_are_projected_in_read_and_wait_snapshots(self):
        b = self.bot.protocol.binding
        data = b.SerializedAbilitiesData
        fly, vertical, walk = (1 << bit for bit in (13, 19, 14))
        may_fly, flying = (1 << int(index) for index in (b.AbilitiesIndex.MAY_FLY, b.AbilitiesIndex.FLYING))
        declared = fly | vertical | walk | may_fly | flying
        initial_layer = data.SerializedLayer(serialized_layer=data.SerializedAbilitiesLayer.BASE,
                                             abilities_set=declared, ability_values=may_fly, fly_speed=float("nan"),
                                             vertical_fly_speed=float("inf"), walk_speed=-float("inf"))
        initial = b.UpdateAbilitiesPacket(data=data(target_player=1, layers=[initial_layer]))
        await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, initial)
        run = await self.start("""
import asyncio

async def main(bot):
    can_fly = bot.abilities.may_fly
    original = bot.abilities
    waiting = asyncio.create_task(bot.wait_for_abilities(timeout=3))
    await asyncio.sleep(0)
    bot.get_tick()
    print('abilities waiting')
    return [can_fly, original, await waiting, bot.abilities]
""")
        await self.wait_for(run, lambda status: "abilities waiting\n" in self.text(status))
        layer = data.SerializedLayer(serialized_layer=data.SerializedAbilitiesLayer.BASE,
                                     abilities_set=fly | vertical | may_fly | flying, ability_values=may_fly,
                                     fly_speed=0.0, vertical_fly_speed=-0.75, walk_speed=0.25)
        self.wire.push(b.UpdateAbilitiesPacket(data=data(target_player=1, layers=[layer])))
        report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        original = {"abilities_set": declared, "ability_values": may_fly, "may_fly": True, "flying": False,
                    "fly_speed": None, "vertical_fly_speed": None, "walk_speed": None}
        updated = dict(original, abilities_set=declared & ~walk, fly_speed=0.0, vertical_fly_speed=-0.75)
        self.assertEqual(report["result"], [True, original, updated, updated])

    async def test_column_coverage_carries_sdk_invalidation_for_a_real_range(self):
        run = await self.start("""
import asyncio
from endpilot.blocks import ColumnCoverageInvalidated

async def main(bot):
    waiting = asyncio.create_task(bot.wait_for_column_coverage((2, 3), range(6, 7), timeout=4))
    await asyncio.sleep(0)
    bot.get_tick()
    print('coverage waiting')
    try:
        await waiting
    except ColumnCoverageInvalidated as error:
        return [type(error).__name__, error.reason, str(error)]
""")
        await self.wait_for(run, lambda status: "coverage waiting\n" in self.text(status))
        b = self.bot.protocol.binding
        self.wire.push(b.ChangeDimensionPacket(dimension_id=1, pos=b.Vec3(x=0, y=100, z=0)))
        report = await self.completed(run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], ["ColumnCoverageInvalidated", "dimension_changed",
                                            "column coverage invalidated: dimension_changed"])

    async def test_joint_terrain_coverage_crosses_the_worker_in_mapping_order(self):
        from test_world_observation import WorldObservationTests

        terrain = WorldObservationTests()
        terrain.b = self.bot.protocol.binding
        first, second = (7, 7), (7, 8)
        run = await self.start("""
import asyncio
from types import MappingProxyType

async def main(bot):
    for invalid, error_type in (
        ([((7, 7), range(4, 6))], TypeError),
        ({}, ValueError),
        ({(True, 8): range(4, 5)}, ValueError),
        ({'7,7': range(4, 6)}, ValueError),
        ({(7, 7): [4, 5]}, ValueError),
        ({(7, 7): {'$endpilot': 'range', 'start': 4, 'stop': 6, 'step': 1}}, ValueError),
        ({(7, 7): range(4, 7, 2)}, ValueError),
        ({(7, 7): range(-129, 6)}, ValueError),
    ):
        try:
            await bot.wait_for_terrain_coverage(invalid, timeout=0)
        except error_type:
            pass
        else:
            raise AssertionError('invalid terrain selection accepted')
    columns = MappingProxyType({(7, 8): range(4, 5), (7, 7): range(4, 6)})
    waiting = asyncio.create_task(bot.wait_for_terrain_coverage(columns=columns, timeout=5))
    await asyncio.sleep(0)
    bot.get_tick()
    print('terrain armed', flush=True)
    return await waiting
""")
        await self.wait_for(run, lambda status: "terrain armed\n" in self.text(status))
        waiters = self.bot._blocks._column_waiters
        entry, = waiters[first]
        self.assertIs(waiters[second][0], entry)
        self.assertEqual(len(waiters[second]), 1)
        observe = test_scheduled_input.ScheduledInputTests().observe
        await observe(self.bot, self.wire, terrain.air(4, column=second))
        await observe(self.bot, self.wire, terrain.air(5, column=first, dimension=1))
        await observe(self.bot, self.wire, terrain.air(4, column=first))
        self.assertFalse(entry[1].done())
        await observe(self.bot, self.wire, terrain.air(5, column=first))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual([(row["column"], row["dimension_id"], row["received_section_ys"]) for row in final["result"]],
                         [([7, 8], 0, [4]), ([7, 7], 0, [4, 5])])
        self.assertFalse(waiters)
        self.assertFalse(any(isinstance(packet, terrain.b.SubChunkRequestPacket) for packet in self.wire.sent))

    async def test_imported_and_subscribed_callback_loops_are_stoppable(self):
        source = """
import asyncio
import difflib
import itertools

def endless():
    def candidates():
        print('entered imported loop')
        yield from itertools.repeat('different')
    difflib.get_close_matches('needle', candidates())

async def main(bot, where):
    if where == 'callback':
        bot.subscribe_ticks(lambda tick: endless())
        await asyncio.Event().wait()
    elif where == 'child':
        async def child():
            endless()
        asyncio.create_task(child())
        await asyncio.Event().wait()
    else:
        endless()
"""
        runs = [await self.start(source, args=[where]) for where in ("main", "callback", "child")]
        for run in runs:
            await self.wait_for(run, lambda status: "entered imported loop" in self.text(status))
        before = self.bot.get_tick()
        self.assertGreaterEqual(await self.bot.wait_ticks(2), before + 2)
        for run in runs:
            self.assertEqual((await self.scripts.observe_script(run))["state"], "running")
        async with asyncio.timeout(2):
            results = await asyncio.gather(*(self.scripts.stop_script(run) for run in runs))
        self.assertTrue(all(report["state"] == "stopped" for report in results), results)
        await self.bot.send_chat("still connected")
        self.assertEqual(self.wire.sent[-1].body.message, "still connected")

    async def test_async_notification_can_query_and_unsubscribe(self):
        notices = []
        subscribe = self.bot.subscribe_ticks

        def register(callback):
            unsubscribe = subscribe(callback)

            def release():
                notices.append("unsubscribed")
                unsubscribe()

            return release

        with patch.object(self.bot, "subscribe_ticks", register):
            run = await self.start("""
import asyncio
async def main(bot):
    received = asyncio.get_running_loop().create_future()
    def callback(tick):
        observed = bot.get_tick()
        unsubscribe()
        received.set_result([tick, observed])
    unsubscribe = bot.subscribe_ticks(callback)
    return await received
""")
            status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        self.assertGreaterEqual(status["result"][1], status["result"][0])
        self.assertEqual(notices, ["unsubscribed"])

    async def test_submitted_movement_input_crosses_the_worker(self):
        angles = {
            7137: (-22.125, 109.75),
            7138: (float("nan"), -12.5),
            7139: (7.125, float("inf")),
            7140: (float("-inf"), 15.75),
            7141: (17.25, -155.5),
        }
        run = await self.start("""
import asyncio

async def main(bot, ticks):
    received = asyncio.get_running_loop().create_future()
    events = []
    def capture(event):
        if event.client_tick in ticks:
            events.append(event)
            if len(events) == len(ticks):
                unsubscribe()
                received.set_result(events)
    unsubscribe = bot.subscribe_movement_inputs(capture)
    print("observing input submissions")
    return await received
""", args=[list(angles)])
        await self.wait_for(run, lambda status: "observing input submissions" in self.text(status))
        observed = []
        self.addCleanup(self.bot.subscribe_movement_inputs(observed.append))
        protocol = self.bot.packets.protocol
        b = protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        for tick, (pitch, yaw) in angles.items():
            frame = protocol.encode(b.PlayerAuthInputPacket(
                client_tick=tick, pos=b.Vec3(x=0.5, y=102.125, z=1.5), rot=b.Vec2(x=pitch, y=yaw),
                pos_delta=b.Vec3(x=0, y=-0.125, z=0.25), input_data=[flags.UP, flags.JUMP_RELEASED_RAW],
            ))
            await self.bot.packets.send(frame)
        status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        submitted = {frame.client_tick: (frame.rot.x, frame.rot.y) for frame in self.wire.sent
                     if isinstance(frame, b.PlayerAuthInputPacket) and frame.client_tick in angles}
        self.assertEqual(list(submitted), list(angles))
        for tick, pair in angles.items():
            for wire_angle, sent_angle in zip(submitted[tick], pair, strict=True):
                if isnan(sent_angle):
                    self.assertTrue(isnan(wire_angle))
                else:
                    self.assertEqual(wire_angle, sent_angle)
        events = [event for event in observed if event.client_tick in angles]
        self.assertEqual([event.client_tick for event in events], list(angles))
        expected = [angles[7137], None, None, None, angles[7141]]
        self.assertEqual([event.rotation for event in events], expected)
        self.assertEqual(status["result"], [
            {"client_tick": tick, "position": [0.5, 102.125, 1.5], "pos_delta": [0.0, -0.125, 0.25],
             "input_flags": ["UP", "JUMP_RELEASED_RAW"], "rotation": None if rotation is None else list(rotation)}
            for tick, rotation in zip(angles, expected, strict=True)
        ])
        self.assertEqual(status["result"], json.loads(json.dumps([asdict(event) for event in events], allow_nan=False)))

    async def test_predicted_landing_crosses_the_worker_and_matches_jump(self):
        await test_scheduled_input.ScheduledInputTests().prepare_stationary_jump(self.bot, self.wire)
        run = await self.start("""
import asyncio

async def main(bot):
    landings = asyncio.Queue()
    stop = bot.subscribe_predicted_landings(landings.put_nowait)
    try:
        tick = await bot.jump()
        landing = await asyncio.wait_for(landings.get(), 3)
        assert landing.jump_tick == tick
        return [tick, landing]
    finally:
        stop()
""")
        status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        tick, event = status["result"]
        self.assertEqual(event["jump_tick"], tick)
        self.assertGreater(event["landing_tick"], tick)
        self.assertEqual(event["feet_position"][::2], [0.5, 0.5])
        self.assertAlmostEqual(event["feet_position"][1], 100.0, places=4)

    async def test_chat_subscription_replays_ordered_history_for_each_resident_player(self):
        witness = Bot("ChatWitness", chat_languages={"en_US": b"death.attack.lava=%s fell into lava\n"})
        self.addAsyncCleanup(witness.close)
        witness_wire = await test_scheduled_input.ScheduledInputTests().join(witness)
        receiver_connection = self.bot.packets
        witness_connection = witness.packets
        script = """
import asyncio
import os

async def main(bot, host_pid, marker):
    assert os.getpid() != host_pid
    entries = []

    def record(event):
        entries.append([event.author, event.message, event.kind, event.translation_key, event.params])

    markers = asyncio.Queue()

    def find_marker(event):
        if event.message == marker:
            markers.put_nowait(None)

    unsubscribe = bot.subscribe_chat(record)
    release_marker = bot.subscribe_chat(find_marker, author="ChatSender")
    print("ready")
    await markers.get()
    unsubscribe()
    unsubscribe()
    print("unsubscribed")
    await markers.get()
    release_marker()
    return entries
"""
        marker = "whisper-match delivery barrier"
        args = [os.getpid(), marker]
        recipient_run = await self.start(script, args=args)
        with patch.object(self.player, "connected_bot", return_value=witness):
            witness_run = await self.start(script, args=args)
        runs = (recipient_run, witness_run)
        await asyncio.gather(*(self.wait_for(run, lambda status: self.text(status) == "ready\n") for run in runs))

        # Protocol 2225 TextPacket bodies from the three-player whisper and vanilla death captures.
        def text_packet(body):
            return RawPacket(self.bot.protocol.binding.TextPacket.ID, bytes.fromhex(body))

        public = text_packet("0001010d4368617453656e646572c2a77217776869737065722d6d6174636820746172676574203432000000")
        private = text_packet("0001070a4368617453656e64657217776869737065722d6d6174636820746172676574203432000000")
        barrier = text_packet(
            "0001010d4368617453656e646572c2a7721e776869737065722d6d617463682064656c69766572792062617272696572000000",
        )
        death = text_packet("0102021164656174682e61747461636b2e6c617661010c5265737061776e50696c6f74000000")
        self.wire.incoming.put_nowait(write_batch([public, public, private, barrier]))
        witness_wire.incoming.put_nowait(write_batch([public, public, death, barrier]))
        await asyncio.gather(*(self.wait_for(run, lambda status: "unsubscribed\n" in self.text(status)) for run in runs))

        self.wire.incoming.put_nowait(write_batch([private, barrier]))
        witness_wire.incoming.put_nowait(write_batch([public, barrier]))
        received, witnessed = await asyncio.gather(*(self.completed(run) for run in runs))
        expected_public = ["ChatSender", "whisper-match target 42", "chat", None, None]
        expected_marker = ["ChatSender", marker, "chat", None, None]
        self.assertEqual(received["state"], "succeeded", received)
        self.assertEqual(received["result"], [
            expected_public, expected_public,
            ["ChatSender", "whisper-match target 42", "whisper", None, None], expected_marker,
        ])
        self.assertEqual(witnessed["state"], "succeeded", witnessed)
        first, second, translated, last = witnessed["result"]
        self.assertEqual([first, second, last], [expected_public, expected_public, expected_marker])
        self.assertEqual(translated, [None, "RespawnPilot fell into lava", "death", "death.attack.lava",
                                      ["RespawnPilot"]])

        followup = await self.completed(await self.start("async def main(bot): return bot.player_id"))
        self.assertEqual(followup["state"], "succeeded", followup)
        self.assertEqual(followup["result"], self.bot.player_id)
        self.assertIs(self.bot.packets, receiver_connection)
        self.assertIs(witness.packets, witness_connection)
        self.assertFalse(self.wire.closed or witness_wire.closed)

    async def test_world_feedback_waits_and_notifications_copy_wire_fields(self):
        await self.update_block((-3, 220, 17), 2359)  # Sequential vanilla note block runtime ID.
        run = await self.start("""
import asyncio

def sound(event):
    assert not hasattr(event, 'packet')
    return [event.name, event.position, event.volume, event.pitch, event.loop_count]

def particle(event):
    assert not hasattr(event, 'packet')
    return [event.name, event.position, event.vanilla_dimension_id, event.actor_id, event.molang_variables]

def level_sound(event):
    assert not hasattr(event, 'packet')
    return [event.kind, event.name, event.position, event.dimension_id, event.event_id, event.data,
            event.volume, event.pitch]

def level_particle(event):
    assert not hasattr(event, 'packet')
    return [event.name, event.position, event.dimension_id, event.event_id, event.data,
            event.vanilla_dimension_id, event.actor_id, event.molang_variables]

def block(event):
    assert not hasattr(event, 'packet')
    return [event.kind, event.position, event.note_pitch, event.note_tuning, event.instrument_id,
            event.data, event.instrument_sound, event.b0, event.b1]

async def main(bot):
    delivered = asyncio.Event()
    notifications = []
    def report(project, event):
        notifications.append(project(event))
        if len(notifications) == 8:
            delivered.set()

    stop_sound = bot.subscribe_sound(lambda event: report(sound, event), name='fixture.pop', kind='play')
    stop_particle = bot.subscribe_particle(lambda event: report(particle, event), name='fixture.flame')
    stop_block = bot.subscribe_block_events(lambda event: report(block, event), kind='note')
    stop_tuning = bot.subscribe_block_events(lambda event: report(block, event), kind='note_tuning')
    stop_level_sound = bot.subscribe_sound(lambda event: report(level_sound, event), kind='level_event')
    stop_level_particle = bot.subscribe_particle(lambda event: report(level_particle, event), name='particle_explosion')
    stop_bubble = bot.subscribe_particle(lambda event: report(level_particle, event), name='bubble')
    stop_smoke = bot.subscribe_particle(lambda event: report(level_particle, event), name='smoke')
    waits = asyncio.gather(bot.wait_for_sound('fixture.pop', kind='play'), bot.wait_for_particle('fixture.flame'),
                           bot.wait_for_block_event(kind='note'), bot.wait_for_block_event(kind='note_tuning'),
                           bot.wait_for_sound('sound_anvil_use', kind='level_event'),
                           bot.wait_for_particle('particle_explosion'), bot.wait_for_particle('bubble'),
                           bot.wait_for_particle('smoke'))
    await asyncio.sleep(0)
    bot.get_tick()   # Wait for admission of preceding requests before triggering the fixture.
    print('feedback ready')
    results = await waits
    await delivered.wait()
    stop_sound()
    stop_particle()
    stop_block()
    stop_tuning()
    stop_level_sound()
    stop_level_particle()
    stop_bubble()
    stop_smoke()
    return {'waits': [sound(results[0]), particle(results[1]), block(results[2]), block(results[3])],
            'level_waits': [level_sound(results[4]), *map(level_particle, results[5:])], 'notifications': notifications}
""")
        await self.wait_for(run, lambda status: "feedback ready" in self.text(status))
        b = self.bot.protocol.binding
        self.wire.push(b.PlaySoundPacket(name="fixture.pop", pos=b.BlockPos(x=8, y=800, z=16),
                                         volume=0.75, pitch=1.25, loop_count=3))
        spot = b.Vec3(x=1, y=100, z=2)
        self.wire.push(b.SpawnParticleEffectPacket(vanilla_dimension_id=2, actor_id=91, pos=spot,
                                                    effect_name="fixture.flame", molang_variables='{"a":1}'))
        # Vanilla 2225 skeleton head above a note block after its second click.
        note = RawPacket(123, bytes.fromhex("046e6f7465000040c000005c43000088419254000000ffffffffffffffff00"))
        tuning = RawPacket(26, bytes.fromhex("05b803222a04"))
        anvil = RawPacket(25, bytes.fromhex("fa0f0000204100005c430000004100"))
        explosion = self.bot.protocol.encode(b.LevelEventPacket(event_id=2025, pos=spot, data=-23))
        masked = tuple(self.bot.protocol.encode(b.LevelEventPacket(event_id=event_id, pos=spot, data=data))
                       for event_id, data in ((0x4001, -17), (0x405A, 21), (0x4005, -2147483648)))
        self.wire.incoming.put_nowait(write_batch((note, tuning, anvil, explosion, *masked)))
        status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        expected = [["fixture.pop", [1, 100, 2], 0.75, 1.25, 3],
                    ["fixture.flame", [1, 100, 2], 2, 91, '{"a":1}'],
                    ["note", [-3, 220, 17], 9, None, 21, 5385, "note.skeleton", None, None],
                    ["note_tuning", [-3, 220, 17], None, 2, 21, None, "note.skeleton", 21, 2]]
        levels = [["level_event", "sound_anvil_use", [10, 220, 8], 0, 1021, 0, None, None],
                  ["particle_explosion", [1, 100, 2], 0, 2025, -23, None, None, None],
                  ["bubble", [1, 100, 2], 0, 16385, -17, None, None, None],
                  ["smoke", [1, 100, 2], 0, 16389, -2147483648, None, None, None]]
        self.assertEqual(status["result"], {"waits": expected, "level_waits": levels,
                                             "notifications": expected + levels})

    async def test_unnamed_particles_preserve_opt_in_and_name_filters_in_the_worker(self):
        run = await self.start("""
import asyncio

def fields(event):
    assert not hasattr(event, "packet")
    return [event.name, event.event_id, event.data, event.position, event.dimension_id]

async def main(bot):
    default, inclusive, named = [], [], []
    delivered = asyncio.Event()
    def collect(events, event):
        if event.name == "unnamed.done":
            if events is inclusive:
                delivered.set()
        else:
            events.append(fields(event))

    stops = (
        bot.subscribe_particle(lambda event: collect(default, event)),
        bot.subscribe_particle(lambda event: collect(inclusive, event), include_unnamed=True),
        bot.subscribe_particle(lambda event: collect(named, event), name="creakingcrumble", include_unnamed=True),
    )
    waits = asyncio.gather(bot.wait_for_particle(timeout=4), bot.wait_for_particle(include_unnamed=True, timeout=4),
                           bot.wait_for_particle("creakingcrumble", include_unnamed=True, timeout=4))
    try:
        await asyncio.sleep(0)
        bot.get_tick()
        print("unnamed ready")
        await asyncio.wait_for(delivered.wait(), 4)
        return [default, inclusive, named, list(map(fields, await waits))]
    finally:
        for stop in stops:
            stop()
        waits.cancel()
        await asyncio.gather(waits, return_exceptions=True)
""")
        await self.wait_for(run, lambda status: "unnamed ready" in self.text(status))
        b, encode = self.bot.protocol.binding, self.bot.protocol.encode
        pos = b.Vec3(x=-1.25, y=220.5, z=3.75)
        self.wire.incoming.put_nowait(write_batch((
            encode(b.LevelEventPacket(event_id=0x4000, pos=pos)),
            encode(b.LevelEventGenericPacket(event_id=3616)),
            encode(b.LevelEventPacket(event_id=16474, pos=pos, data=-2147483648)),
            encode(b.ChangeDimensionPacket(dimension_id=1)),
            encode(b.LevelEventPacket(event_id=3615, pos=pos, data=-37)),
            CREAKING_CRUMBLE,
            encode(b.ChangeDimensionPacket(dimension_id=2)),
            encode(b.LevelEventPacket(event_id=3616, pos=pos, data=2147483647)),
            encode(b.LevelEventPacket(event_id=2015, pos=pos, data=5)),
            encode(b.SpawnParticleEffectPacket(effect_name="unnamed.done")),
        )))
        status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        position = [-1.25, 220.5, 3.75]
        named = ["creakingcrumble", 16478, 0, [24.5, 221.35000610351562, 21.5], 1]
        bubble = ["particle_bubble", 2015, 5, position, 2]
        first = [None, 16474, -2147483648, position, 0]
        self.assertEqual(status["result"], [
            [named, bubble],
            [first, [None, 3615, -37, position, 1], named, [None, 3616, 2147483647, position, 2], bubble],
            [named],
            [named, first, named],
        ])

    async def test_vibration_paths_keep_numeric_data_and_target_type_in_the_worker(self):
        source = """
import asyncio

def fields(event):
    assert not hasattr(event, "packet")
    path = event.vibration
    target = None if path is None or path.target_position is None else list(path.target_position)
    return [event.event_id, event.data, event.position, event.dimension_id,
            None if path is None else [path.target_type, target, path.speed, path.time_to_live]]

async def main(bot, mutate):
    delivered = asyncio.Event()
    observed, edits = [], []
    def collect(event):
        if event.name == "vibration.finished":
            delivered.set()
        else:
            observed.append(fields(event))
            if mutate and len(observed) == 1:
                path = event.vibration
                path.speed = 99
                path.target_position[0] = -999
                edits.extend([path.speed, list(path.target_position)])
    stop = bot.subscribe_particle(collect)
    waiter = asyncio.create_task(bot.wait_for_particle("particle_vibration_signal", timeout=4))
    try:
        await asyncio.sleep(0)
        bot.get_tick()
        print("vibration ready")
        await asyncio.wait_for(delivered.wait(), 4)
        return [observed, fields(await waiter), edits]
    finally:
        stop()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
"""
        runs = [await self.start(source, args=[mutate]) for mutate in (True, False)]
        for run in runs:
            await self.wait_for(run, lambda result: "vibration ready" in self.text(result))
        host = []
        self.addCleanup(self.bot.subscribe_particle(host.append, name="particle_vibration_signal"))
        b = self.bot.protocol.binding
        actor = nbt.CompoundTag({"type": nbt.StringTag("entity"), "entityId": nbt.Int64Tag(27)})
        malformed = RawPacket(b.LevelEventGenericPacket.ID, bytes.fromhex("d61f0a"))
        valid = (
            b.LevelEventGenericPacket(event_id=2027, data=vibration_payload()),
            b.LevelEventPacket(event_id=2027, pos=b.Vec3(x=1, y=100, z=2), data=-41),
            b.LevelEventGenericPacket(event_id=2027, data=vibration_payload(target=actor)),
            b.LevelEventGenericPacket(event_id=2027, data=vibration_payload()),
            b.SpawnParticleEffectPacket(effect_name="vibration.finished"),
        )
        self.wire.incoming.put_nowait(write_batch((malformed, *map(self.bot.protocol.encode, valid))))
        expected = [
            [2027, None, [6.5, 220.5, 8.5], 0, ["vec3", [10.5, 220.5, 8.5], 20, 0.25]],
            [2027, -41, [1, 100, 2], 0, None],
            [2027, None, [6.5, 220.5, 8.5], 0, ["entity", None, 20, 0.25]],
        ]
        expected.append(expected[0])
        for run, edits in zip(runs, ([99, [-999, 220.5, 8.5]], []), strict=True):
            status = await self.completed(run)
            self.assertEqual(status["state"], "succeeded", status)
            self.assertEqual(status["result"], [expected, expected[0], edits])
        self.assertEqual(len(host), len(expected))
        for event in (host[0], host[-1]):
            self.assertEqual((event.vibration.speed, event.vibration.target_position), (20, (10.5, 220.5, 8.5)))

    async def test_record_started_projects_the_same_sound_handle_to_the_worker(self):
        run = await self.start("""
import asyncio

def record(event):
    assert not hasattr(event, 'packet')
    assert type(event.server_sound_handle) is int
    return [event.kind, event.position, event.dimension_id, event.server_sound_handle]

def audio(event):
    assert type(event.server_sound_handle) is int
    return [event.kind, event.name, event.position, event.server_sound_handle, getattr(event, 'update_kind', None)]

async def main(bot):
    block_events, sounds, defaults = [], [], []
    last_update = asyncio.Event()

    def heard(event):
        sounds.append(audio(event))
        if event.kind == 'update' and event.server_sound_handle == (1 << 64) - 1:
            last_update.set()

    stops = [bot.subscribe_block_events(lambda event: block_events.append(record(event)), kind='record_started'),
             bot.subscribe_block_events(lambda event: defaults.append([event.kind, hasattr(event, 'server_sound_handle')])),
             bot.subscribe_sound(heard)]
    waits = asyncio.gather(bot.wait_for_sound('record.13', kind='play'),
                           bot.wait_for_block_event((8, 220, 8), kind='record_started'),
                           bot.wait_for_sound(kind='update'),
                           bot.wait_for_block_event((9, 220, 8), kind='record_started'))
    await asyncio.sleep(0)
    bot.get_tick()
    print('record witnesses ready')
    play, started, stopped, precision = await waits
    await last_update.wait()
    for stop in stops:
        stop()
    return {'waits': [audio(play), record(started), audio(stopped), record(precision)],
            'records': block_events, 'defaults': defaults, 'sounds': sounds}
""")
        await self.wait_for(run, lambda status: "record witnesses ready" in self.text(status))
        b = self.bot.protocol.binding
        high = (1 << 64) - 1
        spot = b.BlockPos(x=9, y=220, z=8)
        # The first three packets are the stock witness's actual payloads.
        self.wire.incoming.put_nowait(write_batch((
            RawPacket(86, bytes.fromhex("097265636f72642e31338801c81b88010000803f0000803f000101010000000000000000")),
            RawPacket(352, bytes.fromhex("10b803100100000000000000")),
            RawPacket(348, bytes.fromhex("01000000000000000000")),
        )))
        for packet in (
            b.BlockEventPacket(pos=spot, b0=2, b1=1),
            b.PlaySoundPacket(name="record.precision", pos=b.BlockPos(x=76, y=1764, z=68), server_sound_handle=high),
            b.RecordStartedPacket(block_pos=spot, server_sound_handle=high),
            b.ClientboundUpdateSoundDataPacket(server_sound_handle=high, event=b.Stop()),
        ):
            self.wire.push(packet)
        status = await self.completed(run)
        self.assertEqual(status["state"], "succeeded", status)
        play = ["play", "record.13", [8.5, 220.5, 8.5], 1, None]
        stopped = ["update", None, None, 1, "Stop"]
        record = ["record_started", [8, 220, 8], 0, 1]
        precision = ["record_started", [9, 220, 8], 0, high]
        self.assertEqual(status["result"], {"waits": [play, record, stopped, precision],
                                             "records": [record, precision], "defaults": [["block", False]],
                                             "sounds": [play, stopped, ["play", "record.precision", [9.5, 220.5, 8.5], high, None],
                                                        ["update", None, None, high, "Stop"]]})

    async def test_stop_drains_host_action_before_original_bot_is_released(self):
        began, cancelled, cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
        old = self.bot

        async def outstanding(_message):
            began.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
                await cleanup.wait()

        with patch.object(old, "send_chat", outstanding):
            run = await self.start("async def main(bot): await bot.send_chat('old command')")
            async with asyncio.timeout(7):
                await began.wait()
                closing = asyncio.create_task(self.scripts.close())
                try:
                    await cancelled.wait()
                    self.assertFalse(closing.done())
                    self.assertEqual((await self.scripts.observe_script(run))["state"], "running")
                finally:
                    cleanup.set()
                    await closing
        self.assertEqual((await self.completed(run))["state"], "stopped")
        old_wire = self.wire
        await old.close()
        self.bot = Bot("Replacement")
        self.addAsyncCleanup(self.bot.close)
        wire = await test_scheduled_input.ScheduledInputTests().join(self.bot)
        new = await self.start("async def main(bot): await bot.send_chat('new command')")
        self.assertEqual((await self.completed(new))["state"], "succeeded")
        self.assertEqual(wire.sent[-1].body.message, "new command")
        self.assertFalse(any(isinstance(packet, old.protocol.binding.TextPacket) for packet in old_wire.sent))

    async def test_worker_cancellation_propagates_to_an_admitted_host_action(self):
        began, released = asyncio.Event(), asyncio.Event()

        async def wait(ticks):
            began.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        with patch.object(self.bot, "wait_ticks", wait):
            run = await self.start("""
import asyncio
async def main(bot):
    task = asyncio.create_task(bot.wait_ticks(100))
    await asyncio.sleep(0.25)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    print('cancel sent')
    await asyncio.Event().wait()
""")
            async with asyncio.timeout(7):
                await began.wait()
                await released.wait()
            self.assertEqual((await self.scripts.observe_script(run))["state"], "running")

    async def test_unsupported_members_and_callbacks_never_reach_host(self):
        with patch.object(self.bot, "navigate", side_effect=AssertionError("host method was invoked")):
            run = await self.start("""
from endpilot import XZGoal

async def main(bot):
    for name in ('identity', 'packets', 'close', 'join_nethernet'):
        try:
            bot._channel.request('get', name)
        except AttributeError:
            continue
        raise AssertionError(name)
    try:
        await bot.navigate(XZGoal(0, 0), on_plan=lambda plan: None)
    except TypeError:
        return 'denied'
""")
            self.assertEqual((await self.completed(run))["result"], "denied")

    async def test_container_swap_forwards_scope_and_projects_the_native_verdict(self):
        b = self.bot.protocol.binding

        def receipt(body):
            reply, = self.bot.protocol.decode(RawPacket(b.ItemStackResponsePacket.ID, bytes.fromhex(body))).responses
            return reply

        # Stock protocol 2225 receipts for the two container swap layouts.
        local = receipt("0100010101070002030307014c000000141405014a000000")
        cross = receipt("01000101020700010c0c09019e010000000c00010c0c0501a001000000")
        rejected = b.ItemStackResponseInfo(client_request_id=b.ItemStackRequestId(raw_id=-9),
                                           result=b.ItemStackNetResult.ERROR)
        calls = []

        async def swap(container_slot, other_slot, *, other_area="container", timeout=15):
            calls.append((container_slot, other_slot, other_area, timeout))
            if other_area not in ("container", "inventory"):
                raise ValueError("invalid other_area")
            return {(3, 20): local, (12, 12): cross, (7, 8): rejected}[container_slot, other_slot]

        with patch.object(self.bot, "swap_container_items", swap, create=True):
            run = await self.start("""
async def main(bot):
    try:
        await bot.swap_container_items(2, 3, other_area='offhand')
    except ValueError as error:
        assert str(error) == 'invalid other_area'
    else:
        raise AssertionError('missing resident error')
    local = await bot.swap_container_items(3, 20)
    cross = await bot.swap_container_items(12, 12, other_area='inventory', timeout=2.5)
    rejected = await bot.swap_container_items(container_slot=7, other_slot=8, other_area='container')
    assert local.result.name == cross.result.name == 'SUCCESS'
    assert rejected.result.name == 'ERROR' and rejected.client_request_id.raw_id == -9
    return [local, cross, rejected]
""")
            final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(calls, [(2, 3, "offhand", 15), (3, 20, "container", 15),
                                 (12, 12, "inventory", 2.5), (7, 8, "container", 15)])
        self.assertEqual(final["result"], [
            {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}},
            {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}},
            {"result": {"name": "ERROR"}, "client_request_id": {"raw_id": -9}},
        ])

    async def test_container_swap_worker_cancellation_settles_resident_call(self):
        b = self.bot.protocol.binding
        admitted = asyncio.Event()
        order = []

        async def swap(container_slot, other_slot, *, other_area="container", timeout=15):
            order.append((container_slot, other_slot, other_area, timeout))
            if other_area == "inventory":
                admitted.set()
                try:
                    await asyncio.Future()
                finally:
                    order.append("resident cleanup")
            return b.ItemStackResponseInfo(client_request_id=b.ItemStackRequestId(raw_id=-3),
                                           result=b.ItemStackNetResult.SUCCESS)

        async def wait_ticks(ticks):
            await admitted.wait()

        with (patch.object(self.bot, "swap_container_items", swap, create=True),
              patch.object(self.bot, "wait_ticks", wait_ticks)):
            run = await self.start("""
import asyncio

async def main(bot):
    pending = asyncio.create_task(bot.swap_container_items(12, 12, other_area='inventory'))
    await bot.wait_ticks(1)
    pending.cancel('cancel swap')
    try:
        await pending
    except asyncio.CancelledError as error:
        assert str(error) == 'cancel swap'
    else:
        raise AssertionError('missing worker cancellation')
    return await bot.swap_container_items(3, 20)
""")
            final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(order, [(12, 12, "inventory", 15), "resident cleanup", (3, 20, "container", 15)])
        self.assertEqual(final["result"], {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -3}})

    async def test_inventory_range_exposes_ordered_host_verdicts_and_rejects_bad_inputs(self):
        b = self.bot.protocol.binding
        paper = 389
        slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(36)]
        slots[9] = b.SerializedNetworkItemStackDescriptor(id=paper, stack_size=5, net_id_variant=20)
        slots[18] = b.SerializedNetworkItemStackDescriptor(id=paper, stack_size=62, net_id_variant=21)
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=paper, name="minecraft:paper"),
        ]))
        for packet in (
            b.ContainerOpenPacket(container_id=7, type=b.ContainerType.INVENTORY,
                                  pos=b.BlockPos(x=0, y=0, z=0), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=slots),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)

        sent = asyncio.Queue()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: sent.put_nowait(None) if packet_id == b.ItemStackRequestPacket.ID else None,
        ))
        run = await self.start("""
async def main(bot):
    for source, target, match, expected, message in (
        (range(9, 10), range(18, 20), lambda item: True, TypeError, 'callbacks'),
        (range(9, 10, 2), range(18, 20), None, ValueError, 'forward half-open range'),
        (range(9, 19), range(18, 20), None, ValueError, 'must not overlap'),
        (range(9, 10), range(36, 37), None, ValueError, 'within 0..36'),
    ):
        try:
            await bot.transfer_inventory_range(item='minecraft:paper', count=4, source_slots=source,
                                               destination_slots=target, match=match)
        except expected as error:
            assert message in str(error), str(error)
        else:
            raise AssertionError('invalid input accepted')
    result = await bot.transfer_inventory_range(item='minecraft:paper', count=4, source_slots=range(9, 10),
                                               destination_slots=range(18, 20), match=None)
    assert result.steps[0].confirmed == 2 and result.steps[1].confirmed == 0
    return result
""")
        async with asyncio.timeout(7):
            requests = []
            for target, verdict in ((18, "SUCCESS"), (19, "ERROR")):
                await self.wait_for(run, lambda _: not sent.empty())
                sent.get_nowait()
                packet = next(packet for packet in reversed(self.wire.sent)
                              if isinstance(packet, b.ItemStackRequestPacket))
                request, = packet.requests
                requests.append(request.client_request_id.raw_id)
                action, = request.actions
                self.assertEqual((action.source.slot, action.destination.slot, action.amount), (9, target, 2))
                containers = [b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER),
                    slots=[b.ItemStackResponseSlotInfo(requested_slot=slot, slot=slot, amount=count,
                                                       item_stack_net_id=b.ItemStackNetId(raw_id=net_id))
                           for slot, count, net_id in ((9, 3, 20), (18, 64, 21))],
                )] if verdict == "SUCCESS" else None
                response = b.ItemStackResponseInfo(client_request_id=request.client_request_id,
                                                   result=b.ItemStackNetResult[verdict], containers=containers)
                self.wire.push(b.ItemStackResponsePacket(responses=[response]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], {"requested": 4, "stop_reason": "rejected", "confirmed_count": 2, "steps": [
            {"source_slot": 9, "destination_slot": 18, "requested": 2, "confirmed": 2,
             "request_id": requests[0], "verdict": "SUCCESS"},
            {"source_slot": 9, "destination_slot": 19, "requested": 2, "confirmed": 0,
             "request_id": requests[1], "verdict": "ERROR"},
        ]})
        self.assertTrue(sent.empty())

    async def test_cross_window_transfer_uses_each_domain_and_returns_both_verdicts(self):
        await self.check_cross_window_transfer(cargo=False)

    async def test_chested_donkey_range_and_whole_window_use_the_existing_worker_methods(self):
        await self.check_cross_window_transfer(cargo=True)

    async def prepare_creative_offhand(self):
        self.b = b = self.bot.protocol.binding
        observe = test_scheduled_input.ScheduledInputTests().observe
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=303, name="minecraft:arrow"), b.ItemData(id=358, name="minecraft:shield"),
        ]))
        for packet in (
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE),
            b.ContainerOpenPacket(container_id=4, type=b.ContainerType.INVENTORY, entity_unique_id=-1),
            test_creative_inventory.CreativeInventoryTests.item_slot(self, "OFFHAND", 0, None),
        ):
            await observe(self.bot, self.wire, packet)
        return observe

    async def run_creative_offhand(self, name):
        return await self.start("""
async def main(bot, name):
    assert not hasattr(bot, 'creative_catalog')
    assert not hasattr(bot, 'equip_creative_offhand')
    verdict = await bot.equip_creative_offhand_by_name(name)
    return [verdict.result.name, verdict.client_request_id.raw_id]
""", args=[name])

    async def test_creative_offhand_by_name_rejects_missing_unsafe_or_occupied_choices(self):
        observe = await self.prepare_creative_offhand()
        b = self.b
        fixture = test_creative_inventory.CreativeInventoryTests
        arrow = fixture.offhand_catalog(self)
        tipped = fixture.offhand_catalog(self, aux=1)
        shield = fixture.offhand_catalog(self, item_id=358, data=bytes(18))
        differently_numbered = fixture.offhand_catalog(self).entries[0]
        differently_numbered.creative_item_net_id = 74
        ambiguous = b.CreativeContentPacket(entries=[*arrow.entries, differently_numbered])
        duplicate_id = b.CreativeContentPacket(entries=[*shield.entries, *arrow.entries])

        for catalog, name, kind, detail in (
            (None, "minecraft:arrow", "RuntimeError", "catalog has not been observed"),
            (arrow, "arrow", "ValueError", "name must be"),
            (tipped, "minecraft:arrow", "ValueError", "exactly one plain"),
            (ambiguous, "minecraft:arrow", "ValueError", "exactly one plain"),
            (duplicate_id, "minecraft:arrow", "ValueError", "network ID is duplicated"),
        ):
            with self.subTest(detail=detail, catalog=catalog is not None):
                if catalog is not None:
                    await observe(self.bot, self.wire, catalog)
                final = await self.completed(await self.run_creative_offhand(name))
                self.assertEqual((final["state"], final["error"]["error_type"]), ("failed", kind), final)
                self.assertIn(detail, final["error"]["message"])
        await observe(self.bot, self.wire, arrow)
        await observe(self.bot, self.wire, fixture.item_slot(self, "OFFHAND", 0, 99))
        final = await self.completed(await self.run_creative_offhand("minecraft:arrow"))
        self.assertEqual((final["state"], final["error"]["error_type"]), ("failed", "ValueError"), final)
        self.assertIn("observed empty", final["error"]["message"])
        self.assertEqual(self.bot.offhand_item.net_id_variant, 99)
        self.assertFalse(any(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent))

    async def test_creative_offhand_by_name_keeps_the_selected_entry_identity_at_write(self):
        observe = await self.prepare_creative_offhand()
        arrow = test_creative_inventory.CreativeInventoryTests.offhand_catalog(self)
        await observe(self.bot, self.wire, arrow)
        selected, = self.bot.creative_catalog.entries
        send = self.bot.packets.send
        attempted = asyncio.Event()

        async def reannounce_at_write(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                attempted.set()
                request, = packet.requests
                craft, _ = request.actions
                self.assertEqual(craft.creative_item_net_id, selected.net_id)
                await observe(self.bot, self.wire, arrow)
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", reannounce_at_write):
            final = await self.completed(await self.run_creative_offhand("minecraft:arrow"))
        self.assertTrue(attempted.is_set())
        current, = self.bot.creative_catalog.entries
        self.assertEqual(current, selected)
        self.assertIsNot(current, selected)
        self.assertEqual((final["state"], final["error"]["error_type"]), ("failed", "ValueError"), final)
        self.assertIn("current creative catalog", final["error"]["message"])
        self.assertEqual(self.bot.offhand_item.id, 0)
        self.assertFalse(any(isinstance(packet, self.b.ItemStackRequestPacket) for packet in self.wire.sent))

    async def prepare_creative_armor_by_name(self):
        b = self.bot.protocol.binding
        observe = test_scheduled_input.ScheduledInputTests().observe
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=346, name="minecraft:iron_helmet"), b.ItemData(id=354, name="minecraft:golden_helmet"),
        ]))
        for packet in (
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE),
            b.ContainerOpenPacket(container_id=4, type=b.ContainerType.INVENTORY, entity_unique_id=-1),
            b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=0,
                                  item=b.SerializedNetworkItemStackDescriptor(id=346, stack_size=1, net_id_variant=41)),
        ):
            await observe(self.bot, self.wire, packet)
        self.assertFalse(hasattr(self.bot, "equip_creative_armor_by_name"))
        return observe

    def armor_catalog(self, *items):
        b = self.bot.protocol.binding
        return b.CreativeContentPacket(entries=[b.CreativeItemEntryPayload(
            creative_item_net_id=net_id,
            item_descriptor=b.SerializedNetworkItemInstanceDescriptor(id=item, stack_size=1, aux_value=aux),
        ) for item, net_id, aux in items])

    async def run_creative_armor_by_name(self, name, slot=0, **options):
        return await self.start("""
async def main(bot, name, slot, options):
    assert not hasattr(bot, 'creative_catalog')
    assert not hasattr(bot, 'equip_creative_armor')
    return await bot.equip_creative_armor_by_name(name, slot, **options)
""", args=[name, slot, options])

    async def test_creative_armor_by_name_rejects_ambiguous_or_invalid_requests(self):
        observe = await self.prepare_creative_armor_by_name()
        catalog = self.armor_catalog((346, 73, 0), (354, 74, 0))
        for announcement, name, slot, options, kind, detail in (
            (None, "minecraft:iron_helmet", 0, {}, "RuntimeError", "catalog has not been observed"),
            (catalog, "", 0, {}, "ValueError", "exact namespaced item name"),
            (catalog, "iron_helmet", 0, {}, "ValueError", "exact namespaced item name"),
            (catalog, "minecraft:missing", 0, {}, "ValueError", "exactly one"),
            (self.armor_catalog((346, 73, 0), (346, 74, 1)), "minecraft:iron_helmet", 0, {}, "ValueError", "exactly one"),
            (self.armor_catalog((346, 73, 0), (354, 73, 0)), "minecraft:iron_helmet", 0, {}, "ValueError", "duplicated"),
            (self.armor_catalog((346, 73, 0), (354, 74, 0), (354, 74, 1)),
             "minecraft:iron_helmet", 0, {}, "ValueError", "duplicated"),
            (catalog, "minecraft:iron_helmet", 1, {}, "ValueError", "selected armor slot"),
            (catalog, "minecraft:iron_helmet", 0, {"replace": 1}, "ValueError", "replace must be a boolean"),
            (catalog, "minecraft:iron_helmet", 0, {}, "ValueError", "observed empty"),
        ):
            with self.subTest(name=name, detail=detail):
                if announcement is not None:
                    await observe(self.bot, self.wire, announcement)
                final = await self.completed(await self.run_creative_armor_by_name(name, slot, **options))
                self.assertEqual((final["state"], final["error"]["error_type"]), ("failed", kind), final)
                self.assertIn(detail, final["error"]["message"])
        self.assertEqual(self.bot.armor_slots[0].net_id_variant, 41)
        self.assertFalse(any(isinstance(packet, self.bot.protocol.binding.ItemStackRequestPacket) for packet in self.wire.sent))

    async def test_creative_armor_by_name_rechecks_the_catalog_and_old_stack_at_write(self):
        observe = await self.prepare_creative_armor_by_name()
        b = self.bot.protocol.binding
        catalog = self.armor_catalog((354, 74, 0))
        for change in ("current creative catalog", "armor slot changed"):
            with self.subTest(change=change):
                await observe(self.bot, self.wire, catalog)
                entry, = self.bot.creative_catalog.entries
                send = self.bot.packets.send
                checked = asyncio.Event()

                async def revise(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        checked.set()
                        request, = packet.requests
                        destroy, craft, _ = request.actions
                        self.assertEqual((destroy.source.net_id_variant, craft.creative_item_net_id), (41, entry.net_id))
                        if change == "current creative catalog":
                            await observe(self.bot, self.wire, catalog)
                        else:
                            await observe(self.bot, self.wire, b.InventorySlotPacket(
                                inventory_id=b.ContainerID.ARMOR, slot=0,
                                item=b.SerializedNetworkItemStackDescriptor(id=346, stack_size=1, net_id_variant=57),
                            ))
                    return await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", revise):
                    final = await self.completed(await self.run_creative_armor_by_name("minecraft:golden_helmet", replace=True))
                self.assertTrue(checked.is_set())
                self.assertEqual((final["state"], final["error"]["error_type"]),
                                 ("failed", "ValueError" if change == "current creative catalog" else "RuntimeError"), final)
                self.assertIn(change, final["error"]["message"])
                self.assertEqual(self.bot.armor_slots[0].net_id_variant, 41 if change == "current creative catalog" else 57)
                self.assertFalse(any(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent))

    def assert_creative_armor_timeout_did_not_write(self):
        b = self.bot.protocol.binding
        requests = [request for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)
                    for request in packet.requests]
        self.assertEqual([[type(action).__name__ for action in request.actions] for request in requests], [])
        self.assertEqual((self.bot.armor_slots[0].id, self.bot.armor_slots[0].net_id_variant), (346, 41))

    async def check_creative_armor_timeout_is_rejected(self, timeout):
        observe = await self.prepare_creative_armor_by_name()
        await observe(self.bot, self.wire, self.armor_catalog((354, 74, 0)))
        value = await self.completed(await self.run_creative_armor_by_name(
            "minecraft:golden_helmet", replace=True, timeout=timeout,
        ))
        self.assert_creative_armor_timeout_did_not_write()
        self.assertEqual((value["state"], value["error"]["error_type"]), ("failed", "TypeError"), value)
        self.assertIn("timeout", value["error"]["message"])

    async def test_creative_armor_by_name_rejects_string_timeout_before_writing(self):
        await self.check_creative_armor_timeout_is_rejected("15")

    async def test_creative_armor_by_name_rejects_boolean_timeout_before_writing(self):
        await self.check_creative_armor_timeout_is_rejected(True)

    async def test_creative_armor_by_name_rejects_nonrepresentable_timeouts_before_writing(self):
        observe = await self.prepare_creative_armor_by_name()
        await observe(self.bot, self.wire, self.armor_catalog((354, 74, 0)))
        value = await self.completed(await self.run_creative_armor_by_name(
            "minecraft:golden_helmet", replace=True, timeout=10**400,
        ))
        self.assert_creative_armor_timeout_did_not_write()
        self.assertEqual((value["state"], value["error"]["error_type"]), ("failed", "ValueError"), value)

        for literal in ("nan", "inf", "-inf"):
            with self.subTest(literal=literal):
                value = await self.completed(await self.start("""
async def main(bot, literal):
    return await bot.equip_creative_armor_by_name('minecraft:golden_helmet', 0, replace=True, timeout=float(literal))
""", args=[literal]))
                self.assert_creative_armor_timeout_did_not_write()
                self.assertEqual((value["state"], value["error"]["error_type"]), ("failed", "ValueError"), value)
                with self.assertRaisesRegex(ValueError, "finite"):
                    await _mcp_scripts._equip_creative_armor_by_name(None, "minecraft:golden_helmet", 0,
                                                                   replace=True, timeout=float(literal))

    async def check_creative_armor_delegates_expired_timeout(self, timeout):
        observe = await self.prepare_creative_armor_by_name()
        await observe(self.bot, self.wire, self.armor_catalog((354, 74, 0)))
        with patch.object(self.bot, "equip_creative_armor", wraps=self.bot.equip_creative_armor) as equip:
            value = await self.completed(await self.run_creative_armor_by_name(
                "minecraft:golden_helmet", replace=True, timeout=timeout,
            ))
        self.assertEqual((value["state"], value["error"]["error_type"]), ("failed", "TimeoutError"), value)
        equip.assert_awaited_once_with(self.bot.creative_catalog.entries[0], 0, replace=True, timeout=timeout)

    async def test_creative_armor_by_name_delegates_negative_timeout(self):
        await self.check_creative_armor_delegates_expired_timeout(-1)

    async def test_creative_armor_by_name_delegates_zero_timeout(self):
        await self.check_creative_armor_delegates_expired_timeout(0)

    async def check_cross_window_transfer(self, *, cargo):
        from bedrock_protocol import nbt
        from endpilot.block_data import _catalog

        b = self.bot.protocol.binding
        paper, slot, position = 389, 9, (1, 100, 2)
        observe = test_scheduled_input.ScheduledInputTests().observe
        if cargo:
            await observe(self.bot, self.wire, b.AddActorPacket(runtime_id=35, entity_id=-205,
                                                             actor_type="minecraft:donkey", pos=b.Vec3(x=1, y=100, z=2)))
            opened = b.UpdateEquipPacket(container_id=7, type=b.ContainerType.HORSE, size=0,
                                         entity_unique_id=-205, data=nbt.CompoundTag())
        else:
            palette, _ = _catalog()
            runtime_id = next(i for i, block in enumerate(palette)
                              if block is not None and block.name == "minecraft:undyed_shulker_box")
            await self.update_block(position, runtime_id)
            opened = b.ContainerOpenPacket(container_id=7, type=b.ContainerType.CONTAINER,
                                           pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1)
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=paper, name="minecraft:paper"),
        ]))
        await observe(self.bot, self.wire, opened)
        for inventory, width, count, net_id in ((7, 16 if cargo else 27, 3, 31), (b.ContainerID.INVENTORY, 36, 5, 41)):
            slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(width)]
            slots[slot] = b.SerializedNetworkItemStackDescriptor(id=paper, stack_size=count, net_id_variant=net_id)
            await observe(self.bot, self.wire, b.InventoryContentPacket(inventory_id=inventory, slots=slots))

        sent = asyncio.Queue()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: sent.put_nowait(None) if packet_id == b.ItemStackRequestPacket.ID else None,
        ))
        run = await self.start("""
async def main(bot):
    put = await bot.transfer_range(direction='put', item='minecraft:paper', count=2,
                                   source_slots=range(9, 10), destination_slots=range(9, 10))
    assert bot.inventory_slots[9].count == 3 and bot.container_slots[9].count == 5
    take = await bot.transfer_item(direction='take', item='minecraft:paper', count=2)
    assert bot.inventory_slots[9].count == 5 and bot.container_slots[9].count == 3
    return [put, take]
""")
        player = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        box = "LEVEL_ENTITY_CONTAINER" if cargo else "SHULKER_BOX_CONTAINER"
        expected = []
        async with asyncio.timeout(7):
            for source, destination, main, storage in ((player, box, 3, 5), (box, player, 5, 3)):
                await self.wait_for(run, lambda _: not sent.empty())
                sent.get_nowait()
                packet = next(packet for packet in reversed(self.wire.sent) if isinstance(packet, b.ItemStackRequestPacket))
                request, = packet.requests
                action, = request.actions
                self.assertEqual((action.source.full_container_name.name.name,
                                  action.destination.full_container_name.name.name), (source, destination))
                self.assertEqual((action.source.slot, action.destination.slot, action.amount), (slot, slot, 2))
                containers = [b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName[domain]),
                    slots=[b.ItemStackResponseSlotInfo(requested_slot=slot, slot=slot, amount=count,
                                                       item_stack_net_id=b.ItemStackNetId(raw_id=net_id))],
                ) for domain, count, net_id in ((player, main, 41), (box, storage, 31))]
                self.wire.push(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS, containers=containers,
                )]))
                expected.append({"requested": 2, "stop_reason": "complete", "confirmed_count": 2, "steps": [
                    {"source_slot": slot, "destination_slot": slot, "requested": 2, "confirmed": 2,
                     "request_id": request.client_request_id.raw_id, "verdict": "SUCCESS"},
                ]})
        final = await self.completed(run)
        self.assertEqual((final["state"], final["result"]), ("succeeded", expected))
        self.assertTrue(sent.empty())

    async def test_range_reply_received_before_local_cancellation_keeps_progress_and_cancel_message(self):
        script = """
import asyncio

async def main(bot, count, entry):
    channel = bot._channel
    start = channel.start
    replies = []
    def capture(*args, **kwargs):
        started = start(*args, **kwargs)
        replies.append(started[1])
        return started
    channel.start = capture

    kwargs = {'item': 'minecraft:paper', 'count': count}
    if entry != 'transfer_item':
        kwargs.update(source_slots=range(20, 22), destination_slots=range(29, 31))
    if entry in ('transfer_range', 'transfer_item'):
        kwargs.update(direction='take')
    task = asyncio.create_task(getattr(bot, entry)(**kwargs))
    await asyncio.sleep(0)
    frame = replies[0].result(timeout=5)
    if count:
        assert frame['error']['type'] == 'RuntimeError', frame
    else:
        assert 'value' in frame, frame
    task.cancel('worker cancelled after reply')
    await task
"""
        for entry, count, reason in (("transfer_container_range", 0, "complete"),
                                     ("transfer_container_range", 1, "unconfirmed"),
                                     ("transfer_range", 1, "unconfirmed"),
                                     ("transfer_item", 0, "complete")):
            with self.subTest(entry=entry, count=count):
                run = await self.start(script, args=[count, entry])
                final = await self.completed(run)
                self.assertEqual(final["state"], "failed", final)
                self.assertEqual(final["error"], {
                    "error_type": "CancelledError", "message": "worker cancelled after reply",
                    "attributes": {"transfer_progress": {"requested": count, "steps": [], "stop_reason": reason,
                                                          "confirmed_count": 0}},
                })

    async def test_workbench_cursor_actions_and_historical_report(self):
        b = self.bot.protocol.binding
        apple = 883
        slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(36)]
        slots[12] = b.SerializedNetworkItemStackDescriptor(id=apple, stack_size=5, net_id_variant=3)
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=apple, name="minecraft:apple"),
        ]))
        cursor_item = b.SerializedNetworkItemStackDescriptor(id=apple, stack_size=2, net_id_variant=8)
        for packet in (
            b.ContainerOpenPacket(container_id=2, type=b.ContainerType.WORKBENCH,
                                  pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=slots),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[cursor_item]),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)

        sent = asyncio.Queue()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: sent.put_nowait(None) if packet_id == b.ItemStackRequestPacket.ID else None,
        ))
        run = await self.start("""
import asyncio

async def main(bot):
    history = bot.last_cursor_observation
    assert (history.source, history.count, history.stack_net_id) == ('inventory_content', 2, 8)
    assert (history.observed_item.item_id, history.observed_item.net_id) == (883, 8)
    assert (await bot.take_inventory_to_cursor(12, half=True)).stop_reason == 'cursor_occupied'
    for method, args, kwargs in (
        (bot.take_inventory_to_cursor, (12,), {'half': 1}),
        (bot.place_one_from_cursor, (True,), {}),
        (bot.return_cursor_to_inventory, (range(12, 14, 2),), {}),
    ):
        try:
            await method(*args, **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError('invalid cursor arguments accepted')
    print('ready', flush=True)
    while bot.last_cursor_observation.count != 0:
        await asyncio.sleep(.01)
    take = await bot.take_inventory_to_cursor(12, half=True)
    placed = await bot.place_one_from_cursor(14)
    returned = await bot.return_cursor_to_inventory(range(12, 13))
    assert [row.confirmed_count for row in (take, placed, returned)] == [3, 1, 2]
    assert all(row.stop_reason == 'complete' for row in (take, placed, returned))
    assert history.count == 2 and bot.last_cursor_observation.count == 0
    assert bot.last_cursor_observation.source == 'item_stack_response'
    assert bot.last_cursor_observation.observed_item is None
    return [bot.inventory_slots[index].count for index in (12, 14)]
""")
        await self.wait_for(run, lambda status: "ready\n" in self.text(status))
        self.assertTrue(sent.empty())
        self.wire.push(b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[slots[0]]))
        for kind, source, target, amount, player_slot, player_count, player_net_id, cursor_count in (
            ("TakeActionData", 12, 0, 3, 12, 2, 3, 3),
            ("PlaceActionData", 0, 14, 1, 14, 1, 5, 2),
            ("PlaceActionData", 0, 12, 2, 12, 4, 3, 0),
        ):
            await self.wait_for(run, lambda _: not sent.empty())
            sent.get_nowait()
            packet = next(packet for packet in reversed(self.wire.sent) if isinstance(packet, b.ItemStackRequestPacket))
            request, = packet.requests
            action, = request.actions
            self.assertEqual((type(action).__name__, action.source.slot, action.destination.slot, action.amount),
                             (kind, source, target, amount))
            containers = []
            for name, slot, count, net_id in (
                ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", player_slot, player_count, player_net_id),
                ("CURSOR_CONTAINER", 0, cursor_count, 4 if cursor_count else 0),
            ):
                containers.append(b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
                    slots=[b.ItemStackResponseSlotInfo(slot=slot, requested_slot=slot, amount=count,
                                                       item_stack_net_id=b.ItemStackNetId(raw_id=net_id))],
                ))
            response = b.ItemStackResponseInfo(client_request_id=request.client_request_id,
                                               result=b.ItemStackNetResult.SUCCESS, containers=containers)
            self.wire.push(b.ItemStackResponsePacket(responses=[response]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [4, 1])
        self.assertTrue(sent.empty())

    async def test_personal_inventory_refresh_crosses_the_worker(self):
        b = self.bot.protocol.binding
        self.wire.push(b.ContainerOpenPacket(container_id=2, type=b.ContainerType.INVENTORY,
                                             pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1))
        sent = asyncio.Event()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.InventoryTransactionPacket.ID else None,
        ))
        run = await self.start("""
async def main(bot):
    assert (await bot.take_inventory_to_cursor(12)).stop_reason == 'unobserved'
    assert await bot.refresh_personal_inventory(timeout=5) is None
    return bot.last_cursor_observation.count, len(bot.inventory_slots)
""")
        await asyncio.wait_for(sent.wait(), 5)
        requests = [packet for packet in self.wire.sent if isinstance(packet, b.InventoryTransactionPacket)]
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(requests[0].variant_transaction, b.InventoryMismatchData)
        self.wire.push(b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY,
                       slots=[b.SerializedNetworkItemStackDescriptor() for _ in range(36)]))
        self.wire.push(b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI,
                       slots=[b.SerializedNetworkItemStackDescriptor()]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [0, 36])

    async def test_chest_cursor_take_and_return_cross_the_worker(self):
        from endpilot.block_data import _catalog

        b = self.bot.protocol.binding
        item_id = 883
        position = (1, 100, 2)
        chest_id = next(index for index, state in enumerate(_catalog()[0])
                        if state is not None and state.name == "minecraft:chest")
        await self.update_block(position, chest_id)
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=item_id, name="minecraft:apple"),
        ]))
        slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(27)]
        slots[12] = b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=5, net_id_variant=3)
        for packet in (
            b.ContainerOpenPacket(container_id=2, type=b.ContainerType.CONTAINER,
                                  pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=2, slots=slots),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[slots[0]]),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)

        run = await self.start("""
async def main(bot):
    assert len(await bot.wait_for_container_slots()) == 27
    take = await bot.take_container_to_cursor(12, half=True)
    assert take.stop_reason == 'complete' and take.confirmed_count == 3
    for invalid in ([14], range(27, 28)):
        try:
            await bot.return_cursor_to_container(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError('invalid destination accepted')
    returned = await bot.return_cursor_to_container(range(14, 15))
    assert returned.stop_reason == 'complete' and returned.confirmed_count == 3
    return [bot.container_slots[12].count, bot.container_slots[14].count,
            bot.last_cursor_observation.count, returned.steps[0].request_id]
""")

        def requests():
            return [packet.requests[0] for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)]

        for index, kind, source, destination, peer, peer_count, net_id, cursor_count in (
            (0, "TakeActionData", 12, 0, 12, 2, 3, 3),
            (1, "PlaceActionData", 0, 14, 14, 3, 5, 0),
        ):
            await self.wait_for(run, lambda _: len(requests()) > index)
            request = requests()[index]
            action, = request.actions
            self.assertEqual((type(action).__name__, action.source.slot, action.destination.slot, action.amount),
                             (kind, source, destination, 3))
            corrections = [b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[domain]),
                slots=[b.ItemStackResponseSlotInfo(slot=slot, requested_slot=slot, amount=count,
                                                   item_stack_net_id=b.ItemStackNetId(raw_id=stack_id))],
            ) for domain, slot, count, stack_id in (
                ("LEVEL_ENTITY_CONTAINER", peer, peer_count, net_id),
                ("CURSOR_CONTAINER", 0, cursor_count, 4 if cursor_count else 0),
            )]
            self.wire.push(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS, containers=corrections,
            )]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [2, 3, 0, -3])
        self.assertEqual(len(requests()), 2)

    async def test_drop_cursor_item_projects_empty_success_and_rejection_in_the_worker(self):
        b = self.bot.protocol.binding
        fixture = test_scheduled_input.ScheduledInputTests()
        await fixture.observe(self.bot, self.wire, b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
        await fixture.observe(self.bot, self.wire, b.ContainerOpenPacket(
            container_id=2, type=b.ContainerType.INVENTORY,
            pos=b.BlockPos(x=0, y=-59, z=0), entity_unique_id=-1,
        ))

        async def cursor(item):
            await fixture.observe(self.bot, self.wire, b.InventoryContentPacket(
                inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[item],
            ))

        def requests():
            return [request for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)
                    for request in packet.requests]

        await cursor(b.SerializedNetworkItemStackDescriptor())
        run = await self.start("async def main(bot): return await bot.drop_cursor_item()")
        empty = await self.completed(run)
        self.assertEqual(empty["state"], "succeeded", empty)
        self.assertIsNone(empty["result"])
        self.assertEqual(requests(), [])

        await cursor(b.SerializedNetworkItemStackDescriptor(id=883, stack_size=3, net_id_variant=40))
        run = await self.start("""
async def main(bot):
    first = await bot.drop_cursor_item()
    second = await bot.drop_cursor_item(whole_stack=True)
    return [first, second]
""")
        await self.wait_for(run, lambda _: len(requests()) == 1)
        first, = requests()
        self.assertEqual(first.actions[0].amount, 1)
        await fixture.observe(self.bot, self.wire, b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=first.client_request_id, result=b.ItemStackNetResult.SUCCESS, containers=[
                b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName.CURSOR_CONTAINER),
                    slots=[b.ItemStackResponseSlotInfo(
                        requested_slot=0, slot=0, amount=2, item_stack_net_id=b.ItemStackNetId(raw_id=40),
                        custom_name=b.RedactableString(unredacted_string="", redacted_string=None),
                        durability_correction=0,
                    )],
                ),
            ],
        )]))
        await self.wait_for(run, lambda _: len(requests()) == 2)
        second = requests()[1]
        self.assertEqual((second.actions[0].amount, second.actions[0].source.net_id_variant), (2, 40))
        await fixture.observe(self.bot, self.wire, b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=second.client_request_id, result=b.ItemStackNetResult.FAILED_TO_VALIDATE_SRC_SLOT,
            containers=None,
        )]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [
            {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}},
            {"result": {"name": "FAILED_TO_VALIDATE_SRC_SLOT"}, "client_request_id": {"raw_id": -3}},
        ])
        self.assertEqual(len(requests()), 2)

    async def test_click_window_slot_projects_none_and_the_resident_verdict(self):
        b = self.bot.protocol.binding
        empty = b.SerializedNetworkItemStackDescriptor()
        apples = b.SerializedNetworkItemStackDescriptor(id=883, stack_size=5, net_id_variant=3)
        slots = [empty] * 36
        slots[12] = apples
        for packet in (
            b.ContainerOpenPacket(container_id=2, type=b.ContainerType.WORKBENCH,
                                  pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=slots),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[empty]),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)
        run = await self.start("""
async def main(bot):
    empty = await bot.click_window_slot(11)
    reply = await bot.click_window_slot(slot=12, button='right', area='inventory', timeout=5)
    return [empty, reply, bot.inventory_slots[12].count, bot.last_cursor_observation.count]
""")

        def requests():
            return [request for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)
                    for request in packet.requests]

        await self.wait_for(run, lambda _: bool(requests()))
        request, = requests()
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.TakeActionData)
        self.assertEqual((action.amount, action.source.slot, action.destination.slot), (3, 12, 0))
        self.wire.incoming.put_nowait(write_batch([RawPacket(b.ItemStackResponsePacket.ID, bytes.fromhex(
            "01000101020c00010c0c0201060000003b0001000003010c000000",
        ))]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [None, {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}}, 2, 3])
        self.assertEqual(len(requests()), 1)

    async def test_crafting_click_projects_none_and_matching_verdicts_in_the_worker(self):
        b = self.bot.protocol.binding
        cells = [b.SerializedNetworkItemStackDescriptor()] * 32
        cells[28] = b.SerializedNetworkItemStackDescriptor(id=883, stack_size=5, net_id_variant=31)
        for packet in (
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            b.ContainerOpenPacket(container_id=2, type=b.ContainerType.INVENTORY,
                                  pos=b.BlockPos(x=0, y=-59, z=0), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=cells),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)
        run = await self.start("""
async def main(bot):
    empty = await bot.click_window_slot(29, area='crafting')
    take = await bot.click_window_slot(28, area='crafting', button='right', timeout=5)
    place = await bot.click_window_slot(31, area='crafting', button='right', timeout=5)
    return [empty, take, place, bot.last_cursor_observation.count]
""")

        def requests():
            return [req for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)
                    for req in packet.requests]

        def address(part):
            return int(part.full_container_name.name), part.slot, int(part.net_id_variant or 0)

        for index, kind, amount, source, target, corrections in (
            (0, "TakeActionData", 3, (13, 28, 31), (59, 0, 0), ((13, 28, 2, 31), (59, 0, 3, 42))),
            (1, "PlaceActionData", 1, (59, 0, 42), (13, 31, 0), ((59, 0, 2, 42), (13, 31, 1, 43))),
        ):
            await self.wait_for(run, lambda _: len(requests()) > index)
            request = requests()[index]
            action, = request.actions
            self.assertEqual((type(action).__name__, action.amount, address(action.source), address(action.destination)),
                             (kind, amount, source, target))
            groups = [
                b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName(domain)),
                    slots=[b.ItemStackResponseSlotInfo(slot=slot, requested_slot=slot, amount=count,
                                                       item_stack_net_id=b.ItemStackNetId(raw_id=stack_id))],
                )
                for domain, slot, count, stack_id in corrections
            ]
            self.wire.push(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS, containers=groups,
            )]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [
            None, {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}},
            {"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -3}}, 2,
        ])
        self.assertEqual(len(requests()), 2)

    async def test_chest_cursor_swap_projects_the_resident_verdict_and_slot(self):
        from endpilot.block_data import _catalog

        b = self.bot.protocol.binding
        position = (1, 100, 2)
        chest_id = next(index for index, state in enumerate(_catalog()[0])
                        if state is not None and state.name == "minecraft:chest")
        await self.update_block(position, chest_id)
        apple = b.SerializedNetworkItemStackDescriptor(id=883, stack_size=3, net_id_variant=6)
        stick = b.SerializedNetworkItemStackDescriptor(id=323, stack_size=7, net_id_variant=4)
        slots = [b.SerializedNetworkItemStackDescriptor() for _ in range(27)]
        slots[14] = stick
        for packet in (
            b.ContainerOpenPacket(container_id=2, type=b.ContainerType.CONTAINER,
                                  pos=b.BlockPos(x=1, y=100, z=2), entity_unique_id=-1),
            b.InventoryContentPacket(inventory_id=2, slots=slots),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[apple]),
        ):
            await test_scheduled_input.ScheduledInputTests().observe(self.bot, self.wire, packet)
        run = await self.start("""
async def main(bot):
    try:
        await bot.swap_cursor_with_container(27)
    except ValueError:
        pass
    else:
        raise AssertionError('accepted a slot outside the chest')
    result = await bot.swap_cursor_with_container(slot=14, timeout=5)
    stack = bot.container_slots[14]
    return [result, stack.item_id, stack.count, stack.net_id, bot.last_cursor_observation.count]
""")

        def requests():
            return [packet.requests[0] for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket)]

        await self.wait_for(run, lambda _: bool(requests()))
        request, = requests()
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.SwapActionData)
        for address, expected in ((action.source, (59, 0, 6)), (action.destination, (7, 14, 4))):
            self.assertEqual((int(address.full_container_name.name), address.slot, address.net_id_variant), expected)
        self.wire.incoming.put_nowait(write_batch([RawPacket(b.ItemStackResponsePacket.ID, bytes.fromhex(
            "01000101023b000100000701080000000700010e0e03010c000000",
        ))]))
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"], [{"result": {"name": "SUCCESS"}, "client_request_id": {"raw_id": -1}},
                                           883, 3, 6, 7])
        self.assertEqual(len(requests()), 1)

    async def test_stalled_pipe_does_not_block_stop_and_reports_overflow(self):
        offered = []
        released = []

        def subscribe(callback):
            offered.append(callback)
            return lambda: released.append(True)

        with patch.object(self.bot, "subscribe_chat", subscribe):
            for flood in (False, True):
                run = await self.start("""
import ctypes
import os

async def main(bot):
    bot.subscribe_chat(lambda event: None)
    print('native call ready')
    if os.name == 'nt':
        ctypes.PyDLL('kernel32').Sleep(60_000)
    else:
        ctypes.PyDLL(None).sleep(60)
""")
                await self.wait_for(run, lambda status: "native call ready" in self.text(status))
                # More data than a pipe can carry with its worker reader parked.
                event = ChatMessage("fixture", "a" * (256 * 1024))
                offered[-1](event)
                await asyncio.sleep(0.02)
                before = self.bot.get_tick()
                async with asyncio.timeout(2):
                    self.assertGreater(await self.bot.wait_ticks(1), before)
                    if flood:
                        for _ in range(12):
                            offered[-1](event)
                        failed = await self.completed(run)
                        self.assertEqual(failed["state"], "failed")
                        self.assertIn("not consuming", failed["error"]["message"])
                    else:
                        self.assertEqual((await self.scripts.stop_script(run))["state"], "stopped")
        self.assertEqual(released, [True, True])

    async def test_slow_worker_callback_overflow_releases_subscription_and_keeps_bot_usable(self):
        notices = []
        released = asyncio.Event()

        def subscribe(callback):
            notices.append(callback)
            return released.set

        with patch.object(self.bot, "subscribe_chat", subscribe):
            run = await self.start("""
import asyncio

async def main(bot):
    def callback(event):
        print('callback entered', flush=True)
        while True: pass
    bot.subscribe_chat(callback)
    print('subscribed', flush=True)
    await asyncio.Event().wait()
""")
            await self.wait_for(run, lambda status: "subscribed\n" in self.text(status))
            callback, = notices
            callback(ChatMessage("fixture", "first"))
            await self.wait_for(run, lambda status: "callback entered\n" in self.text(status))
            # Pace these small frames so the host writer keeps draining. The
            # separate worker reader must bound its own pending callbacks.
            for index in range(192):
                if (await self.scripts.observe_script(run))["state"] != "running":
                    break
                callback(ChatMessage("fixture", str(index)))
                await asyncio.sleep(0.02)
            failed = await self.completed(run)
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(failed["error"]["message"], "MCP script worker notification queue is full")
        self.assertTrue(released.is_set())
        before = self.bot.get_tick()
        self.assertGreater(await self.bot.wait_ticks(1), before)

    async def test_observe_waits_for_output_without_sharing_cancellation(self):
        ready, release = asyncio.Event(), asyncio.Event()

        async def hold(ticks):
            self.assertEqual(ticks, 1)
            ready.set()
            await release.wait()

        with patch.object(self.bot, "wait_ticks", hold):
            run = await self.start("""
import sys

async def main(bot):
    await bot.wait_ticks(1)
    sys.stdout.write('new output')
    return 42
""")
            async with asyncio.timeout(7):
                await ready.wait()
                snapshot = await self.scripts.observe_script(run)
                self.assertEqual((snapshot["state"], snapshot["output"]), ("running", []))

                async def observe(entered):
                    entered.set()
                    return await self.scripts.observe_script(run, cursor=0, wait_seconds=10)

                first, second = asyncio.Event(), asyncio.Event()
                cancelled = asyncio.create_task(observe(first))
                observer = asyncio.create_task(observe(second))
                self.addCleanup(cancelled.cancel)
                self.addCleanup(observer.cancel)
                await asyncio.gather(first.wait(), second.wait())
                self.assertFalse(cancelled.done() or observer.done())
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                self.assertFalse(observer.done())

                self.assertEqual(await self.scripts.observe_script(run, wait_seconds=.01), snapshot)
                release.set()
                result = await observer
                self.assertEqual((result["cursor"], result["lost"], self.text(result)), (1, 0, "new output"))
                terminal = await self.scripts.observe_script(run, cursor=1, wait_seconds=10)
                self.assertEqual((terminal["state"], terminal["result"], terminal["output"]), ("succeeded", 42, []))

        for invalid in (-1, 31, float("nan"), float("inf")):
            with self.subTest(wait_seconds=invalid), self.assertRaisesRegex(ValueError, "between 0 and 30"):
                await self.scripts.observe_script(run, wait_seconds=invalid)

    async def test_stop_before_spawning_and_report_dropped_output(self):
        early = await self.start("async def main(bot): raise AssertionError('script was executed')")
        self.assertEqual((await self.scripts.stop_script(early))["state"], "stopped")
        with patch("endpilot._mcp_scripts._OUTPUT_CHUNKS", 2), patch("endpilot._mcp_scripts._CHUNK_SIZE", 4):
            run = await self.start("async def main(bot): print('abcdefghijklmnop', end='')")
            status = await self.completed(run)
        self.assertEqual(status["cursor"], 4)
        self.assertEqual(status["lost"], 2)
        self.assertEqual(self.text(status), "ijklmnop")
        self.assertEqual(self.text(await self.scripts.observe_script(run, 3)), "mnop")
        self.assertEqual((await self.scripts.observe_script(run, 4))["output"], [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX signal semantics")
    async def test_hard_stop_worker_that_ignores_sigterm(self):
        run = await self.start("""
import signal

async def main(bot):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print('ready')
    while True: pass
""")
        await self.wait_for(run, lambda status: "ready\n" in self.text(status))
        async with asyncio.timeout(2):
            self.assertEqual((await self.scripts.stop_script(run))["state"], "stopped")


class MCPScriptRecipeTests(unittest.IsolatedAsyncioTestCase):
    join = test_recipe_auto_tags.RecipeAutoTagTests.join
    deliver = test_recipe_auto_tags.RecipeAutoTagTests.deliver
    item = test_recipe_auto_tags.RecipeAutoTagTests.item
    verdict = test_recipe_auto_tags.RecipeAutoTagTests.verdict
    start = MCPScriptTests.start
    wait_for = MCPScriptTests.wait_for
    completed = MCPScriptTests.completed

    async def asyncSetUp(self):
        self.enterContext(test_scheduled_input.ManualClock().patch_scheduler())
        await self.join()
        self.scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(self.scripts.close)

    async def test_recipe_queries_copy_nested_plans_and_crafting_returns_matched_verdict(self):
        b = self.b
        oak = b.SerializedRecipeIngredient(descriptor={"name": "minecraft:oak_planks"}, stack_size=1, aux_value=0)
        birch = b.SerializedRecipeIngredient(descriptor={"name": "minecraft:birch_planks"}, stack_size=2, aux_value=0)
        blank = b.SerializedRecipeIngredient(stack_size=0, aux_value=32767)
        data = b"\0" * 10
        output = b.SerializedNetworkItemInstanceDescriptor(id=3, stack_size=1, user_data_buffer=data)
        catalog = b.CraftingDataPacket(shaped_recipes=[b.ShapedRecipePayload(
            recipe_id="test:mcp_craft", net_id=40, width=2, height=2, tag="crafting_table",
            ingredients=[oak, blank, birch, blank], results=[output],
        )])
        await self.deliver(catalog, b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY,
                                                            slots=[self.item(1, 1, net_id=21),
                                                                   self.item(2, 2, net_id=22), self.item()]))
        baseline = len(self.wire.sent)
        sent = asyncio.Queue()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: sent.put_nowait(None) if packet_id == b.ItemStackRequestPacket.ID else None,
        ))
        run = await self.start("""
async def main(bot):
    recipe, = bot.recipes_all('minecraft:crafting_table', grid_size=2)
    available, = bot.recipes_for('minecraft:crafting_table', grid_size=2)
    plan = bot.plan_recipe_delta(available.net_id)
    assert plan.recipe.shape[1] is None and plan.recipe.results[0].user_data_buffer == '00' * 10
    assert plan.recipe.results[0].user_data_hex == '00' * 10
    assert plan.recipe.results[0].user_data_bytes == bytes(10)
    assert plan.materials[1][0].name == 'minecraft:birch_planks'
    assert bot.recipes_for('minecraft:crafting_table', min_result_count=2) == []
    assert bot.plan_recipe_delta(recipe.recipe_id, times=2) is None
    try:
        await bot.craft_recipe_auto(recipe.recipe_id, 2, times=2)
    except ValueError as error:
        assert 'not enough' in str(error)
    else:
        raise AssertionError('unexpected craft with insufficient materials')
    rejected = await bot.craft_recipe_auto(recipe.recipe_id, 2)
    accepted = await bot.craft_recipe_auto(available.net_id, 2)
    assert rejected.result.name == 'ERROR' and accepted.result.name == 'SUCCESS'
    assert bot.recipes_for('minecraft:crafting_table') == []
    assert bot.plan_recipe_delta(recipe.net_id) is None
    return {'recipe': recipe, 'available': available, 'plan': plan, 'replies': [rejected, accepted],
            'output': bot.inventory_slots[2].count, 'player_id': bot.player_id}
""")
        replies = []
        for name in ("ERROR", "SUCCESS"):
            await self.wait_for(run, lambda _: not sent.empty())
            sent.get_nowait()
            packet = self.wire.sent[-1]
            self.assertIsInstance(packet, b.ItemStackRequestPacket)
            request, = packet.requests
            request_id = request.client_request_id.raw_id
            self.assertEqual(request.actions[0].recipe_net_id, 40)
            self.assertEqual(request.actions[0].num_crafts, 1)
            corrections = ((0, 0, None), (1, 0, None), (2, 1, 23)) if name == "SUCCESS" else ()
            await self.deliver(b.ItemStackResponsePacket(responses=[self.verdict(request_id, *corrections, result=name)]))
            replies.append({"result": {"name": name}, "client_request_id": {"raw_id": request_id}})
        final = await self.completed(run)
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual([type(packet) for packet in self.wire.sent[baseline:]], [b.ItemStackRequestPacket] * 2)
        self.assertEqual(self.wire.closed, False)
        first = {"name": "minecraft:oak_planks", "tag": None, "count": 1, "aux_value": 0}
        second = {"name": "minecraft:birch_planks", "tag": None, "count": 2, "aux_value": 0}
        recipe = {"recipe_id": "test:mcp_craft", "net_id": 40, "kind": "shaped_recipes", "tag": "crafting_table",
                  "ingredients": [first, second], "results": [
                      {"item_id": 3, "name": "minecraft:crafting_table", "item_name": "minecraft:crafting_table",
                       "count": 1, "aux_value": 0,
                       "block_runtime_id": 0, "user_data_buffer": data.hex()},
                  ], "width": 2, "height": 2, "shape": [first, None, second, None]}
        oak_amount = {"item_id": 1, "count": 1, "aux_value": 0, "name": first["name"], "item_name": first["name"]}
        birch_amount = {"item_id": 2, "count": 2, "aux_value": 0, "name": second["name"], "item_name": second["name"]}
        self.assertEqual(final["result"], {
            "recipe": recipe, "available": recipe, "replies": replies, "output": 1, "player_id": 7,
            "plan": {"recipe": recipe, "times": 1, "materials": [[oak_amount], [birch_amount]], "delta": [
                oak_amount | {"count": -1}, birch_amount | {"count": -2},
                {"item_id": 3, "aux_value": 0, "count": 1, "name": "minecraft:crafting_table",
                 "item_name": "minecraft:crafting_table"},
            ]},
        })


class MCPScriptTradingTests(unittest.IsolatedAsyncioTestCase):
    deliver = test_recipe_auto_tags.RecipeAutoTagTests.deliver
    item = test_recipe_auto_tags.RecipeAutoTagTests.item
    native_recipe = staticmethod(test_trading.TradeManyTests.native_recipe)
    player_slot = staticmethod(test_trading.TradeManyTests.player_slot)
    input_slot = staticmethod(test_trading.TradeManyTests.input_slot)
    start = MCPScriptTests.start
    wait_for = MCPScriptTests.wait_for
    completed = MCPScriptTests.completed

    async def asyncSetUp(self):
        from bedrock_protocol import nbt

        self.enterContext(test_scheduled_input.ManualClock().patch_scheduler())
        self.bot = Bot("TradeFixture", protocol=2225)
        self.addAsyncCleanup(self.bot.close)
        self.wire = await test_scheduled_input.ScheduledInputTests().join(self.bot)
        self.b = b = self.bot.protocol.binding
        self.player = MCPPlayer()
        self.player.bot = self.bot
        self.scripts = MCPScripts(self.player)
        self.addAsyncCleanup(self.scripts.close)
        names = ("minecraft:emerald", "minecraft:book", "minecraft:enchanted_book", "minecraft:stick")
        self.bot._session._replace_item_registry(b.ItemRegistryPacket(items=[
            b.ItemData(id=item_id, name=name) for item_id, name in enumerate(names, 1)
        ]))
        slots = [self.item(1, 18, net_id=100), self.item(2, 2, net_id=200), *(self.item() for _ in range(34))]
        await self.deliver(
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=slots),
            b.UpdateTradePacket(container_id=7, type=b.ContainerType.TRADE, size=1, trader_tier=0,
                                entity_unique_id=42, last_trading_player=1, display_name="Librarian",
                                use_new_trade_screen=True, using_economy_trade=True, data=nbt.CompoundTag({
                                    "Recipes": nbt.ListTag([self.native_recipe(123)], int(nbt.Type.COMPOUND)),
                                })),
        )
        self.sent = asyncio.Queue()
        self.addCleanup(self.bot.packets.subscribe_sent(
            lambda packet_id: self.sent.put_nowait(None) if packet_id == b.ItemStackRequestPacket.ID else None,
        ))

    async def request(self, run):
        await self.wait_for(run, lambda _: not self.sent.empty())
        self.sent.get_nowait()
        packet = self.wire.sent[-1]
        self.assertIsInstance(packet, self.b.ItemStackRequestPacket)
        request, = packet.requests
        return request

    async def reply(self, request, *rows, verdict="SUCCESS"):
        b = self.b
        groups = [b.ItemStackResponseContainerInfo(
            full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
            slots=[b.ItemStackResponseSlotInfo(requested_slot=slot, slot=slot, amount=amount,
                                               item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id))],
        ) for name, slot, amount, net_id in rows]
        response = b.ItemStackResponseInfo(client_request_id=request.client_request_id, result=b.ItemStackNetResult[verdict],
                                           containers=groups or None)
        await self.deliver(b.ItemStackResponsePacket(responses=[response]))

    async def test_cancelled_trade_keeps_pending_progress_and_late_inventory_on_the_same_connection(self):
        run = await self.start("""
import asyncio

async def main(bot):
    assert bot.trade_offers.offers[0].buy_b.name == 'minecraft:book'
    trade = asyncio.create_task(bot.trade_many(123, 3))
    await bot.wait_for_inventory_item_count(4, 1)
    trade.cancel('script paused the trade')
    try:
        await trade
    except asyncio.CancelledError as error:
        assert error.trade_progress.confirmed_count == 1
        assert error.trade_progress.requests[-1].status == 'unconfirmed'
        raise
""")
        ids = []
        for round_number in (1, 2):
            for ingredient, count, net_id in ((1, 9, 100), (2, 1, 200)):
                request = await self.request(run)
                ids.append(request.client_request_id.raw_id)
                remaining = count if round_number == 1 else 0
                await self.reply(request, self.player_slot(ingredient - 1, remaining, net_id if remaining else None),
                                 self.input_slot(ingredient, count, 500 + ingredient))
            exchange = await self.request(run)
            ids.append(exchange.client_request_id.raw_id)
            destination = exchange.actions[-1].destination.slot
            if round_number == 1:
                await self.reply(exchange, self.input_slot(1, 0), self.input_slot(2, 0),
                                 self.player_slot(destination, 1, 701))
        await self.deliver(self.b.InventorySlotPacket(inventory_id=self.b.ContainerID.INVENTORY, slot=35,
                                                      item=self.item(4, 1, net_id=810)))
        ended = await self.completed(run)
        self.assertEqual(ended["state"], "failed", ended)
        self.assertEqual(ended["error"]["error_type"], "CancelledError")
        self.assertEqual(ended["error"]["message"], "script paused the trade")
        progress = ended["error"]["attributes"]["trade_progress"]
        self.assertEqual((progress["stop_reason"], progress["confirmed_count"], progress["requested"]), ("cancelled", 1, 3))
        self.assertEqual([row["request_id"] for row in progress["requests"]], ids)
        self.assertEqual(progress["requests"][-1], {
            "trade": 2, "request_id": ids[-1], "ingredient": None, "inventory_slot": destination,
            "status": "unconfirmed", "verdict": None,
        })
        self.assertTrue(all(row["status"] == "confirmed" and row["verdict"] == "SUCCESS"
                            for row in progress["requests"][:-1]))
        await self.reply(exchange, self.input_slot(1, 0), self.input_slot(2, 0),
                         self.player_slot(destination, 1, 702))
        self.assertEqual(await self.completed(run), ended)
        self.assertTrue(self.sent.empty())
        self.assertFalse(self.wire.closed)
        self.assertEqual((await self.player.session_status())["state"], "connected")
        next_run = await self.start("""
async def main(bot):
    return [bot.player_id, bot.trade_offers.window_id, bot.inventory_count(3)]
""")
        self.assertEqual((await self.completed(next_run))["result"], [1, 7, 2])

    async def test_trade_timeout_keeps_the_submitted_id_and_unknown_verdict(self):
        run = await self.start("""
async def main(bot):
    return await bot.trade_many(123, 1, timeout=0.4)
""")
        request = await self.request(run)
        ended = await self.completed(run)
        self.assertEqual(ended["state"], "failed", ended)
        self.assertEqual(ended["error"]["error_type"], "TimeoutError")
        self.assertEqual(ended["error"]["attributes"]["trade_progress"], {
            "recipe_net_id": 123, "requested": 1, "window_id": 7, "trader_unique_id": 42,
            "stop_reason": "timeout", "confirmed_count": 0, "requests": [
                {"trade": 1, "request_id": request.client_request_id.raw_id, "ingredient": 1,
                 "inventory_slot": 0, "status": "unconfirmed", "verdict": None},
            ],
        })
        self.assertEqual(self.bot.inventory_count(1), 18)
        self.assertTrue(self.sent.empty())

    async def test_settled_trade_reply_survives_local_cancellation(self):
        run = await self.start("""
import asyncio

async def main(bot):
    channel = bot._channel
    start = channel.start
    replies = []
    def capture(*args, **kwargs):
        started = start(*args, **kwargs)
        replies.append(started[1])
        return started
    channel.start = capture
    trade = asyncio.create_task(bot.trade_many(123, 0))
    await asyncio.sleep(0)
    assert 'value' in replies[0].result(timeout=5)
    trade.cancel('pause after reply')
    await trade
""")
        ended = await self.completed(run)
        self.assertEqual(ended["state"], "failed", ended)
        self.assertEqual(ended["error"], {"error_type": "CancelledError", "message": "pause after reply",
                                         "attributes": {"trade_progress": {
                                             "recipe_net_id": 123, "requested": 0, "window_id": 7, "trader_unique_id": 42,
                                             "stop_reason": "complete", "confirmed_count": 0, "requests": [],
                                         }}})
        self.assertTrue(self.sent.empty())

    async def test_trade_distinguishes_rejection_from_a_step_blocked_before_send(self):
        script = "async def main(bot): return await bot.trade_many(123, 1)"
        rejected = await self.start(script)
        request = await self.request(rejected)
        await self.reply(request, verdict="ERROR")
        observed = (await self.completed(rejected))["result"]
        self.assertEqual((observed["stop_reason"], observed["confirmed_count"]), ("rejected", 0))
        self.assertEqual(observed["requests"], [{
            "trade": 1, "request_id": request.client_request_id.raw_id, "ingredient": 1,
            "inventory_slot": 0, "status": "rejected", "verdict": "ERROR",
        }])

        plan = self.bot._trading._plan

        def invalidate_destination(*args):
            proposal = plan(*args)
            self.bot._inventory._unconfirmed_transfer_slots.add(proposal[1])
            return proposal

        with patch.object(self.bot._trading, "_plan", side_effect=invalidate_destination):
            blocked = await self.start(script)
            observed = (await self.completed(blocked))["result"]
        self.assertEqual((observed["stop_reason"], observed["confirmed_count"]), ("inventory_unobserved", 0))
        self.assertEqual(observed["requests"], [{
            "trade": 1, "request_id": request.client_request_id.raw_id - 2, "ingredient": 1,
            "inventory_slot": 0, "status": "not_sent", "verdict": None,
        }])
        self.assertTrue(self.sent.empty())
        self.assertEqual(self.bot.inventory_count(1), 18)


class MCPScriptPlacementTests(test_placement._PlacementHarness):
    async def test_direct_placement_result_contains_both_nested_observations(self):
        scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(scripts.close)
        submitted = asyncio.Event()

        def mark(packet_id):
            if packet_id == self.b.InventoryTransactionPacket.ID:
                submitted.set()

        unsubscribe = self.packets.subscribe_sent(mark)
        self.addCleanup(unsubscribe)
        run = (await scripts.run_script(source="""
async def main(bot, support, runtime):
    return await bot.place_block(support, face=1, expected_runtime_id=runtime, timeout=4)
""", args=[test_placement.SUPPORT, test_placement.PLACED_ID]))["run_id"]
        async with asyncio.timeout(7):
            await submitted.wait()
            await self.deliver(self.block(test_placement.TARGET, test_placement.PLACED_ID), self.slot(3, net_id=22))
            while (result := await scripts.observe_script(run))["state"] == "running":
                await asyncio.sleep(0.005)
        self.assertEqual(result["state"], "succeeded", result)
        result = result["result"]
        self.assertEqual(result["target"], list(test_placement.TARGET))
        self.assertTrue(result["submitted"])
        self.assertEqual(result["reason"], "observations_complete")
        self.assertEqual(result["world_change"]["after"]["runtime_id"], test_placement.PLACED_ID)
        self.assertEqual(result["inventory_change"]["after"]["count"], 3)

    async def test_script_cancellation_keeps_actual_host_placement_progress(self):
        scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(scripts.close)
        submitted = asyncio.Event()

        def mark(packet_id):
            if packet_id == self.b.InventoryTransactionPacket.ID:
                submitted.set()

        self.addCleanup(self.packets.subscribe_sent(mark))
        run = (await scripts.run_script(source="""
import asyncio

async def main(bot, support, target, runtime):
    observation = asyncio.create_task(bot.wait_for_block_update(target, timeout=4))
    await asyncio.sleep(0)
    placing = asyncio.create_task(bot.place_block(support, face=1, expected_runtime_id=runtime, timeout=4))
    await observation
    placing.cancel('script cancellation')
    try:
        await placing
    except asyncio.CancelledError as error:
        receipt = error.placement_progress
        return [str(error), receipt.reason, receipt.submitted, receipt.world_change.after.runtime_id,
                receipt.inventory_change]
""", args=[test_placement.SUPPORT, test_placement.TARGET, test_placement.PLACED_ID]))["run_id"]
        async with asyncio.timeout(7):
            await submitted.wait()
            await self.deliver(self.block(test_placement.TARGET, test_placement.PLACED_ID))
            while (result := await scripts.observe_script(run))["state"] == "running":
                await asyncio.sleep(0.005)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"], ["script cancellation", "cancelled", True, test_placement.PLACED_ID, None])


class MCPScriptEntityPlacementTests(test_placement._EntityPlacementHarness):
    async def test_stop_and_connection_cleanup_release_only_the_worker_completion_subscriptions(self):
        scripts = MCPScripts(SimpleNamespace(connected_bot=lambda: self.bot))
        self.addAsyncCleanup(scripts.close)
        registered = self.bot._entity_placement_completion_observers
        originals = registered.copy()

        async def start_subscription():
            run = (await scripts.run_script(source="""
import asyncio

async def main(bot):
    bot.subscribe_entity_placement_completions(lambda event: None)
    print('subscribed', flush=True)
    await asyncio.Future()
"""))["run_id"]
            while True:
                status = await scripts.observe_script(run)
                self.assertEqual(status["state"], "running", status)
                if any("subscribed" in row["text"] for row in status["output"]):
                    break
                await asyncio.sleep(.01)
            self.assertEqual(len(registered), len(originals) + 1)
            return run

        async with asyncio.timeout(12):
            stopped = await start_subscription()
            self.assertEqual((await scripts.stop_script(stopped))["state"], "stopped")
            self.assertEqual(registered, originals)
            disconnected = await start_subscription()
            await scripts.close()
            self.assertEqual((await scripts.observe_script(disconnected))["state"], "stopped")
            self.assertEqual(registered, originals)
