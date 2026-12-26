"""SDK contracts exercised through public Bot calls and a local message peer."""

import asyncio
import base64
import json
import struct
import unittest
from unittest.mock import patch

from endpilot import Bot, MiningAborted, MiningTarget
from endpilot.blocks import BlockUpdate, HASHED_AIR_RUNTIME_ID
from endpilot.authentication import OfflineIdentity
from endpilot.protocol import Protocol, RawPacket, read_batch, write_batch

PLAYER = 7
TARGET = (-2, 100, 3)
NEXT = (-3, 100, 4)
ORE = 0x54A1D0FD
DIRT = 13


def block_changes(packet):
    return tuple((a.player_action_type.name, (a.pos.x, a.pos.y, a.pos.z))
                 for a in getattr(packet, "player_block_actions", ()) or ())


class Wire:
    """Encode peer messages and decode Bot writes; no mocked SDK internals."""

    def __init__(self, protocol):
        self.protocol = protocol
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.sent = []
        self.closes = 0
        self.on_send = None

    def emit(self, *packets):
        self.incoming.put_nowait(write_batch(map(self.protocol.encode, packets)))

    async def recv(self):
        return await self.incoming.get()

    async def send(self, batch):
        for raw in read_batch(batch):
            packet = self.protocol.decode(raw)
            self.sent.append(packet)
            self.outgoing.put_nowait(packet)
            if self.on_send:
                await self.on_send(packet)

    async def close(self):
        self.closes += 1

    async def writing(self, predicate):
        async with asyncio.timeout(1):
            while not predicate(packet := await self.outgoing.get()):
                pass
        return packet


