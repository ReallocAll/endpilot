"""Exercise the shared follow script using its public Bot inputs and observations."""

import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from endpilot import Bot, NavigationResult, NavigationTarget
from endpilot._mcp_scripts import MCPScripts
from endpilot.blocks import BlockChange, BlockObservation, DimensionBounds
from endpilot.entities import EntityHealthEvent, EntityLifecycleEvent, EntityState
from endpilot.login import SessionEnd
from endpilot.movement import MovementState
import test_scheduled_input

_SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "follow_navigation.py"
_NAMESPACE = {"__name__": "follow_example"}
exec(compile(_SCRIPT.read_bytes(), str(_SCRIPT), "exec"), _NAMESPACE)
main = _NAMESPACE["main"]


class FollowBot:
    def __init__(self):
        self.entities = {}
        self.actors = {}
        self.uuids = {}
        self.movement_state = MovementState((0.5, 100, 0.5), (0, 0, 0), True, 0, False, False, False, False)
        self.dimension_bounds = DimensionBounds(0, -64, 320, "vanilla_default")
        self.is_changing_dimension = self.is_dead = False
        self.session_end = None
        self.subscriptions = {}
        self.use = asyncio.Queue()
        self.reads = 0
        self.released = asyncio.Event()
        self.death = asyncio.Event()
        self.transition = asyncio.Event()

    def _subscribe(self, topic, callback):
        self.subscriptions[topic] = callback
        return lambda: self.subscriptions.pop(topic)

    def subscribe_session_end(self, callback):
        return self._subscribe("session", callback)

    def subscribe_entity_lifecycle(self, callback):
        return self._subscribe("lifecycle", callback)

    def subscribe_entity_movement(self, callback):
        return self._subscribe("movement", callback)

    def subscribe_player_list_updates(self, callback, *, action):
        assert action == "add"
        return self._subscribe("player_list", callback)

    def subscribe_entity_health_events(self, callback, *, kind):
        assert kind == "death"
        return self._subscribe("death", callback)

    def subscribe_block_changes(self, callback):
        return self._subscribe("blocks", callback)

    def subscribe_column_coverage(self, callback):
        return self._subscribe("coverage", callback)

    @property
    def observed_entities(self):
        self.reads += 1
        return tuple(self.entities.values())

    def observed_navigation_target(self, runtime_id):
        feet = self.actors[runtime_id]
        if feet is None:
            return None
        return NavigationTarget(self.entities[runtime_id], feet, self.uuids[runtime_id])

    async def wait_for_death(self, *, timeout):
        assert timeout is None
        await self.death.wait()

    async def wait_for_dimension_change(self, *, timeout):
        assert timeout is None
        await self.transition.wait()

    async def navigate(self, goal, *, rules, follow, ticks, timeout):
        outcome = asyncio.get_running_loop().create_future()
        options = {"rules": rules, "follow": follow, "ticks": ticks, "timeout": timeout}
        self.use.put_nowait((goal, options, outcome))
        try:
            return await outcome
        finally:
            self.released.set()

    def actor(self, entity_id, runtime_id, x, *, name=None, feet=True, appears=False, player_uuid=None):
        kind = "minecraft:player" if name else "minecraft:villager_v2"
        raw = (x, 101.62 if name else 100, 0.5)
        entity = EntityState(entity_id, runtime_id, kind, raw, name=name)
        self.entities[runtime_id] = entity
        self.actors[runtime_id] = (x, 100, 0.5) if feet else None
        self.uuids[runtime_id] = (player_uuid or f"00000000-0000-0000-0000-{entity_id:012x}") if name else None
        if appears:
            self.subscriptions["lifecycle"](EntityLifecycleEvent("entered", entity, "spawn_packet"))
        return entity

    def left(self, runtime_id, reason="remove_actor"):
        entity = self.entities.pop(runtime_id)
        self.actors.pop(runtime_id)
        self.uuids.pop(runtime_id)
        self.subscriptions["lifecycle"](EntityLifecycleEvent("left", entity, reason))

    def move(self, entity):
        self.subscriptions["movement"](SimpleNamespace(entity=entity, on_ground=True))

    def open_door(self, x, *, dimension=0):
        self.subscriptions["blocks"](BlockChange(dimension, None, BlockObservation((x, 100, 0), 19, 0, False)))


class FollowExampleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = FollowBot()
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))

    def start(self, **args):
        task = asyncio.create_task(main(self.bot, **args))

        async def cleanup():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        return task

    async def next_round(self):
        return await asyncio.wait_for(self.bot.use.get(), timeout=2)

    async def settle(self):
        # Navigation completion goes through a task and the outer wait.
        for _ in range(7):
            await asyncio.sleep(0)

    async def test_nearest_villager_reappears_with_the_same_id_after_view_loss(self):
        self.bot.actor(1, 11, 4, feet=False)
        target = self.bot.actor(2, 12, 5)
        self.bot.actor(3, 13, 7)
        task = self.start(entity_type="villager", rules={"allow_parkour": False})
        goal, options, outcome = await self.next_round()
        self.assertEqual(goal.entity_id, 2)
        self.assertTrue(options["follow"])
        rules = options["rules"]
        self.assertTrue(rules.allow_sprinting and rules.allow_swimming)
        self.assertFalse(rules.allow_parkour or rules.allow_open_doors)
        self.assertEqual((rules.max_digs, rules.max_placements), (0, 0))
        self.assertEqual((rules.open_passages, rules.pressure_passages), ((), ()))

        self.bot.left(target.runtime_id)
        outcome.set_result(NavigationResult("unknown", 0))
        await self.settle()
        self.bot.actor(3, 13, 1, appears=True)
        await self.settle()
        self.assertTrue(self.bot.use.empty())
        self.assertIn("confirmed observation", self.output.getvalue())

        original = self.bot.actor(2, 22, 4, appears=True)
        next_goal, next_options, _ = await self.next_round()
        self.assertEqual(next_goal.entity_id, 2)
        self.assertIs(next_options["rules"], rules)
        self.bot.subscriptions["death"](SimpleNamespace(entity=original))
        self.assertEqual(await asyncio.wait_for(task, timeout=2),
                         {"reason": "target_died", "detail": None, "entity_id": 2})
        self.assertTrue(self.bot.released.is_set())
        self.assertEqual(self.bot.subscriptions, {})

    async def test_named_player_waits_in_range_then_resumes_after_movement(self):
        self.bot.actor(3, 13, 1, name="Other")
        original = self.bot.actor(1, 11, 1, name="Runner")
        task = self.start(player="Runner")
        goal, _, outcome = await self.next_round()
        self.assertEqual(goal.entity_id, 1)
        outcome.set_result(NavigationResult("reached", 0))
        await self.settle()

        reads = self.bot.reads
        self.bot.open_door(2)
        self.bot.move(self.bot.actor(3, 13, 4, name="Other"))
        self.bot.move(original)
        await self.settle()
        self.assertEqual(self.bot.reads, reads)
        self.assertTrue(self.bot.use.empty())
        self.assertIn("0.50 blocks from the target", self.output.getvalue())

        self.bot.move(self.bot.actor(1, 11, 4, name="Runner"))
        moved, _, _ = await self.next_round()
        self.assertEqual(moved.entity_id, 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.bot.released.is_set())
        self.assertFalse(self.bot.subscriptions)

    async def test_blocked_follow_retries_after_a_local_terrain_update_and_cancels_idle(self):
        self.bot.actor(1, 11, 6, name="Runner")
        task = self.start(player="Runner")
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("unreachable", 3))
        await self.settle()
        self.assertIn("Waiting for a route (unreachable)", self.output.getvalue())
        reads = self.bot.reads
        self.bot.open_door(200)
        self.bot.open_door(2, dimension=1)
        await self.settle()
        self.assertEqual(self.bot.reads, reads)

        self.bot.open_door(2)
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("unreachable", 0))
        await self.settle()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.bot.subscriptions)

    async def test_budget_with_progress_and_target_motion_starts_another_round(self):
        self.bot.actor(1, 11, 6, name="Runner")
        task = self.start(player="Runner", ticks=20, timeout=2)
        _, options, outcome = await self.next_round()
        self.bot.move(self.bot.actor(1, 11, 8, name="Runner"))
        self.bot.movement_state = replace(self.bot.movement_state, feet_position=(2.5, 100, 0.5))
        outcome.set_result(NavigationResult("budget", 20))
        goal, next_options, outcome = await self.next_round()
        self.assertEqual(goal.entity_id, 1)
        self.assertEqual((next_options["ticks"], next_options["timeout"]), (20, 2))
        self.assertIs(next_options["rules"], options["rules"])
        outcome.set_result(NavigationResult("stopped", 0))
        self.assertEqual((await asyncio.wait_for(task, timeout=2))["reason"], "stopped")

    async def test_budget_with_progress_around_a_wall_keeps_following_a_stationary_target(self):
        self.bot.actor(1, 11, 6, name="Runner")
        task = self.start(player="Runner", ticks=20)
        _, options, outcome = await self.next_round()
        # The route initially moves west, away from the stationary player.
        self.bot.movement_state = replace(self.bot.movement_state, feet_position=(-1.5, 100, 0.5), moving=True)
        outcome.set_result(NavigationResult("budget", 20))

        goal, next_options, outcome = await self.next_round()
        self.assertEqual(goal.entity_id, 1)
        self.assertIs(next_options["rules"], options["rules"])
        outcome.set_result(NavigationResult("stopped", 0))
        self.assertEqual((await asyncio.wait_for(task, timeout=2))["reason"], "stopped")

    async def test_budget_without_horizontal_route_progress_waits_and_can_be_cancelled(self):
        self.bot.actor(1, 11, 6, name="Runner")
        origin = self.bot.movement_state
        for frames, feet, reason in (
            (0, origin.feet_position, None),
            (20, origin.feet_position, None),
            (20, (0.52, 100.12, 0.51), None),
            (0, (2.5, 100, 0.5), None),
            (20, (2.5, 100, 0.5), "input_release_unconfirmed"),
        ):
            with self.subTest(frames=frames, feet=feet, reason=reason):
                self.bot.movement_state = origin
                task = self.start(player="Runner", ticks=20)
                _, _, outcome = await self.next_round()
                self.bot.movement_state = replace(origin, feet_position=feet, correction_count=1)
                outcome.set_result(NavigationResult("budget", frames, reason=reason))
                await self.settle()

                reads = self.bot.reads
                self.assertTrue(self.bot.use.empty())
                await self.settle()
                self.assertEqual(self.bot.reads, reads)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(self.bot.subscriptions)

    async def test_session_end_wakes_wait_for_a_target(self):
        task = self.start(player="Runner")
        await self.settle()
        self.bot.session_end = SessionEnd("server_disconnect", reason_name="kicked")
        self.bot.subscriptions["session"](self.bot.session_end)
        self.assertEqual(await asyncio.wait_for(task, timeout=2),
                         {"reason": "disconnected", "detail": "kicked", "entity_id": None})
        self.assertFalse(self.bot.subscriptions)

    async def test_player_reappears_with_same_uuid_under_a_fresh_entity_id(self):
        self.bot.actor(1, 11, 6, name="Runner")
        player_uuid = self.bot.uuids[11]
        task = self.start(player="Runner")
        goal, _, outcome = await self.next_round()
        self.assertEqual(goal.expected_player_uuid, player_uuid)
        self.assertEqual(goal.expected_actor_type, "minecraft:player")

        self.bot.left(11)
        outcome.set_result(NavigationResult("unknown", 0))
        await self.settle()
        self.bot.actor(2, 12, 3, name="Runner", appears=True)
        await self.settle()
        self.assertTrue(self.bot.use.empty())
        reads = self.bot.reads
        self.bot.move(self.bot.actor(2, 12, 4, name="Runner"))
        await self.settle()
        self.assertEqual(self.bot.reads, reads)

        self.bot.actor(3, 13, 5, name="RenamedRunner", feet=False, appears=True, player_uuid=player_uuid)
        await self.settle()
        self.assertTrue(self.bot.use.empty())
        self.bot.move(self.bot.actor(3, 13, 5, name="RenamedRunner", player_uuid=player_uuid))
        goal, _, outcome = await self.next_round()
        self.assertEqual(goal.entity_id, 3)
        self.assertEqual(goal.expected_player_uuid, player_uuid)
        outcome.set_result(NavigationResult("stopped", 0))
        self.assertEqual((await asyncio.wait_for(task, timeout=2))["entity_id"], 3)

    async def test_departing_round_keeps_a_single_target_update(self):
        self.bot.actor(1, 11, 6, name="Runner")
        self.start(player="Runner")
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("unreachable", 0))
        self.bot.move(self.bot.actor(1, 11, 1, name="Runner"))
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("reached", 0))
        await self.settle()
        self.assertIn("0.50 blocks from the target", self.output.getvalue())
        self.assertTrue(self.bot.use.empty())

    async def test_departing_round_filters_a_door_at_the_latest_stance(self):
        self.bot.actor(1, 11, 28, name="Runner")
        self.start(player="Runner")
        _, _, outcome = await self.next_round()
        self.bot.movement_state = replace(self.bot.movement_state, feet_position=(18.5, 100, 0.5))
        outcome.set_result(NavigationResult("unreachable", 13))
        self.bot.open_door(20)
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("unreachable", 0))
        await self.settle()
        self.assertTrue(self.bot.use.empty())

    async def test_replacement_with_same_id_ends_the_follow(self):
        self.bot.actor(1, 11, 1, name="Runner")
        task = self.start(player="Runner")
        _, _, outcome = await self.next_round()
        outcome.set_result(NavigationResult("reached", 0))
        await self.settle()
        self.bot.left(11, reason="replaced")
        self.bot.actor(1, 11, 2, name="Runner", appears=True,
                       player_uuid="00000000-0000-0000-0000-000000000222")
        self.assertEqual(await asyncio.wait_for(task, timeout=2),
                         {"reason": "identity_unconfirmed", "detail": "replaced", "entity_id": 1})
        self.assertTrue(self.bot.use.empty())
        self.assertFalse(self.bot.subscriptions)


class FollowExampleMCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = FollowBot()
        self.player = SimpleNamespace(connected_bot=lambda: self.bot)
        with patch("endpilot._mcp_scripts.Path.cwd", return_value=_SCRIPT.parents[1]):
            self.scripts = MCPScripts(self.player)
        self.addAsyncCleanup(self.scripts.close)

    async def launch(self, **args):
        started = await self.scripts.run_script(path="examples/follow_navigation.py", args=args)
        return started["run_id"]

    async def wait_for_output(self, run_id, expected):
        cursor = 0
        output = ""
        async with asyncio.timeout(10):
            while expected not in output:
                status = await self.scripts.observe_script(run_id, cursor, wait_seconds=2)
                output += "".join(chunk["text"] for chunk in status["output"])
                self.assertEqual(status["state"], "running", status)
                cursor = status["cursor"]

    async def test_stop_during_movement_and_idle_keeps_the_borrowed_connection(self):
        self.bot.actor(2, 12, 5)
        run_id = await self.launch(entity_type="minecraft:villager_v2")
        goal, options, outcome = await asyncio.wait_for(self.bot.use.get(), timeout=10)
        self.assertEqual(goal.entity_id, 2)
        self.assertTrue(options["rules"].allow_parkour and options["follow"])
        self.assertEqual((await self.scripts.stop_script(run_id))["state"], "stopped")
        self.assertTrue(outcome.cancelled() and self.bot.released.is_set())
        self.assertFalse(self.bot.subscriptions)

        run_id = await self.launch(player="Runner")
        await self.wait_for_output(run_id, "Waiting for a confirmed observation")
        self.assertEqual((await self.scripts.stop_script(run_id))["state"], "stopped")
        self.assertFalse(self.bot.subscriptions)
        self.assertIs(self.player.connected_bot(), self.bot)
        self.assertIsNone(self.bot.session_end)

    async def test_stationary_player_wakes_after_the_late_roster_association(self):
        fixture = test_scheduled_input.ScheduledInputTests()
        script_bot = Bot("RosterFixture")
        self.addAsyncCleanup(script_bot.close)
        wire = await fixture.join(script_bot, position=(0.5, 101.62, 0.5))
        self.player.connected_bot = lambda: script_bot
        script_bot.navigate = self.bot.navigate
        b = script_bot.protocol.binding
        player_uuid = UUID(int=87)

        run_id = await self.launch(player="Runner")
        await self.wait_for_output(run_id, "Waiting for a confirmed observation")
        await fixture.observe(script_bot, wire, b.AddPlayerPacket(
            uuid=player_uuid, runtime_id=11, name="Runner", pos=b.Vec3(x=4.5, y=100, z=0.5),
        ))
        target = next(entity for entity in script_bot.observed_entities if entity.runtime_id == 11)
        self.assertEqual(target.entity_id, 0)
        self.assertIsNone(script_bot.observed_navigation_target(11))
        self.assertTrue(self.bot.use.empty())

        await fixture.observe(script_bot, wire, b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=player_uuid, id=42, name="Runner",
        )]))
        observed = script_bot.observed_navigation_target(11)
        self.assertEqual(observed.feet_position, (4.5, 100, 0.5))
        await self.wait_for_output(run_id, "Following Runner (entity 42)")
        goal, _, _ = await asyncio.wait_for(self.bot.use.get(), timeout=10)
        self.assertEqual((goal.entity_id, goal.expected_player_uuid), (42, str(player_uuid)))
        self.assertEqual((await self.scripts.stop_script(run_id))["state"], "stopped")
        self.assertIsNone(script_bot.session_end)

    async def test_target_death_is_reported_by_the_worker_while_parked(self):
        target = self.bot.actor(2, 12, 1, name="Runner")
        run_id = await self.launch(player="Runner")
        _, _, outcome = await asyncio.wait_for(self.bot.use.get(), timeout=10)
        outcome.set_result(NavigationResult("reached", 0))
        await self.wait_for_output(run_id, "Reached")
        self.bot.subscriptions["death"](EntityHealthEvent("death", target))
        cursor = 0
        async with asyncio.timeout(10):
            while True:
                status = await self.scripts.observe_script(run_id, cursor, wait_seconds=2)
                if status["state"] != "running":
                    break
                cursor = status["cursor"]
        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], {"reason": "target_died", "detail": None, "entity_id": 2})
        self.assertFalse(self.bot.subscriptions)
