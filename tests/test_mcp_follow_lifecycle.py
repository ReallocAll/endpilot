import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
import json
from pathlib import Path
import sys
import unittest
from uuid import UUID

from endpilot import Bot
from endpilot.mcp_server import create_server
from endpilot.protocol import Protocol, write_batch
from test_mcp_session import _accept_raknet
import test_scheduled_input


_IDLE = """
import asyncio

async def main(bot):
    assert bot.session_end is None
    unsubscribe = bot.subscribe_session_end(lambda event: None)
    try:
        print('waiting', flush=True)
        await asyncio.Event().wait()
    finally:
        unsubscribe()
"""


@unittest.skipUnless(find_spec("mcp") and find_spec("raknet"), "optional MCP and RakNet dependencies unavailable")
class MCPFollowLifecycleTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def connected(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from raknet.asyncio import create_server

        source = Path(__file__).resolve().parents[1] / "src"
        params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "endpilot.mcp_server"],
                                       env={"PYTHONPATH": str(source)}, cwd=str(source.parent))
        async with asyncio.timeout(20), await create_server(("127.0.0.1", 0)) as peer:
            async with stdio_client(params) as (incoming, outgoing), ClientSession(
                incoming, outgoing, read_timeout_seconds=5,
            ) as session:
                await session.initialize()
                async with asyncio.TaskGroup() as tasks:
                    connection = tasks.create_task(_accept_raknet(peer, 42))
                    await self.call(session, "connect", url=f"raknet://127.0.0.1:{peer.local_address[1]}")
                try:
                    yield session, connection.result()
                finally:
                    self.assertEqual(await self.call(session, "shutdown"), {"shutdown": True})

    async def call(self, session, name, **args):
        reply = await session.call_tool(name, args)
        self.assertFalse(reply.is_error, reply)
        if reply.structured_content is not None:
            return reply.structured_content
        return json.loads(reply.content[0].text)

    async def start(self, session, source):
        return (await self.call(session, "run_script", code=source, mode="worker"))["run_id"]

    async def observe(self, session, run, marker=None):
        cursor = 0
        while True:
            report = await self.call(session, "observe_script", run_id=run, cursor=cursor, wait_seconds=1)
            if report["state"] != "running" or (marker is not None and any(
                marker in chunk["text"] for chunk in report["output"]
            )):
                return report
            cursor = report["cursor"]

    @staticmethod
    async def send(wire, protocol, *packets):
        await wire.send(b"\xfe" + write_batch(protocol.encode(packet) for packet in packets))

    async def test_target_death_is_delivered_as_a_worker_snapshot(self):
        script = """
import asyncio

async def main(bot):
    seen = asyncio.get_running_loop().create_future()

    def health(event):
        if event.entity.entity_id == 202 and not seen.done():
            seen.set_result([event.kind, event.entity.entity_id, event.entity.runtime_id, event.entity.actor_type])

    unsubscribe = bot.subscribe_entity_health_events(health, kind='death')
    try:
        print('waiting', flush=True)
        return await seen
    finally:
        unsubscribe()
"""
        async with self.connected() as (session, wire):
            run = await self.start(session, script)
            self.assertEqual((await self.observe(session, run, "waiting"))["state"], "running")
            protocol = Protocol(2225)
            b = protocol.binding
            await self.send(
                wire, protocol,
                b.AddActorPacket(entity_id=201, runtime_id=91, actor_type="minecraft:villager_v2"),
                b.AddActorPacket(entity_id=202, runtime_id=92, actor_type="minecraft:villager_v2"),
                b.ActorEventPacket(runtime_id=91, event_id=b.ActorEvent.DEATH, data=0),
                b.ActorEventPacket(runtime_id=92, event_id=b.ActorEvent.HURT, data=0),
                b.ActorEventPacket(runtime_id=92, event_id=b.ActorEvent.DEATH, data=0),
            )
            report = await self.observe(session, run)
            self.assertEqual((report["state"], report["stop_reason"]), ("succeeded", None), report)
            self.assertEqual(report["result"], ["death", 202, 92, "minecraft:villager_v2"])

    async def test_navigation_target_and_pinned_goal_cross_the_worker_bridge(self):
        script = """
import asyncio
from endpilot import EntityNearGoal

async def main(bot):
    moved = asyncio.Event()

    def movement(event):
        if event.entity.runtime_id == 92:
            moved.set()

    unsubscribe = bot.subscribe_entity_movement(movement)
    try:
        print('waiting', flush=True)
        await moved.wait()
        target = bot.observed_navigation_target(92)
        entity = target.entity
        plain = bot.plan_navigation(EntityNearGoal(entity.entity_id, 2)).goal
        pinned = bot.plan_navigation(EntityNearGoal(
            entity.entity_id, 2, expected_actor_type=entity.actor_type,
            expected_player_uuid=target.player_uuid,
        )).goal
        return [entity.entity_id, entity.name, [round(axis, 4) for axis in target.feet_position],
                target.player_uuid, plain.expected_actor_type, plain.expected_player_uuid,
                pinned.expected_actor_type, pinned.expected_player_uuid]
    finally:
        unsubscribe()
"""
        async with self.connected() as (session, wire):
            run = await self.start(session, script)
            self.assertEqual((await self.observe(session, run, "waiting"))["state"], "running")
            protocol = Protocol(2225)
            b = protocol.binding
            player_uuid = UUID("00000000-0000-4000-8000-000000000202")
            await self.send(
                wire, protocol,
                b.MovePlayerPacket(player_id=42, pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True),
                b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                    action=b.PlayerListPacketType.ADD, uuid=player_uuid, id=202, name="Observed",
                )]),
                b.AddPlayerPacket(uuid=player_uuid, runtime_id=92, name="Observed",
                                  pos=b.Vec3(x=3.5, y=100, z=0.5)),
                b.MovePlayerPacket(player_id=92, pos=b.Vec3(x=4.5, y=101.62, z=0.5), on_ground=True),
            )
            report = await self.observe(session, run)
            self.assertEqual(report["state"], "succeeded", report)
            self.assertEqual(report["result"], [
                202, "Observed", [4.5, 100.0, 0.5], str(player_uuid), None, None, "minecraft:player", str(player_uuid),
            ])

    async def test_explicit_stop_preserves_the_borrowed_connection(self):
        async with self.connected() as (session, _wire):
            run = await self.start(session, _IDLE)
            idle = await self.observe(session, run, "waiting")
            self.assertEqual((idle["state"], idle["stop_reason"]), ("running", None), idle)

            stopped = await self.call(session, "stop_script", run_id=run)
            self.assertEqual(stopped, {"run_id": run, "state": "stopped"})
            report = await self.observe(session, run)
            self.assertEqual((report["state"], report["stop_reason"]), ("stopped", "requested"), report)
            self.assertIsNone(report["error"])

            status = await self.call(session, "session_status")
            self.assertEqual((status["state"], status["player_id"]), ("connected", 42))
            later = await self.start(session, "async def main(bot): return bot.player_id")
            self.assertEqual((await self.observe(session, later))["result"], 42)

    async def test_follow_example_can_wait_for_a_target_through_the_proxy(self):
        async with self.connected() as (session, wire):
            protocol = Protocol(2225)
            b = protocol.binding
            await self.send(wire, protocol, b.MovePlayerPacket(
                player_id=42, pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True,
            ))
            run = (await self.call(session, "run_script", path="examples/follow_navigation.py", mode="worker",
                                   args={"player": "Absent"}))["run_id"]
            idle = await self.observe(session, run, "Waiting for a confirmed observation of the target")
            self.assertEqual((idle["state"], idle["stop_reason"]), ("running", None), idle)

            self.assertEqual(await self.call(session, "disconnect"), {"disconnected": True})
            report = await self.observe(session, run)
            self.assertEqual((report["state"], report["stop_reason"]), ("stopped", "connection_released"), report)

    async def check_idle_disconnect(self, reason):
        async with self.connected() as (session, wire):
            run = await self.start(session, _IDLE)
            self.assertEqual((await self.observe(session, run, "waiting"))["state"], "running")
            if reason == "server_disconnect":
                protocol = Protocol(2225)
                b = protocol.binding
                await self.send(wire, protocol, b.DisconnectPacket(reason=b.DisconnectFailReason.KICKED))
            else:
                await wire.close()

            report = await self.observe(session, run)
            self.assertEqual((report["state"], report["stop_reason"]), ("stopped", reason), report)
            self.assertIsNone(report["error"])
            await self.call(session, "stop_script", run_id=run)
            self.assertEqual((await self.observe(session, run))["stop_reason"], reason)

    async def test_idle_worker_observes_server_disconnect(self):
        await self.check_idle_disconnect("server_disconnect")

    async def test_idle_worker_observes_transport_reader_end(self):
        await self.check_idle_disconnect("reader_end")