class CoreContracts(unittest.IsolatedAsyncioTestCase):
    def bot(self, name="ContractBot", *, protocol=2225):
        bot = Bot(name, protocol=protocol)
        self.addAsyncCleanup(bot.close)
        return bot

    def peer(self, bot, *, player=PLAYER):
        wire = Wire(bot.protocol)
        b = wire.protocol.binding
        wire.emit(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        wire.emit(b.StartGamePacket(runtime_id=player, entity_id=player, block_network_ids_are_hashes=True),
                  b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        return wire

    async def connect(self, bot, wire, **options):
        await bot.join_transport(wire, server_address="127.0.0.1:19132", timeout=1, **options)

    def task(self, action):
        task = asyncio.create_task(action)

        async def drain():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(drain)
        return task

    async def remains_pending(self, task):
        done, _ = await asyncio.wait((task,), timeout=.035)
        self.assertFalse(done, "action resolved while required evidence was deliberately withheld")

    async def applied(self, bot, wire, *packets):
        """Observe a final marker on the same packet stream, not a sleep."""
        marker = wire.protocol.binding.SetTimePacket(time=15)
        seen = asyncio.Event()
        unsubscribe = bot.packets.subscribe_raw(lambda raw: seen.set() if raw.packet_id == marker.ID else None)
        try:
            wire.emit(*packets, marker)
            await asyncio.wait_for(seen.wait(), 1)
        finally:
            unsubscribe()

    async def workbench_craft(self, bot, wire, *, count=0, times=1):
        b = wire.protocol.binding
        await self.applied(
            bot, wire,
            b.ItemRegistryPacket(items=[b.ItemData(id=1, name="minecraft:oak_log"),
                                        b.ItemData(id=2, name="minecraft:oak_planks")]),
            b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                recipe_id="minecraft:oak_planks", net_id=19, tag="crafting_table",
                ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:oak_log"}, stack_size=1)],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=2, stack_size=4)],
            )]),
            b.ContainerOpenPacket(container_id=5, type=b.ContainerType.WORKBENCH, entity_unique_id=-1),
            b.InventorySlotPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slot=32,
                                  item=b.SerializedNetworkItemStackDescriptor(
                                      id=1, stack_size=times, net_id_variant=53)),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=8,
                                  item=b.SerializedNetworkItemStackDescriptor(
                                      id=2 if count else 0, stack_size=count, net_id_variant=59 if count else None)),
        )
        events = []
        unsubscribe = bot.subscribe_inventory_changes(events.append, slot=8)
        self.addCleanup(unsubscribe)
        pending = self.task(bot.craft_recipe_grid(19, 8, times=times, expected_window=bot.open_window))
        packet = await wire.writing(lambda packet: isinstance(packet, b.ItemStackRequestPacket))
        request, = packet.requests
        return pending, request, events

    def craft_receipt(self, wire, request, *rows):
        b = wire.protocol.binding
        return b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id,
            result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name], dynamic_id=dynamic),
                slots=[b.ItemStackResponseSlotInfo(
                    requested_slot=requested, slot=actual, amount=count,
                    item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id),
                )],
            ) for name, requested, actual, count, net_id, dynamic in (
                ("CRAFTING_INPUT_CONTAINER", 32, 32, 0, None, None), *rows
            )],
        )])

    async def test_bot_link_rejects_unowned_typed_and_raw_inputs_but_keeps_extensions(self):
        bot = self.bot()
        wire = self.peer(bot)
        await self.connect(bot, wire)
        b = wire.protocol.binding
        await self.applied(bot, wire, b.MovePlayerPacket(
            player_id=PLAYER, pos=b.Vec3(x=-2.5, y=101.62, z=3.5),
            rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0,
        ))
        first = await wire.writing(lambda packet: isinstance(packet, b.PlayerAuthInputPacket))
        alien = b.PlayerAuthInputPacket(client_tick=777)
        raw = wire.protocol.encode(alien)
        for packet in (alien, raw, RawPacket(raw.header | 1024, raw.body)):
            with self.assertRaisesRegex(PermissionError, "reserved for the current driver"):
                await bot.packets.send(packet)
        outgoing = []
        unsubscribe = bot.packets.subscribe_sent(outgoing.append)
        try:
            request = b.RequestChunkRadiusPacket(chunk_radius=4)
            await bot.packets.send(request)
            await bot.packets.send(wire.protocol.encode(request))
        finally:
            unsubscribe()
        following = await wire.writing(lambda packet: isinstance(packet, b.PlayerAuthInputPacket))
        self.assertGreater(following.client_tick, first.client_tick)
        self.assertEqual(outgoing.count(b.RequestChunkRadiusPacket.ID), 2)
        self.assertFalse(any(isinstance(packet, b.PlayerAuthInputPacket) and packet.client_tick == 777
                             for packet in wire.sent))

    async def test_bot_link_rechecks_owner_after_hook_and_rejoin_cannot_reuse_it(self):
        bot = self.bot()
        first = self.peer(bot)
        await self.connect(bot, first)
        b = first.protocol.binding
        old_connection = bot.packets
        old_owner = bot._movement._input_owner
        alien = b.PlayerAuthInputPacket(client_tick=778)
        with self.assertRaisesRegex(PermissionError, "revoked before link handoff"):
            await old_connection.send(alien, _input_owner=old_owner,
                                      _before_send=lambda: old_connection._revoke_player_input(old_owner))
        with self.assertRaisesRegex(PermissionError, "reserved for the current driver"):
            await old_connection.send(alien, _input_owner=old_owner)
        self.assertFalse(any(isinstance(packet, b.PlayerAuthInputPacket) for packet in first.sent))
        await bot.close()
        self.assertEqual(first.closes, 1)

        second = self.peer(bot)
        await self.connect(bot, second)
        self.assertIsNot(bot.packets, old_connection)
        self.assertIsNot(bot._movement._input_owner, old_owner)
        with self.assertRaisesRegex(PermissionError, "reserved for the current driver"):
            await bot.packets.send(alien, _input_owner=old_owner)
        await self.applied(bot, second, b.MovePlayerPacket(
            player_id=PLAYER, pos=b.Vec3(x=-2.5, y=101.62, z=3.5),
            rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0,
        ))
        owned = await second.writing(lambda packet: isinstance(packet, b.PlayerAuthInputPacket))
        self.assertNotEqual(owned.client_tick, 778)
        self.assertFalse(any(isinstance(packet, b.PlayerAuthInputPacket) and packet.client_tick == 778
                             for packet in second.sent))
        new_connection = bot.packets
        await bot.close()
        self.assertIsNone(new_connection._input_owner)
        self.assertEqual(second.closes, 1)

    async def test_owned_personal_window_two_crafts_closes_then_opens_workbench(self):
        from endpilot.block_data import _lookup_state_ids
        bot = self.bot(protocol=2259)
        wire = self.peer(bot)
        b = wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.connect(bot, wire)
        self.b=b
        table=(-2,100,3)
        table_hash=_lookup_state_ids("minecraft:crafting_table",{},protocol=2259)[1]
        await self.applied(bot,wire,
            b.MovePlayerPacket(player_id=PLAYER,pos=b.Vec3(x=-2.5,y=101.62,z=3.5),
                               rot=b.Vec2(x=0,y=0),on_ground=True,reset_position=0),
            self.block(table,table_hash),
            b.ItemRegistryPacket(items=[b.ItemData(id=1,name="minecraft:oak_log"),
                                        b.ItemData(id=2,name="minecraft:oak_planks"),
                                        b.ItemData(id=3,name="minecraft:crafting_table")]),
            b.CraftingDataPacket(shapeless_recipes=[
                b.ShapelessRecipePayload(recipe_id="minecraft:oak_planks",net_id=19,tag="crafting_table",
                    ingredients=[b.SerializedRecipeIngredient(descriptor={"name":"minecraft:oak_log"},stack_size=1)],
                    results=[b.SerializedNetworkItemInstanceDescriptor(id=2,stack_size=4)]),
                b.ShapelessRecipePayload(recipe_id="minecraft:crafting_table",net_id=20,tag="crafting_table",
                    ingredients=[b.SerializedRecipeIngredient(descriptor={"name":"minecraft:oak_planks"},stack_size=4)],
                    results=[b.SerializedNetworkItemInstanceDescriptor(id=3,stack_size=1)])
            ]),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY,slot=2,
                item=b.SerializedNetworkItemStackDescriptor(id=1,stack_size=1,net_id_variant=53)),
            self.slot(index=3),self.slot(index=4))
        opened=self.task(bot.open_inventory_screen(timeout=2))
        await wire.writing(lambda p:isinstance(p,b.InteractPacket) and p.action==b.InteractPacket.Action.OPEN_INVENTORY)
        await self.applied(bot,wire,b.ContainerOpenPacket(container_id=2,type=b.ContainerType.INVENTORY,entity_unique_id=-1))
        window=await opened
        self.assertIs(window,bot.open_window)
        for recipe,source,destination,amount,net in ((19,2,3,4,54),(20,3,4,1,55)):
            craft=self.task(bot.craft_recipe_auto(recipe,destination,timeout=2))
            packet=await wire.writing(lambda p:isinstance(p,b.ItemStackRequestPacket))
            request,=packet.requests
            await self.applied(bot,wire,self.craft_receipt(wire,request,
                ("INVENTORY_CONTAINER",source,source,0,None,None),
                ("INVENTORY_CONTAINER",destination,destination,amount,net,None)))
            self.assertEqual((await craft).result.name,"SUCCESS")
            self.assertIs(bot.open_window,window)
        self.assertEqual(bot.inventory_count(3),1)
        close=self.task(bot.close_container(expected_window=window,timeout=2))
        outgoing=await wire.writing(lambda p:isinstance(p,b.ContainerClosePacket))
        self.assertEqual(outgoing.container_id,2)
        self.assertFalse(outgoing.server_initiated_close)
        await self.applied(bot,wire,b.ContainerClosePacket(container_id=3,
            container_type=b.ContainerType.INVENTORY,server_initiated_close=True))
        await self.remains_pending(close)
        await self.applied(bot,wire,b.ContainerClosePacket(container_id=2,
            container_type=b.ContainerType.INVENTORY,server_initiated_close=True))
        self.assertIs(await close,window)
        self.assertIsNone(bot.open_window)
        workbench=self.task(bot.open_container(table,face=4,expected_type="WORKBENCH",timeout=2))
        await wire.writing(lambda p:isinstance(p,b.InventoryTransactionPacket))
        await self.applied(bot,wire,b.ContainerOpenPacket(container_id=3,type=b.ContainerType.WORKBENCH,
            pos=b.BlockPos(x=table[0],y=table[1],z=table[2]),entity_unique_id=-1))
        self.assertIs(await workbench,bot.open_window)

    async def test_inventory_open_does_not_claim_replacement_or_foreign_window(self):
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        await self.connect(bot,wire)
        opened=self.task(bot.open_inventory_screen(timeout=2))
        await wire.writing(lambda p:isinstance(p,b.InteractPacket))
        await self.applied(bot,wire,b.ContainerOpenPacket(container_id=3,type=b.ContainerType.WORKBENCH,entity_unique_id=-1))
        with self.assertRaisesRegex(RuntimeError,"did not open"):
            await opened
        self.assertEqual(bot.open_window.container_type,"WORKBENCH")
        self.assertFalse(any(isinstance(p,b.ContainerClosePacket) and not p.server_initiated_close for p in wire.sent))
        await self.applied(bot,wire,b.ContainerClosePacket(container_id=3,
            container_type=b.ContainerType.WORKBENCH,server_initiated_close=True))
        opened=self.task(bot.open_inventory_screen(timeout=2))
        await wire.writing(lambda p:isinstance(p,b.InteractPacket))
        packet=b.ContainerOpenPacket(container_id=2,type=b.ContainerType.INVENTORY,entity_unique_id=-1)
        await self.applied(bot,wire,packet)
        owned=await opened
        self.assertIs(owned,bot.open_window)
        await self.applied(bot,wire,packet)
        self.assertEqual(owned,bot.open_window)
        self.assertIsNot(owned,bot.open_window)
        self.assertIsNone(await bot.close_container(expected_window=owned))
        self.assertFalse(any(isinstance(p,b.ContainerClosePacket) and not p.server_initiated_close for p in wire.sent))

    async def test_workbench_craft_applies_exact_output_receipt(self):
        for before, times, count in ((0, 1, 4), (6, 2, 14)):
            with self.subTest(before=before, times=times):
                bot = self.bot()
                wire = self.peer(bot)
                await self.connect(bot, wire)
                pending, request, events = await self.workbench_craft(bot, wire, count=before, times=times)
                await self.applied(bot, wire, self.craft_receipt(wire, request, ("HOTBAR_CONTAINER", 8, 8, count, 59, None)))
                reply = await pending
                self.assertEqual((reply.result.name, reply.client_request_id.raw_id),
                                 ("SUCCESS", request.client_request_id.raw_id))
                stack = bot.inventory_slots[8]
                self.assertEqual((stack.id, stack.stack_size, stack.net_id_variant), (2, count, 59))
                self.assertEqual(bot.crafting_slots[32].count, 0)
                (event,) = events
                self.assertEqual((event.before.count, event.after.count), (before, count))

    async def test_workbench_craft_does_not_project_ambiguous_output(self):
        exact = ("HOTBAR_CONTAINER", 8, 8, 4, 59, None)
        for before, rows in (
            (0, ()), (0, (("HOTBAR_CONTAINER", 7, 8, 4, 59, None),)),
            (0, (("HOTBAR_CONTAINER", 8, 7, 4, 59, None), exact)), (0, (exact, exact)),
            (0, (("HOTBAR_CONTAINER", 8, 8, 4, 59, 2),)),
            (0, (("HOTBAR_CONTAINER", 8, 8, 5, 59, None),)),
            (0, (("HOTBAR_CONTAINER", 8, 8, 4, -59, None),)),
            (6, (("HOTBAR_CONTAINER", 8, 8, 10, 70, None),)),
        ):
            with self.subTest(before=before, rows=rows):
                bot = self.bot()
                wire = self.peer(bot)
                await self.connect(bot, wire)
                pending, request, events = await self.workbench_craft(bot, wire, count=before)
                await self.applied(bot, wire, self.craft_receipt(wire, request, *rows))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(bot.inventory_slots[8].stack_size, before)
                self.assertEqual(events, [])
                self.assertEqual(bot.crafting_slots[32].count, 0)

    async def test_workbench_craft_preserves_direct_output_slot_observation(self):
        bot = self.bot()
        wire = self.peer(bot)
        await self.connect(bot, wire)
        pending, request, events = await self.workbench_craft(bot, wire)
        b = wire.protocol.binding
        await self.applied(bot, wire, b.InventorySlotPacket(
            inventory_id=b.ContainerID.INVENTORY, slot=8,
            item=b.SerializedNetworkItemStackDescriptor(id=2, stack_size=7, net_id_variant=59),
        ))
        await self.applied(bot, wire, self.craft_receipt(wire, request, ("HOTBAR_CONTAINER", 8, 8, 4, 59, None)))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(bot.inventory_slots[8].stack_size, 7)
        self.assertEqual([event.after.count for event in events], [7])
        self.assertEqual(bot.crafting_slots[32].count, 0)

    async def test_late_cancelled_join_does_not_replace_the_new_connection(self):
        bot = self.bot()
        stale, refused, current = (self.peer(bot, player=n) for n in (6, 8, PLAYER))
        entered, drained, finish_old = asyncio.Event(), asyncio.Event(), asyncio.Event()
        identity = bot.identity

        async def delayed_credentials(_):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                drained.set()
                await finish_old.wait()
                return identity

        with patch("endpilot.bot.acquire_online_identity", delayed_credentials):
            old_join = self.task(self.connect(bot, stale, credential_provider=object()))
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaisesRegex(RuntimeError, "already connecting or connected"):
                await self.connect(bot, refused)
            self.assertEqual((refused.closes, refused.sent), (0, []))

            closing = self.task(bot.close())
            try:
                await asyncio.wait_for(drained.wait(), 1)
                await self.connect(bot, current)
                self.assertFalse(closing.done())
            finally:
                finish_old.set()
            with self.assertRaisesRegex(ConnectionError, "closed while joining"):
                await asyncio.wait_for(old_join, 1)
            await asyncio.wait_for(closing, 1)
        self.assertEqual((stale.closes, stale.sent), (1, []))
        self.assertEqual(current.closes, 0)
        self.assertIs(bot.packets.transport, current)
        self.assertIsNone(bot.session_end)
        self.assertIsInstance(bot.get_tick(), int)
        await bot.close()
        self.assertEqual(current.closes, 1)

    async def test_duplicate_close_and_old_callback_keep_replacement(self):
        bot = self.bot()
        old, replacement = (self.peer(bot, player=n) for n in (6, PLAYER))
        entered, release = asyncio.Event(), asyncio.Event()
        ends = []
        bot.subscribe_session_end(ends.append)
        old_close = old.close

        async def physical_close():
            await old_close()
            entered.set()
            await release.wait()
            # The inherited old callback must not close the replacement.
            await asyncio.create_task(bot.close(reason="from old callback"))

        old.close = physical_close
        await self.connect(bot, old)
        first = self.task(bot.close(reason="old"))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            second = self.task(bot.close(reason="duplicate"))
            await self.remains_pending(second)
            with self.assertRaises(ValueError):
                await self.connect(bot, replacement, chunk_radius=0)
            self.assertIs(bot.session_end, ends[0])
            await self.connect(bot, replacement)
            self.assertFalse(first.done())
            self.assertFalse(second.done())
            self.assertIsNone(bot.session_end)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertIs(bot.packets.transport, replacement)
        self.assertEqual((old.closes, replacement.closes), (1, 0))
        self.assertEqual([end.message for end in ends], ["old"])
        await bot.close(reason="replacement")
        self.assertEqual((old.closes, replacement.closes), (1, 1))
        self.assertEqual([end.message for end in ends], ["old", "replacement"])

    async def test_duplicate_native_close_and_cancellation_keep_one_drain(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                bot = self.bot()
                old, replacement = (self.peer(bot, player=n) for n in (6, PLAYER))
                entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
                ends = []
                bot.subscribe_session_end(ends.append)

                async def physical_close():
                    old.closes += 1
                    entered.set()
                    await release.wait()
                    finished.set()

                old.close = physical_close
                with patch("endpilot.transport.raknet.connect", return_value=old):
                    await bot.join_raknet("127.0.0.1", timeout=1)
                first = self.task(bot.close(reason="old"))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    duplicate = self.task(bot.close(reason="duplicate"))
                    await self.remains_pending(duplicate)
                    if cancelled:
                        first.cancel()
                        await self.remains_pending(first)
                    self.assertFalse(finished.is_set())
                    # A new attempt must not await or finish the old drain.
                    with patch("endpilot.transport.raknet.connect", return_value=replacement):
                        await bot.join_raknet("127.0.0.1", timeout=1)
                    self.assertIs(bot.packets.transport, replacement)
                    self.assertIsNone(bot.session_end)
                    await asyncio.wait_for(bot.close(reason="replacement"), 1)
                    self.assertEqual(replacement.closes, 1)
                    self.assertFalse(duplicate.done())
                    self.assertFalse(first.done())
                finally:
                    release.set()
                results = await asyncio.wait_for(asyncio.gather(first, duplicate, return_exceptions=True), 1)
                if cancelled:
                    self.assertIsInstance(results[0], asyncio.CancelledError)
                else:
                    self.assertIsNone(results[0])
                self.assertIsNone(results[1])
                self.assertTrue(finished.is_set())
                self.assertEqual(old.closes, 1)
                self.assertEqual([end.message for end in ends], ["old", "replacement"])
                self.assertEqual(bot.session_end.message, "replacement")

    async def test_explicit_native_partial_join_close_does_not_admit_late_dial(self):
        for kind in ("raknet", "nethernet"):
            with self.subTest(kind=kind):
                bot = self.bot(protocol=2225 if kind == "raknet" else 2259)
                late, replacement = (self.peer(bot, player=n) for n in (6, PLAYER))
                entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def slow_dial(*args, **kwargs):
                    entered.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        cancelled.set()
                        # A dial can finish cleanup with an already opened link.
                        await release.wait()
                        return late

                target = f"endpilot.transport.{kind}.connect"
                def join():
                    if kind == "raknet":
                        return bot.join_raknet("127.0.0.1", timeout=1)
                    return bot.join_nethernet("http://127.0.0.1:19132", timeout=1)
                with patch(target, side_effect=slow_dial):
                    joining = self.task(join())
                    await asyncio.wait_for(entered.wait(), 1)
                    closing = self.task(bot.close())
                    try:
                        await asyncio.wait_for(cancelled.wait(), 1)
                        self.assertFalse(closing.done())
                        self.assertEqual(late.sent, [])
                        with patch(target, return_value=replacement):
                            await join()
                        self.assertIs(bot.packets.transport, replacement)
                    finally:
                        release.set()
                    result = await asyncio.wait_for(asyncio.gather(joining, return_exceptions=True), 1)
                    self.assertIsInstance(result[0], (ConnectionError, asyncio.CancelledError))
                    await asyncio.wait_for(closing, 1)
                self.assertEqual((late.closes, late.sent), (1, []))
                self.assertEqual(replacement.closes, 0)
                self.assertIs(bot.packets.transport, replacement)
                await bot.close()

    async def test_explicit_native_join_caller_cancel_retires_late_link(self):
        bot = self.bot()
        late = self.peer(bot)
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_dial(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                return late

        with patch("endpilot.transport.raknet.connect", side_effect=slow_dial):
            joining = self.task(bot.join_raknet("127.0.0.1", timeout=1))
            await asyncio.wait_for(entered.wait(), 1)
            joining.cancel()
            try:
                await asyncio.wait_for(cancelled.wait(), 1)
                await self.remains_pending(joining)
                self.assertEqual(late.sent, [])
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(joining, 1)
        self.assertEqual((late.closes, late.sent), (1, []))
        self.assertIsNone(bot.session_end)
        self.assertIsNone(bot._attempt)

    async def test_eager_session_end_observer_does_not_close_native_transport_twice(self):
        bot = self.bot()
        wire = self.peer(bot)
        # Replace only the dial so this exercises the ordinary native ownership path.
        with patch("endpilot.transport.raknet.connect", return_value=wire):
            await bot.join_raknet("127.0.0.1", timeout=1)
        ends, children = [], []

        def observer(end):
            ends.append(end)
            children.append(asyncio.create_task(bot.close(reason="observer followup")))

        bot.subscribe_session_end(observer)
        loop = asyncio.get_running_loop()
        prior = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            await bot.close(reason="outer close")
        finally:
            loop.set_task_factory(prior)
            await asyncio.wait_for(asyncio.gather(*children), 1)
        self.assertEqual(wire.closes, 1)
        self.assertEqual([end.message for end in ends], ["outer close"])

    def block(self, position, runtime, *, layer=0):
        b = self.b
        return b.UpdateBlockPacket(pos=b.BlockPos(x=position[0], y=position[1], z=position[2]),
                                   runtime_id=runtime, layer=layer)

    def slot(self, item=0, count=0, *, index=2):
        b = self.b
        return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=index,
                                     item=b.SerializedNetworkItemStackDescriptor(id=item, stack_size=count))

    def drop(self, runtime=191, *, position=(1.5, 100.125, 3.5)):
        b = self.b
        item = b.SerializedNetworkItemStackDescriptor(id=DIRT, stack_size=1)
        return b.AddItemActorPacket(id=runtime + 5000, runtime_id=runtime, item=item,
                                    pos=b.Vec3(x=position[0], y=position[1], z=position[2]))

    async def play(self, *, protocol=2225):
        bot = self.bot(protocol=protocol)
        wire = self.peer(bot)
        b = self.b = wire.protocol.binding
        # Park routine scheduled input so any gameplay input examined below
        # comes from the publicly initiated action.
        self.enterContext(patch("endpilot.client_clock.sleep", lambda _: asyncio.Future()))
        await self.connect(bot, wire)
        pose = b.MovePlayerPacket(player_id=PLAYER, pos=b.Vec3(x=-2.5, y=101.62, z=3.5),
                                  rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0)
        cells = [self.block((x, y, z), HASHED_AIR_RUNTIME_ID)
                 for x in range(-5, 2) for y in range(99, 104) for z in range(1, 6)]
        await self.applied(bot, wire, pose, *cells, self.block(TARGET, ORE), self.block(NEXT, ORE),
                           self.block((-3, 99, 3), 0x80310E21),
                           self.block((-3, 100, 3), HASHED_AIR_RUNTIME_ID, layer=1),
                           self.block((-3, 101, 3), HASHED_AIR_RUNTIME_ID, layer=1),
                           b.ItemRegistryPacket(items=[b.ItemData(id=445, name="minecraft:iron_pickaxe"),
                                                       b.ItemData(id=DIRT, name="minecraft:dirt")]),
                           self.slot(445, 1, index=0), self.slot())
        return bot, wire

    async def test_screen_mining_selection_uses_current_view_and_touch_reach(self):
        bot, wire = await self.play()
        stone = 2150698529
        center, side, blocker, distant = (-3, 101, 6), (-4, 101, 6), (-3, 101, 4), (-3, 101, 9)
        await self.applied(
            bot, wire, *(self.block((x, y, z), HASHED_AIR_RUNTIME_ID)
                         for x in range(-6, 1) for y in range(100, 104) for z in range(2, 11)),
            self.block(center, stone), self.block(side, stone), self.block(distant, stone),
        )
        facing = bot.rotation
        writes = len(wire.sent)
        def select(x, y=.5):
            return bot.raycast_mining_screen(x, y, vertical_fov=90, aspect_ratio=1)
        crosshair = select(.5)
        self.assertEqual((crosshair.status, crosshair.position), ("hit", center))
        self.assertEqual(crosshair, bot.raycast_block(max_distance=4.5))
        side_hit = select(.7)
        self.assertEqual((side_hit.status, side_hit.position), ("hit", side))
        self.assertEqual(bot.rotation, facing)
        self.assertEqual(len(wire.sent), writes)

        await self.applied(bot, wire, self.block(blocker, stone))
        self.assertEqual(select(.5).position, blocker)
        await self.applied(bot, wire, self.block(blocker, HASHED_AIR_RUNTIME_ID),
                           self.block(center, HASHED_AIR_RUNTIME_ID))
        extended = select(.5)
        self.assertEqual((extended.status, extended.position), ("hit", distant))
        for x, y in ((-1, .5), (.5, 2), (float("nan"), .5)):
            with self.assertRaises(ValueError):
                select(x, y)


    async def start_break(self, wire, position):
        frame = await wire.writing(block_changes)
        self.assertEqual(block_changes(frame), (("START_DESTROY_BLOCK", position),))
        self.assertEqual(frame.input_mode, wire.protocol.binding.InputMode.TOUCH)
        self.assertEqual(frame.new_interaction_model, wire.protocol.binding.NewInteractionModel.TOUCH)
        self.assertIn(wire.protocol.binding.PlayerAuthInputPacket.InputData.PERFORM_BLOCK_ACTIONS, frame.input_data)

    async def test_eager_extension_reader_keeps_dimension_dispatch_and_join_gate(self):
        from endpilot.scoreboard import Scoreboard

        observed = asyncio.get_running_loop().create_future()
        before_publish = asyncio.get_running_loop().create_future()
        factory_readers = []
        screens_while_joining = []

        def factory(packets, initial_packets):
            factory_readers.append(packets.start_receiving())

            def receive(raw):
                if raw.packet_id == binding.ChangeDimensionPacket.ID and not observed.done():
                    observed.set_result(bot.active_dimension_change)

            packets.subscribe_raw(receive)
            wire.emit(binding.ChangeDimensionPacket(
                dimension_id=1, pos=binding.Vec3(x=2., y=60., z=3.), loading_screen_id=41))
            asyncio.get_running_loop().call_soon(
                lambda: before_publish.set_result((observed.done(), len(screens_while_joining))))
            return Scoreboard(packets, initial_packets)

        bot = Bot("EagerPlayReader", protocol=2225, scoreboard_factory=factory)
        self.addAsyncCleanup(bot.close)
        wire = self.peer(bot)
        binding = wire.protocol.binding

        async def capture_screens(packet):
            if (isinstance(packet, binding.ServerboundLoadingScreenPacket)
                    and packet.loading_screen_id == 41):
                screens_while_joining.append(packet.serverbound_loading_screen_packet_type)

        wire.on_send = capture_screens
        await self.connect(bot, wire)
        self.assertEqual(await asyncio.wait_for(before_publish, 1), (False, 0))
        self.assertEqual(factory_readers, [bot.packets.start_receiving()])
        self.assertIs(bot._session.clock, bot._movement._clock)
        active = await asyncio.wait_for(observed, 1)
        self.assertIsNotNone(active)
        self.assertEqual((active.dimension_id, active.loading_screen_id), (1, 41))
        self.assertIs(active, bot.active_dimension_change)

        await self.applied(bot, wire, binding.PlayerActionPacket(
            runtime_id=PLAYER, action=binding.PlayerActionType.CHANGE_DIMENSION_ACK,
            pos=binding.BlockPos(), result_pos=binding.BlockPos(), face=0))
        self.assertEqual(screens_while_joining, [
            binding.ServerboundLoadingScreenPacketType.START_LOADING_SCREEN,
            binding.ServerboundLoadingScreenPacketType.END_LOADING_SCREEN,
        ])
        acknowledgements = [p for p in wire.sent if isinstance(p, binding.PlayerActionPacket)
                            and p.action == binding.PlayerActionType.CHANGE_DIMENSION_ACK]
        self.assertEqual(len(acknowledgements), 1)
        self.assertIsNone(bot.active_dimension_change)
        await bot.close()
        self.assertEqual(wire.closes, 1)

    async def test_input_failure_wakes_shared_clock_without_ending_reader(self):
        bot = Bot("InputClockFailure", protocol=2225)
        wire = self.peer(bot)
        binding = wire.protocol.binding
        failure = OSError("scheduled player input failed")

        async def fail_on_input(packet):
            if isinstance(packet, binding.PlayerAuthInputPacket):
                raise failure

        wire.on_send = fail_on_input
        await self.connect(bot, wire)
        try:
            tick_waiter = self.task(bot.wait_ticks(1_000_000))
            ticker = self.task(bot.wait_for_input_end())
            await asyncio.sleep(0)
            await self.applied(bot, wire, binding.MovePlayerPacket(
                player_id=PLAYER, pos=binding.Vec3(x=-2.5, y=101.62, z=3.5),
                rot=binding.Vec2(x=0., y=0.), on_ground=True, reset_position=0))
            results = await asyncio.wait_for(asyncio.gather(tick_waiter, ticker, return_exceptions=True), 1)
            self.assertEqual(results, [failure, failure])
            with self.assertRaises(OSError) as error:
                bot.get_tick()
            self.assertIs(error.exception, failure)
            self.assertIsNone(bot.session_end)
            await self.applied(bot, wire, binding.SetTimePacket(time=16))
        finally:
            try:
                await bot.close()
            except OSError as error:
                self.assertIs(error, failure)
        self.assertEqual(wire.closes, 1)

    def test_touch_pick_range_tracks_game_mode(self):
        from endpilot.blocks import _touch_pick_range
        from bedrock_protocol import GameType

        self.assertEqual(_touch_pick_range(None), 6.7)
        self.assertEqual(_touch_pick_range(GameType.SURVIVAL), 6.7)
        self.assertEqual(_touch_pick_range(GameType.CREATIVE), 12.0)

    async def test_default_touch_control_contract(self):
        def client_modes(request):
            # Inspect only the synthetic offline login's client-data JSON.
            auth_len, = struct.unpack_from("<i", request)
            start = 4 + auth_len
            client_len, = struct.unpack_from("<i", request, start)
            client = request[start + 4:start + 4 + client_len].split(b".")[1]
            claims = json.loads(base64.urlsafe_b64decode(client + b"=" * (-len(client) % 4)))
            return claims["CurrentInputMode"], claims["DefaultInputMode"]

        for number in (2193, 2225):
            with self.subTest(protocol=number):
                identity = OfflineIdentity("ControlContract")
                modes = client_modes(identity.login_request("127.0.0.1:19132", protocol=number))
                self.assertEqual(modes, (2, 2))
                self.assertEqual(modes, (int(Protocol(number).binding.InputMode.TOUCH),) * 2)

        bot, wire = await self.play()
        b = wire.protocol.binding
        login = next(p for p in wire.sent if isinstance(p, b.LoginPacket))
        modes = client_modes(login.connection_request)
        # The touch pick range now exceeds the navigation policy radius.
        far = (-3, 101, 12)
        await self.applied(bot, wire, self.block(far, ORE))
        sent = len(wire.sent)
        self.assertEqual(bot.mining_face(far).status, "excluded")
        self.assertEqual(len(wire.sent), sent)
        await bot.walk_forward(ticks=2)
        await bot.set_sneaking(True)
        await bot.set_sneaking(False)
        await bot.set_sprinting(True)
        await bot.walk_forward(ticks=2)
        await bot.set_sprinting(False)
        await bot.jump()
        frames = [p for p in wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
        self.assertTrue(any(p.move.y > 0 for p in frames))
        for p in frames:
            self.assertEqual(modes, (int(p.input_mode),) * 2)
            self.assertEqual(p.play_mode, b.ClientPlayMode.NORMAL)
            self.assertEqual(p.new_interaction_model, b.NewInteractionModel.TOUCH)
            self.assertEqual((p.move.x, p.move.y), (p.raw_move_vector.x, p.raw_move_vector.y))
            self.assertEqual((p.move.x, p.move.y), (p.analog_move_vector.x, p.analog_move_vector.y))
        flags = {f.name for p in frames for f in p.input_data}
        self.assertTrue({"START_SNEAKING", "STOP_SNEAKING", "SNEAK_PRESSED_RAW",
                         "SNEAK_RELEASED_RAW", "SPRINT_DOWN", "START_SPRINTING",
                         "STOP_SPRINTING", "JUMP_PRESSED_RAW", "JUMP_DOWN"} <= flags)

    async def test_local_walk_does_not_replace_server_observation(self):
        bot, wire = await self.play()
        observed = bot.position_observation
        self.assertIsNotNone(observed)
        self.assertEqual(await bot.walk_forward(ticks=2), 2)
        b = self.b
        inputs = [p for p in wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
        self.assertTrue(any(p.move.y > 0 for p in inputs))
        self.assertEqual((inputs[-1].move.x, inputs[-1].move.y), (0, 0))
        self.assertIs(bot.position_observation, observed)
        await self.applied(bot, wire, b.CorrectPlayerMovePredictionPacket(
            pos=b.Vec3(x=-2.5, y=101.62, z=3.6), pos_delta=b.Vec3(x=0, y=0, z=0),
            tick=inputs[-1].client_tick, on_ground=True,
        ))
        correction = bot.position_observation
        self.assertEqual(correction.source, "CorrectPlayerMovePrediction")
        self.assertGreater(correction.sequence, observed.sequence)
        self.assertAlmostEqual(correction.position[2], 3.6, places=5)

    async def test_mining_needs_exact_primary_air_and_keeps_it_when_stop_fails(self):
        bot, wire = await self.play()
        stop = asyncio.Event()
        fault = OSError("fixture: STOP send failed")

        async def fail_stop(packet):
            if any(name == "STOP_DESTROY_BLOCK" for name, _ in block_changes(packet)):
                stop.set()
                raise fault

        wire.on_send = fail_stop
        mining = self.task(bot.mine_block(TARGET, face=4, timeout=2))
        await self.start_break(wire, TARGET)
        await self.applied(bot, wire, self.block(NEXT, HASHED_AIR_RUNTIME_ID),
                           self.block(TARGET, HASHED_AIR_RUNTIME_ID, layer=1))
        await self.remains_pending(mining)
        self.assertFalse(stop.is_set())
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID))
        with self.assertRaises(OSError) as failed:
            await asyncio.wait_for(mining, 1)
        self.assertIs(failed.exception, fault)
        self.assertEqual(failed.exception.break_receipt, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
        self.assertIs(failed.exception.mining_release_unconfirmed, True)
        self.assertTrue(stop.is_set())
        writes = len(wire.sent)
        with self.assertRaisesRegex(MiningAborted, "release is unconfirmed"):
            await bot.mine_block(NEXT, face=4, timeout=.2)
        self.assertEqual(len(wire.sent), writes)

    async def test_navigation_mining_keeps_exact_break_when_release_is_uncertain(self):
        from endpilot import FootGoal, NavigationRules
        from endpilot.block_data import _hashes_for_name
        from endpilot.blocks import BlockUpdate

        # The real ordinary graph must choose a conditional dig before it
        # can walk to the blocked goal. Only the local STOP return is failed.
        for mode in ("failed","stopped","cancelled","timeout","stopped_without_receipt","confirmed"):
            with self.subTest(mode=mode):
                bot, wire = await self.play()
                air = HASHED_AIR_RUNTIME_ID
                dirt = _hashes_for_name("minecraft:dirt",protocol=2225)[0]
                stone = _hashes_for_name("minecraft:stone",protocol=2225)[0]
                await self.applied(
                    bot, wire,
                    *(self.block((x,y,z),stone if y==99 else air)
                      for x in range(-5,1) for y in range(99,104) for z in range(1,6)),
                    *(self.block((x,y,z),air,layer=1)
                      for x in range(-5,1) for y in range(99,104) for z in range(1,6)),
                    self.block(TARGET,dirt),
                )
                rules = NavigationRules(search_radius=4,vertical_radius=1,max_expansions=256,
                    max_digs=1,max_placements=0,allow_swimming=False,allow_sprinting=False,
                    allow_parkour=False,dig_blocks=("minecraft:dirt",))
                goal = FootGoal(TARGET)
                plan = bot.plan_navigation(goal,rules=rules)
                self.assertEqual(plan.status,"found")
                self.assertEqual([(e.kind,e.position) for e in plan.edits],[("dig",TARGET)])
                stop_entered = asyncio.Event()
                release = asyncio.Event()
                events = []
                async def stop_write(packet):
                    if any(name=="STOP_DESTROY_BLOCK" for name,_ in block_changes(packet)):
                        stop_entered.set()
                        if mode=="confirmed":
                            return
                        if mode in ("failed","stopped_without_receipt"):
                            raise OSError("fixture STOP return failed")
                        await release.wait()
                wire.on_send = stop_write
                nav = self.task(bot.navigate(goal,rules=rules,ticks=80,
                                             timeout=2 if mode=="timeout" else 8,on_event=events.append))
                try:
                    await self.start_break(wire,TARGET)
                    await self.applied(bot,wire,self.block(NEXT,air),self.block(TARGET,air,layer=1))
                    await self.remains_pending(nav)
                    self.assertFalse(stop_entered.is_set())
                    if mode!="stopped_without_receipt":
                        await self.applied(bot,wire,self.block(TARGET,air))
                        await asyncio.wait_for(stop_entered.wait(),1)
                    if mode in ("stopped","stopped_without_receipt"):
                        await asyncio.wait_for(bot.stop_moving(),2)
                    if mode=="cancelled":
                        nav.cancel()
                        with self.assertRaises(asyncio.CancelledError) as interrupted:
                            await asyncio.wait_for(nav,2)
                        evidence=interrupted.exception
                    else:
                        evidence=await asyncio.wait_for(nav,4)
                        self.assertIs(events[-1].result,evidence)
                        status="reached" if mode=="confirmed" else (
                            "unknown" if mode in ("failed","timeout") else "stopped")
                        self.assertEqual(evidence.status,status)
                finally:
                    release.set()
                if mode=="confirmed":
                    self.assertFalse(evidence.mining_release_unconfirmed)
                    self.assertIsNone(evidence.break_receipt)
                    self.assertFalse(bot._blocks._mining_release_unconfirmed)
                else:
                    self.assertTrue(evidence.mining_release_unconfirmed)
                    self.assertTrue(bot._blocks._mining_release_unconfirmed)
                    expected=None if mode=="stopped_without_receipt" else BlockUpdate(TARGET,air,0)
                    self.assertEqual(evidence.break_receipt,expected)
                    self.assertEqual(bot.observed_block(TARGET).is_air,expected is not None)
                    if mode in ("failed","timeout"):
                        self.assertEqual(evidence.reason,"mining_release_unconfirmed")
                        self.assertEqual(evidence.frames,0)
                    writes=len(wire.sent)
                    with self.assertRaisesRegex(MiningAborted,"release is unconfirmed"):
                        await bot.mine_block(NEXT,face=4,timeout=.2)
                    self.assertEqual(len(wire.sent),writes)
                self.assertEqual(sum(name=="START_DESTROY_BLOCK"
                                     for p in wire.sent for name,_ in block_changes(p)),1)

    async def stationary_collect_world(self, *, protocol=2225):
        bot, wire = await self.play(protocol=protocol)
        b = self.b
        await self.applied(
            bot, wire, *(self.block((x, y, 3), HASHED_AIR_RUNTIME_ID, layer=1)
                         for x in (-4, -3) for y in range(99, 103)),
            self.block((-4, 99, 3), 0x80310E21),
            self.block(TARGET, 825916963),
            b.ItemRegistryPacket(items=[b.ItemData(id=445, name="minecraft:iron_pickaxe"),
                                        b.ItemData(id=DIRT, name="minecraft:dirt"),
                                        b.ItemData(id=21, name="minecraft:oak_log")]),
        )
        return bot, wire

    async def test_stationary_collect_accepts_verified_respawn_origin(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                await self.assert_verified_respawn_origin(protocol)

    async def assert_verified_respawn_origin(self, protocol):
        from endpilot import FootGoal, NavigationRules
        if protocol == 2259:
            # The synthetic peer lacks the stock declaration list.
            with patch("endpilot.login.matches_vanilla_palette", return_value=True):
                bot, wire = await self.stationary_collect_world(protocol=protocol)
        else:
            bot, wire = await self.stationary_collect_world(protocol=protocol)
        b = self.b
        position = b.Vec3(x=-2.5, y=101.62, z=3.5)
        await self.applied(bot, wire,
            b.RespawnPacket(runtime_id=PLAYER, state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN, pos=position),
            b.RespawnPacket(runtime_id=PLAYER, state=b.PlayerRespawnState.READY_TO_SPAWN, pos=position))
        self.assertEqual(bot.position_observation.source, "Respawn")
        self.assertIsNone(bot.movement_state.on_ground)
        self.assertIsNone(bot.movement_state.predicted_support_contact)
        abilities = sum(1 << int(flag) for flag in
                        (b.AbilitiesIndex.FLYING, b.AbilitiesIndex.NO_CLIP, b.AbilitiesIndex.WALK_SPEED))
        await self.applied(bot, wire, b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
            target_player=PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                abilities_set=abilities, ability_values=0, walk_speed=.1)])))
        stand = (-3, 100, 3)
        feet = bot.movement_state.feet_position
        writes = len(wire.sent)
        refused = await bot.collect_target_at_stance(
            MiningTarget(TARGET, 4), stand_position=stand, expected_item_id=21, timeout=2)
        self.assertEqual(refused.status, "stance_unconfirmed")
        self.assertFalse(any(block_changes(p) for p in wire.sent[writes:]))
        route = await bot.navigate(FootGoal(stand), rules=NavigationRules(
            prefer_feasible_ordinary=True, max_digs=0, max_placements=0), ticks=16, timeout=2)
        self.assertEqual((route.status, route.frames, route.stand_position), ("reached", 0, stand))
        self.assertEqual(bot.movement_state.feet_position, feet)
        self.assertFalse(bot.movement_state.moving)
        self.assertIsNone(bot.movement_state.on_ground)
        self.assertIsNone(bot.movement_state.predicted_support_contact)
        pending = self.task(bot.collect_target_at_stance(
            MiningTarget(TARGET, 4), stand_position=stand, expected_item_id=21, timeout=2))
        await self.start_break(wire, TARGET)
        drop = self.drop(position=(-1.5, 100.5, 3.5))
        drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID), drop,
                           b.TakeItemActorPacket(item_id=191, actor_id=PLAYER), self.slot(21, 1))
        result = await asyncio.wait_for(pending, 1)
        self.assertEqual(result.status, "collected")
        self.assertEqual(result.inventory_delta, 1)
        self.assertTrue(result.pickup_confirmed)
        self.assertIsNone(bot.movement_state.on_ground)
        self.assertIsNone(bot.movement_state.predicted_support_contact)
        self.assertEqual(bot.position_observation.source, "Respawn")

    async def test_collection_approach_keeps_adjacent_pickup_preference(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from endpilot.collection import _BlockCollector
        from endpilot.blocks import Blocks
        from bedrock_protocol import GameType

        for mode, pick, expected in (("SURVIVAL", 6.7, 6.7),
                                      ("CREATIVE", 12., 4.5),
                                      (None, 6.7, 4.5)):
            with self.subTest(mode=mode):
                blocks = object.__new__(Blocks)
                blocks._player_game_type = mode
                blocks._game_mode = lambda: getattr(GameType, mode) if mode else None
                self.assertEqual(blocks._pick_range, pick)
                self.assertEqual(blocks.ordinary_mining_selection_range, expected)
                route = SimpleNamespace(status="unreachable", frames=0, stand_position=None, matches=())
                move = SimpleNamespace(_navigate_goal=AsyncMock(return_value=route))
                collector = _BlockCollector(blocks, move, None, None)
                await collector._approach(TARGET, ticks=10, search_radius=1, timeout=2)
                call = move._navigate_goal.call_args
                goal = call.args[1]
                self.assertEqual(goal.max_distance, expected)
                self.assertEqual(call.kwargs["preferred_goal"].goals[1], goal)

    async def test_mined_drop_approach_uses_shared_obstacle_route(self):
        from endpilot.collection import _observe_mined_block
        from unittest.mock import AsyncMock

        # Synthetic full two-layer dry terrain, not a claim about the real
        # excavated pocket. The drop is on a supported cell behind a stone
        # pillar with a side path, or immediately visible in the control.
        for case in ("clear", "side", "budget", "cutoff"):
            with self.subTest(case=case):
                blocked = case in ("side", "budget")
                budget = 1 if case in ("budget", "cutoff") else 120
                from time import monotonic
                cutoff = {"drop_follow_start_deadline": monotonic() + 3} if case == "cutoff" else {}
                with patch("endpilot.login.matches_vanilla_palette", return_value=True):
                    bot, wire = await self.stationary_collect_world(protocol=2259)
                b = self.b
                cells = [
                    self.block((x, y, z), 2150698529 if y == 99 else HASHED_AIR_RUNTIME_ID)
                    for x in range(-5, 3) for y in range(99, 104) for z in range(0, 7)
                ]
                aux = [
                    self.block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=1)
                    for x in range(-5, 3) for y in range(99, 104) for z in range(0, 7)
                ]
                wall = [self.block((-1, y, 3), 2150698529) for y in (100, 101)] if blocked else []
                await self.applied(bot, wire, *cells, *aux, *wall, self.block((0, 100, 3), 825916963))
                abilities = sum(1 << int(flag) for flag in
                    (b.AbilitiesIndex.FLYING, b.AbilitiesIndex.NO_CLIP, b.AbilitiesIndex.WALK_SPEED))
                await self.applied(bot, wire, b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                    target_player=PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                        abilities_set=abilities, ability_values=0, walk_speed=.1)])))
                target = (0, 100, 3)
                drop = self.drop(position=(.5, 100.125, 3.5))
                approach = AsyncMock(wraps=bot._movement._approach_drop)
                route = AsyncMock(wraps=bot._movement._navigate_drop)
                with patch.object(bot._movement, "_approach_drop", approach), patch.object(bot._movement, "_navigate_drop", route):
                    pending = self.task(_observe_mined_block(
                        bot._blocks, bot._entities, target, face=4, timeout=1 if case in ("budget", "cutoff") else 5, follow_ticks=budget,
                        search_radius=6, **cutoff))
                    await self.start_break(wire, target)
                    await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)

                    directed = []
                    async def peer(packet):
                        if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                            directed.append((packet.pos.x, packet.pos.z))
                            if case in ("clear", "side") and (packet.pos.x - .5)**2 + (packet.pos.z - 3.5)**2 < .65**2:
                                wire.emit(b.TakeItemActorPacket(item_id=191, actor_id=PLAYER),
                                          self.slot(DIRT, 1))
                    wire.on_send = peer
                    result = await asyncio.wait_for(pending, 6)
                    self.assertEqual(approach.await_count, 0 if case == "cutoff" else 1)
                    self.assertEqual(route.await_count, int(blocked))
                    if case in ("budget", "cutoff"):
                        self.assertFalse(result.pickup_confirmed, (result, directed))
                        self.assertTrue(result.timed_out)
                        self.assertEqual(bot.inventory_count(DIRT), 0)
                        self.assertLessEqual(len(directed), budget)
                        continue
                    self.assertTrue(result.pickup_confirmed, (result, directed))
                    self.assertEqual((result.status, result.inventory_delta), ("collected", 1))
                    self.assertTrue(directed)
                    self.assertLessEqual(len(directed), 120)
                    if blocked:
                        self.assertTrue(any(abs(z - 3.5) > .5 for x,z in directed), directed)

    async def test_stationary_collection_uses_touch_mining_reach_not_pickup_range(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                await self.assert_stationary_collection_reach(protocol)

    async def assert_stationary_collection_reach(self, protocol):
        # This synthetic peer supplies no stock StartGame block declarations.
        # Admit the known vanilla test palette explicitly for 2259; real
        # server registry verification is covered separately.
        if protocol == 2259:
            with patch("endpilot.login.matches_vanilla_palette", return_value=True):
                bot, wire = await self.stationary_collect_world(protocol=protocol)
        else:
            bot, wire = await self.stationary_collect_world(protocol=protocol)
        b = self.b
        stand = (-3, 100, 3)
        await self.applied(bot, wire,
                           *(self.block((x, y, z), HASHED_AIR_RUNTIME_ID)
                             for x in range(-6, 1) for y in range(100, 104) for z in range(2, 13)))
        for z in (9, 10):
            with self.subTest(distance=z - 3.5):
                target = (-3, 101, z)
                await self.applied(bot, wire, self.block(target, 825916963))
                face = bot.mining_face(target).face
                self.assertEqual(face, 2, bot.mining_face(target))
                direct = self.task(bot.mine_block(target, face=None, timeout=1))
                await wire.writing(lambda p: ("START_DESTROY_BLOCK", target) in block_changes(p))
                await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID))
                await asyncio.wait_for(direct, 1)
                await self.applied(bot, wire, self.block(target, 825916963))
                collection = self.task(bot.collect_target_at_stance(
                    MiningTarget(target, face), stand_position=stand, expected_item_id=21, timeout=.4))
                await wire.writing(lambda p: ("START_DESTROY_BLOCK", target) in block_changes(p))
                # A block update is independent of a pickup. Keep the drop
                # distant and explicitly withhold Take and inventory gain.
                drop = self.drop(position=(-2.5, 101.5, z + .5))
                drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
                result = await asyncio.wait_for(collection, 1)
                self.assertTrue(result.block_after.is_air)
                self.assertFalse(result.pickup_confirmed)
                self.assertIsNone(result.approach)
                self.assertFalse(result.mining_release_unconfirmed)
                self.assertEqual(bot.inventory_count(21), 0)

        for target, blocker in (((-3, 101, 9), (-3, 101, 5)), ((-3, 101, 11), None)):
            await self.applied(bot, wire, self.block(target, 825916963),
                               *((self.block(blocker, 2150698529),) if blocker else ()))
            writes = len(wire.sent)
            result = await bot.collect_target_at_stance(
                MiningTarget(target, 2), stand_position=stand, expected_item_id=21, timeout=1)
            self.assertFalse(result.pickup_confirmed)
            self.assertEqual(result.status, "unreachable")
            self.assertFalse(any(block_changes(p) for p in wire.sent[writes:]))
            await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID),
                               *((self.block(blocker, HASHED_AIR_RUNTIME_ID),) if blocker else ()))

    async def test_stationary_collect_returns_only_an_actor_bound_own_pickup(self):
        for collector in (PLAYER, 12):
            with self.subTest(collector=collector):
                bot, wire = await self.stationary_collect_world()
                b = self.b
                pending = self.task(bot.collect_target_at_stance(
                    MiningTarget(TARGET, 4), stand_position=(-3, 100, 3), expected_item_id=21, timeout=2,
                ))
                await self.start_break(wire, TARGET)
                drop = self.drop(position=(-1.5, 100.5, 3.5))
                drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID), drop,
                                   b.TakeItemActorPacket(item_id=191, actor_id=collector), self.slot(21, 1))
                result = await asyncio.wait_for(pending, 1)
                self.assertIsNone(result.approach)
                self.assertFalse(result.mining_release_unconfirmed)
                self.assertIsNone(bot.mining_target)
                self.assertEqual(bot.inventory_count(21), 1)
                if collector == PLAYER:
                    self.assertEqual((result.status, result.collector_id, result.inventory_delta),
                                     ("collected", PLAYER, 1))
                    self.assertEqual((result.pickup_drop.runtime_id, result.pickup_drop.entity_id), (191, 5191))
                else:
                    self.assertEqual((result.status, result.collector_id), ("taken_by_other", 12))
                    self.assertIsNone(result.pickup_drop)
                    self.assertFalse(result.pickup_confirmed)
                frames = [p for p in wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
                self.assertTrue(all(not (p.move.x or p.move.y) for p in frames))
                self.assertEqual([name for p in frames for name, _ in block_changes(p)],
                                 ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

    async def test_stationary_collect_keeps_owned_pickup_but_refuses_uncertain_release(self):
        bot, wire = await self.stationary_collect_world()
        b = self.b
        release_started = asyncio.Event()

        async def hold_stop(packet):
            if any(name == "STOP_DESTROY_BLOCK" for name, _ in block_changes(packet)):
                release_started.set()
                await asyncio.Future()

        wire.on_send = hold_stop
        pending = self.task(bot.collect_target_at_stance(
            MiningTarget(TARGET, 4), stand_position=(-3, 100, 3), expected_item_id=21, timeout=.6,
        ))
        await self.start_break(wire, TARGET)
        drop = self.drop(position=(-1.5, 100.5, 3.5))
        drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID), drop,
                           b.TakeItemActorPacket(item_id=191, actor_id=PLAYER), self.slot(21, 1))
        await asyncio.wait_for(release_started.wait(), 1)
        result = await asyncio.wait_for(pending, 2)
        self.assertEqual(result.status, "mining_release_unconfirmed")
        self.assertTrue(result.timed_out)
        self.assertTrue(result.mining_release_unconfirmed)
        self.assertTrue(result.pickup_confirmed)
        self.assertEqual((result.collector_id, result.inventory_delta), (PLAYER, 1))
        self.assertEqual((result.pickup_drop.runtime_id, result.pickup_drop.entity_id), (191, 5191))
        self.assertEqual(bot.inventory_count(21), 1)
        self.assertEqual([name for p in wire.sent for name, _ in block_changes(p)],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

    async def test_stationary_collect_cancelled_while_queued_never_submits_start(self):
        bot, wire = await self.stationary_collect_world()
        # Use the actual lock while the real Wire receives equipment; only the
        # test clock is parked, so a waiter here belongs to this action.
        lock = bot._movement._action_lock
        await lock.acquire()
        try:
            pending = self.task(bot.collect_target_at_stance(
                MiningTarget(TARGET, 4), stand_position=(-3, 100, 3), expected_item_id=21, timeout=2,
            ))
            async with asyncio.timeout(1):
                while not lock._waiters:
                    await asyncio.sleep(0)
            pending.cancel()
        finally:
            lock.release()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 1)
        self.assertFalse(any(block_changes(packet) for packet in wire.sent))
        self.assertFalse(bot._blocks._mining_release_unconfirmed)
        self.assertIsNone(bot.mining_target)

    async def test_stationary_collect_refuses_displaced_stand_even_with_same_visible_face(self):
        bot, wire = await self.stationary_collect_world()
        b = self.b
        equipped, release = asyncio.Event(), asyncio.Event()

        async def held_equipment(packet):
            if isinstance(packet, b.MobEquipmentPacket):
                equipped.set()
                await release.wait()

        wire.on_send = held_equipment
        pending = self.task(bot.collect_target_at_stance(
            MiningTarget(TARGET, 4), stand_position=(-3, 100, 3), expected_item_id=21, timeout=2,
        ))
        try:
            await asyncio.wait_for(equipped.wait(), 1)
            await self.applied(bot, wire, b.MovePlayerPacket(
                player_id=PLAYER, pos=b.Vec3(x=-3.5, y=101.62, z=3.5),
                rot=b.Vec2(x=0, y=-90), on_ground=True, reset_position=0,
            ))
            self.assertEqual(bot.mining_face(TARGET).face, 4)
        finally:
            release.set()
        result = await asyncio.wait_for(pending, 1)
        self.assertEqual(result.status, "stance_unconfirmed")
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertIsNone(bot.mining_target)
        self.assertFalse(any(block_changes(p) for p in wire.sent))

        # A completed older hold can be hidden by the public mining_target.
        await bot.start_mining(TARGET, face=4)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID))
        self.assertIsNone(bot.mining_target)
        writes = len(wire.sent)
        busy = await bot.collect_target_at_stance(
            MiningTarget(NEXT, 4), stand_position=(-4, 100, 3), expected_item_id=21, timeout=2,
        )
        self.assertEqual(busy.status, "mining_input_busy")
        self.assertFalse(busy.mining_release_unconfirmed)
        self.assertEqual(len(wire.sent), writes)
        await bot.stop_mining()
        self.assertEqual(block_changes(wire.sent[-1]), (("STOP_DESTROY_BLOCK", (0, 0, 0)),))

    async def test_foreign_take_plus_own_inventory_gain_is_not_owned_pickup(self):
        bot, wire = await self.play()
        async def refuse_unowned_continuation(packet):
            if ("START_DESTROY_BLOCK", NEXT) in block_changes(packet):
                self.fail("started the next target after a foreign pickup")

        wire.on_send = refuse_unowned_continuation
        collecting = self.task(bot.collect_targets((TARGET, NEXT), ticks=0, search_radius=0, timeout=2))
        await self.start_break(wire, TARGET)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID),
                           self.drop(position=(-1.5, 100.5, 3.5)),
                           self.b.TakeItemActorPacket(item_id=191, actor_id=12), self.slot(DIRT, 1))
        result = await asyncio.wait_for(collecting, 1)
        (row,) = result.results
        self.assertEqual((row.position, row.status, row.collector_id), (TARGET, "taken_by_other", 12))
        self.assertFalse(row.pickup_confirmed)
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assertEqual(bot.observed_block(NEXT).runtime_id, ORE)
        self.assertEqual([p for frame in wire.sent for name, p in block_changes(frame)
                          if name == "START_DESTROY_BLOCK"], [TARGET])

    async def test_own_take_waits_for_input_release_then_next_action_can_start(self):
        for mixed in (False, True):
            with self.subTest(api="mixed" if mixed else "standalone"):
                await self.check_owned_release(mixed=mixed)

    async def check_owned_release(self, *, mixed):
        bot, wire = await self.play()
        await self.applied(bot, wire, self.drop())
        (drop,) = bot.observed_drops
        neutral, finish = asyncio.Event(), asyncio.Event()
        completed = asyncio.Event()
        frames = []

        async def hold_release(packet):
            if not isinstance(packet, self.b.PlayerAuthInputPacket) or block_changes(packet):
                return
            directed = bool(packet.move.x or packet.move.y)
            frames.append(directed)
            if frames == [True, False]:
                neutral.set()
                await finish.wait()
                completed.set()

        wire.on_send = hold_release
        if mixed:
            collecting = self.task(bot.collect_mixed_targets((drop,), ticks=1, timeout=2))
        else:
            collecting = self.task(bot.collect_drop(drop.runtime_id, ticks=1, timeout=2))
        try:
            await asyncio.wait_for(neutral.wait(), 1)
            await self.applied(bot, wire, self.b.TakeItemActorPacket(item_id=191, actor_id=PLAYER),
                               self.slot(DIRT, 1))
            self.assertNotIn(drop, bot.observed_drops)
            await self.remains_pending(collecting)
        finally:
            finish.set()
        outcome = await asyncio.wait_for(collecting, 1)
        if mixed:
            (picked,) = outcome.results
            self.assertEqual((picked.target, picked.status), (drop, "picked_up"))
            self.assertEqual(
                (picked.pickup.item_runtime_id, picked.pickup.item_entity_id, picked.pickup.collector_runtime_id),
                (drop.runtime_id, drop.entity_id, PLAYER),
            )
        else:
            self.assertEqual(outcome, drop)
        self.assertTrue(completed.is_set())
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assertTrue(frames and frames[0] and not frames[-1])
        self.assertNotIn(True, frames[1:])

        mining = self.task(bot.mine_block(TARGET, face=4, timeout=2))
        await self.start_break(wire, TARGET)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID))
        self.assertEqual(await asyncio.wait_for(mining, 1), BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
        await bot.close()

    def test_sampled_exterior_catalog_does_not_replace_collision(self):
        from endpilot.block_data import vanilla_block_state

        leaves = vanilla_block_state(2110714365, hashed=True)  # Stock oak leaves.
        flower = vanilla_block_state(3233502840, hashed=True)  # Stock cornflower.
        self.assertTrue(leaves.dry_owner_contained)
        self.assertTrue(flower.dry_owner_contained)
        self.assertIsNone(leaves.collision_boxes)
        self.assertEqual(leaves.dry_collision_boxes, ((0., 0., 0., 1., 1., 1.),))
        self.assertEqual(flower.dry_collision_boxes, ())
        for runtime_id in (8769, 8770, 8771):
            quartz = vanilla_block_state(runtime_id, hashed=False)
            self.assertEqual(quartz.name, "minecraft:quartz_pillar")
            self.assertEqual(quartz.collision_boxes, ((0., 0., 0., 1., 1., 1.),))
            self.assertFalse(quartz.dry_owner_contained)

    def test_incomplete_or_unrelated_exterior_catalog_confers_no_bound(self):
        import json
        from importlib.resources import files
        from endpilot.block_data import _dry_exterior_indices

        root = files("endpilot")
        harvest = json.loads(root.joinpath("data", "v2225", "harvest.json").read_text(encoding="utf-8"))
        collision = json.loads(root.joinpath("data", "v2225", "collision.json").read_text(encoding="utf-8"))
        names = []
        for last, name in harvest["block_names"]:
            names.extend([name] * (last + 1 - len(names)))
        ids = collision["dry_owner_contained_ids"]
        self.assertEqual(_dry_exterior_indices(ids, names), frozenset(ids))
        for unproved in (None, ids[1:], ids[:-1] + [ids[0]], ids[:-1] + [8769], ids[:-1] + [True]):
            self.assertEqual(_dry_exterior_indices(unproved, names), frozenset())