@unittest.skipUnless(find_spec("mcp"), "optional MCP dependency unavailable")
class MCPFollowRosterTests(unittest.IsolatedAsyncioTestCase):
    call = MCPFollowLifecycleTests.call
    observe = MCPFollowLifecycleTests.observe

    async def test_late_roster_association_wakes_a_worker_and_unsubscribes(self):
        source = """
import asyncio
from uuid import UUID

async def main(bot, player, other):
    assert bot.observed_navigation_target(92) is None
    first, tail = asyncio.Event(), asyncio.Event()
    filtered, all_changes = [], []

    def matched(changes):
        filtered.extend((event.action, event.uuid) for event in changes)
        first.set()

    def audit(changes):
        for event in changes:
            all_changes.append((event.action, event.uuid))
            if event.action == 'remove' and event.uuid == other:
                tail.set()

    release = bot.subscribe_player_list_updates(matched, action='add', player_uuid=UUID(player))
    release_audit = bot.subscribe_player_list_updates(audit)
    try:
        print('roster armed', flush=True)
        await first.wait()
        target = bot.observed_navigation_target(92)
        release()
        release()
        print('roster released', flush=True)
        await tail.wait()
        return [target.entity.entity_id, target.player_uuid, filtered, all_changes]
    finally:
        release()
        release_audit()
"""
        bot = Bot("RosterFixture")
        self.addAsyncCleanup(bot.close)
        fixture = test_scheduled_input.ScheduledInputTests()
        wire = await fixture.join(bot, position=(0.5, 101.62, 0.5))

        def attach(_server, player):
            player.bot = bot
            self.addAsyncCleanup(player.disconnect)

        server = create_server(attach)
        player = UUID("00000000-0000-4000-8000-000000000202")
        other = UUID("00000000-0000-4000-8000-000000000201")
        b = bot.protocol.binding
        await fixture.observe(bot, wire, b.AddPlayerPacket(uuid=player, runtime_id=92, name="Observed",
                                                           pos=b.Vec3(x=3.5, y=100, z=0.5)))
        self.assertEqual([(actor.runtime_id, actor.entity_id) for actor in bot.observed_entities], [(92, 0)])

        def add(uuid, entity_id, name):
            return b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=uuid, id=entity_id, name=name)

        async with asyncio.timeout(15):
            run = (await self.call(server, "run_script", code=source, mode="worker", args=[str(player), str(other)]))["run_id"]
            self.assertEqual((await self.observe(server, run, "roster armed"))["state"], "running")
            await fixture.observe(bot, wire, b.PlayerListPacket(entries=[add(other, 201, "Other"),
                                                                         add(player, 202, "Observed")]))
            self.assertEqual((await self.observe(server, run, "roster released"))["state"], "running")
            await fixture.observe(bot, wire, b.PlayerListPacket(entries=[add(player, 202, "Observed")]))
            await fixture.observe(bot, wire, b.PlayerListPacket(entries=[b.PlayerListPacket.RemoveEntry(
                action=b.PlayerListPacketType.REMOVE, uuid=other,
            )]))
            report = await self.observe(server, run)
        self.assertEqual(report["state"], "succeeded", report)
        self.assertEqual(report["result"], [202, str(player), [["add", str(player)]], [
            ["add", str(other)], ["add", str(player)], ["add", str(player)], ["remove", str(other)],
        ]])
