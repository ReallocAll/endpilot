"""SDK contracts exercised through public Client calls and a local message peer."""

import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

from endpilot import Client, MiningAborted, MiningTarget
from endpilot.blocks import BlockUpdate, HASHED_AIR_RUNTIME_ID
from endpilot.protocol import RawPacket, read_batch, write_batch

PLAYER = 7
TARGET = (-2, 100, 3)
NEXT = (-3, 100, 4)
ORE = 0x54A1D0FD
DIRT = 13


def block_changes(packet):
    return tuple((a.player_action_type.name, (a.pos.x, a.pos.y, a.pos.z))
                 for a in getattr(packet, "player_block_actions", ()) or ())


class Wire:
    """Encode peer messages and decode Client writes; no mocked SDK internals."""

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
        bot = Client(name, protocol=protocol)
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

    async def test_command_feedback_requires_the_native_text_body(self):
        bot = self.bot(protocol=2259)
        wire = self.peer(bot)
        b = bot.protocol.binding
        await self.connect(bot, wire)

        async def respond(packet):
            if isinstance(packet, b.CommandRequestPacket):
                wire.emit(
                    b.TextPacket(body=b.TextPacket.AuthorAndMessage(
                        type=b.TextPacketType.TEXT_OBJECT, author="Server", message="unrelated",
                    )),
                    b.TextPacket(body=b.TextPacket.MessageOnly(
                        type=b.TextPacketType.TEXT_OBJECT, message="command feedback",
                    )),
                )

        wire.on_send = respond
        result = await bot.execute_command("/say hello", timeout=1)
        self.assertEqual(result.body.message, "command feedback")

    async def test_refresh_workbench_requires_fresh_complete_native_contents(self):
        for number in (776, 1001, 2225):
            with self.subTest(number=number):
                bot = self.bot(protocol=number)
                wire = self.peer(bot)
                b = bot.protocol.binding
                stack = b.NetworkItemStackDescriptor if number < 1001 else type(b.InventorySlotPacket().item)
                main = b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[stack()] * 36)
                ui = b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[stack()] * 54)
                # Protocol 776 can send this snapshot before the observed opening.
                wire.emit(main, ui, b.ContainerOpenPacket(
                    container_id=3, type=b.ContainerType.WORKBENCH, entity_unique_id=-1,
                    pos=type(b.ContainerOpenPacket().pos)(x=0, y=64, z=0),
                ))
                await self.connect(bot, wire)
                async with asyncio.timeout(2):
                    while bot.open_window is None:
                        await asyncio.sleep(0)
                self.assertIsNone(bot.crafting_slots)

                refreshing = self.task(bot.refresh_personal_inventory(timeout=2))
                request = await wire.writing(lambda packet: isinstance(packet, b.InventoryTransactionPacket))
                variant = request.transaction if number < 1001 else request.variant_transaction
                self.assertEqual(type(variant).__name__, "InventoryMismatchData")
                self.assertEqual(variant.transaction.actions, [])
                wire.emit(main, b.InventoryContentPacket(
                    inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[stack()] * 33,
                ))
                async with asyncio.timeout(2):
                    while not bot.crafting_slots:
                        await asyncio.sleep(0)
                self.assertFalse(refreshing.done())
                wire.emit(ui)
                await refreshing
                self.assertEqual(set(bot.crafting_slots), set(range(32, 41)))
                self.assertTrue(all(slot.count == 0 for slot in bot.crafting_slots.values()))
                await bot.close()

    async def test_workbench_refresh_does_not_complete_after_local_close_handoff(self):
        bot = self.bot(protocol=776)
        wire = self.peer(bot)
        b = bot.protocol.binding
        wire.emit(b.ContainerOpenPacket(
            container_id=3, type=b.ContainerType.WORKBENCH, entity_unique_id=-1,
            pos=type(b.ContainerOpenPacket().pos)(x=0, y=64, z=0),
        ))
        await self.connect(bot, wire)
        async with asyncio.timeout(2):
            while bot.open_window is None:
                await asyncio.sleep(0)
        window = bot.open_window
        refreshing = self.task(bot.refresh_personal_inventory(timeout=2))
        await wire.writing(lambda packet: isinstance(packet, b.InventoryTransactionPacket))
        closing = self.task(bot.close_container(timeout=2, expected_window=window))
        await wire.writing(lambda packet: isinstance(packet, b.ContainerClosePacket))
        self.assertIs(bot.open_window, window)
        self.assertTrue(bot.container_close_requested(window))

        empty = b.NetworkItemStackDescriptor()
        wire.emit(
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty] * 36),
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slots=[empty] * 54),
        )
        with self.assertRaisesRegex(RuntimeError, "window changed"):
            await refreshing
        wire.emit(b.ContainerClosePacket(container_id=3))
        self.assertIs(await closing, window)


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
        old_owner = bot._live.movement._input_owner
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
        self.assertIsNot(bot._live.movement._input_owner, old_owner)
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


    async def test_exact_container_close_evidence_survives_cancellation_and_replacement(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot = self.bot(protocol=protocol)
                wire = self.peer(bot)
                b = wire.protocol.binding
                await self.connect(bot, wire)
                opened = b.ContainerOpenPacket(container_id=2, type=b.ContainerType.WORKBENCH,
                    entity_unique_id=-1)
                await self.applied(bot, wire, opened)
                window = bot.open_window
                self.assertIsNotNone(window)

                def closes():
                    return [p for p in wire.sent if isinstance(p, b.ContainerClosePacket)
                            and not p.server_initiated_close]

                self.assertIs(bot.container_close_requested(window), False)
                # Interrupt before the actual packet handoff. The real submission
                # callback has not run; retry must still submit one close.
                before_handoff, gate = asyncio.Event(), asyncio.Event()
                connection_type = type(bot.packets)
                send = connection_type.send

                async def gated_send(connection, packet, **kwargs):
                    if connection is bot.packets and isinstance(packet, b.ContainerClosePacket):
                        before_handoff.set()
                        await gate.wait()
                    return await send(connection, packet, **kwargs)

                with patch.object(connection_type, "send", gated_send):
                    pending = self.task(bot.close_container(expected_window=window, timeout=2))
                    await asyncio.wait_for(before_handoff.wait(), 1)
                    self.assertIs(bot.container_close_requested(window), False)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                self.assertEqual(closes(), [])
                self.assertIs(bot.container_close_requested(window), False)

                # The peer accepts the encoded close frame but withholds the
                # transport return and server receipt: submission is uncertain.
                after_handoff, send_return = asyncio.Event(), asyncio.Event()

                async def delayed_return(packet):
                    if isinstance(packet, b.ContainerClosePacket):
                        after_handoff.set()
                        await send_return.wait()

                wire.on_send = delayed_return
                pending = self.task(bot.close_container(expected_window=window, timeout=2))
                await asyncio.wait_for(after_handoff.wait(), 1)
                outgoing = await wire.writing(lambda p: isinstance(p, b.ContainerClosePacket))
                self.assertIs(outgoing, closes()[0])
                self.assertIs(bot.container_close_requested(window), True)
                self.assertEqual(len(closes()), 1)
                self.assertEqual(closes()[0].container_id, window.container_id)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                wire.on_send = None
                self.assertIs(bot.container_close_requested(window), True)
                self.assertIs(bot.open_window, window)
                joined = self.task(bot.close_container(expected_window=window, timeout=2))
                joined_again = self.task(bot.close_container(expected_window=window, timeout=2))
                await self.remains_pending(joined)
                await self.remains_pending(joined_again)
                self.assertEqual(len(closes()), 1)
                await self.applied(bot, wire, b.ContainerClosePacket(container_id=2,
                    container_type=b.ContainerType.WORKBENCH, server_initiated_close=True))
                self.assertIs(await joined, window)
                self.assertIs(await joined_again, window)
                self.assertIsNone(bot.container_close_requested(window))

                # A repeated server ID is not the same SDK window. Rejoining the
                # superseded pending request must not submit to its replacement.
                await self.applied(bot, wire, opened)
                old = bot.open_window
                replacing = self.task(bot.close_container(expected_window=old, timeout=2))
                await wire.writing(lambda p: isinstance(p, b.ContainerClosePacket))
                await self.remains_pending(replacing)
                self.assertIs(bot.container_close_requested(old), True)
                self.assertEqual(len(closes()), 2)
                await self.applied(bot, wire, opened)
                replacement = bot.open_window
                self.assertEqual(old, replacement)
                self.assertIsNot(old, replacement)
                self.assertIsNone(await replacing)
                self.assertIsNone(bot.container_close_requested(old))
                self.assertIs(bot.container_close_requested(replacement), False)
                self.assertIsNone(await bot.close_container(expected_window=old))
                self.assertEqual(len(closes()), 2)
                self.assertIs(bot.open_window, replacement)
                await bot.close()
                self.assertIsNone(bot.container_close_requested(replacement))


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

        with patch("endpilot._bot_session_owner.acquire_online_identity", delayed_credentials):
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


    async def start_break(self, wire, position):
        frame = await wire.writing(block_changes)
        self.assertEqual(block_changes(frame), (("START_DESTROY_BLOCK", position),))
        self.assertEqual(frame.input_mode, wire.protocol.binding.InputMode.TOUCH)
        self.assertEqual(frame.new_interaction_model, wire.protocol.binding.NewInteractionModel.TOUCH)
        self.assertIn(wire.protocol.binding.PlayerAuthInputPacket.InputData.PERFORM_BLOCK_ACTIONS, frame.input_data)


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
        self.assertIs(bot.movement_state.position_observation, observed)
        await self.applied(bot, wire, b.CorrectPlayerMovePredictionPacket(
            pos=b.Vec3(x=-2.5, y=101.62, z=3.6), pos_delta=b.Vec3(x=0, y=0, z=0),
            tick=inputs[-1].client_tick, on_ground=True,
        ))
        correction = bot.position_observation
        self.assertEqual(correction.source, "CorrectPlayerMovePrediction")
        self.assertGreater(correction.sequence, observed.sequence)
        self.assertIs(bot.movement_state.position_observation, correction)
        self.assertAlmostEqual(correction.position[2], 3.6, places=5)


    async def test_own_travel_evidence_has_one_age_and_observation(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, wire = await self.play(protocol=protocol)
                b = self.b
                movement = bot._live.movement
                reports = movement._reports
                self.assertFalse(reports.ground_move.after(-1, require_tick=True))
                await bot.walk_forward(ticks=2)
                tick = movement._tick - 1
                pos = b.Vec3(x=-2.5, y=101.62, z=3.75)
                rot = b.Vec2(x=0, y=0)
                await self.applied(bot, wire, b.MovePlayerPacket(
                    player_id=PLAYER, pos=pos, rot=rot, on_ground=True, reset_position=0, tick=tick))
                report = reports.ground_move
                self.assertIs(report.observation, bot.position_observation)
                self.assertTrue(report.after(tick-1, require_tick=True))
                self.assertFalse(report.after(tick))
                await self.applied(bot, wire, b.MovePlayerPacket(
                    player_id=PLAYER+7, pos=pos, rot=rot, on_ground=True, reset_position=0, tick=tick))
                self.assertIs(reports.ground_move, report)
                self.assertEqual(reports.travel_reports, report.sequence)
                await self.applied(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    pos=pos, pos_delta=b.Vec3(x=0, y=0, z=0), tick=movement._tick, on_ground=True))
                self.assertIs(bot.position_observation, report.observation)
                self.assertGreater(reports.travel_reports, report.sequence)

    async def test_only_a_current_grounded_correction_settles_external_motion(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, wire = await self.play(protocol=protocol)
                movement, b = bot._live.movement, self.b
                impulse = b.SetActorMotionPacket(runtime_id=PLAYER, motion=b.Vec3(x=.25, y=0, z=0))
                tick = movement._tick
                await self.applied(bot, wire, impulse)
                self.assertEqual(movement._reports.unsettled_impulse_tick, tick)
                correction = b.CorrectPlayerMovePredictionPacket(
                    pos=b.Vec3(x=-2.5, y=101.62, z=3.5), pos_delta=b.Vec3(x=0, y=0, z=0),
                    tick=tick, on_ground=True)
                await self.applied(bot, wire, correction)
                self.assertEqual(movement._reports.unsettled_impulse_tick, tick)
                await bot.walk_forward(ticks=1)
                await self.applied(bot, wire, correction)
                self.assertIsNone(movement._reports.unsettled_impulse_tick)

    async def test_box_goal_plans_only_a_verified_cell_without_sending_input(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                await self.box_goal_wire(prot=protocol)

    async def box_goal_wire(self, *, prot):
        from endpilot import BoxGoal, NavigationRules
        from endpilot.block_data import _hashes_for_name

        bot, wire = await self.pickup_world(protocol=prot)
        blocked = (1, 100, 3)
        stone = _hashes_for_name("minecraft:stone", protocol=prot)[0]
        await self.applied(bot, wire, self.block(blocked, stone))
        rules = NavigationRules(search_radius=8, vertical_radius=0, max_digs=0, max_placements=0,
                                allow_swimming=False, allow_parkour=False, allow_sprinting=False)
        start_inputs = len(wire.sent)
        goal = BoxGoal((1, 100, 3), (2, 100, 4))
        plan = await bot.plan_navigation_async(goal, rules=rules, timeout=2.)
        self.assertEqual(plan.status, "found")
        self.assertNotEqual(plan.endpoint, blocked)
        self.assertEqual(plan.endpoint[1], 100)
        self.assertIn(plan.endpoint[0], (1, 2))
        self.assertIn(plan.endpoint[2], (3, 4))
        self.assertEqual(len(wire.sent), start_inputs)
        away = await bot.plan_navigation_async(BoxGoal((1, 102, 3), (2, 103, 4)), rules=rules, timeout=2.)
        self.assertNotEqual(away.status, "found")
        self.assertEqual(len(wire.sent), start_inputs)

    async def test_mining_guard_distinguishes_veto_before_and_after_start(self):
        bot, wire = await self.play()
        with self.assertRaises(MiningAborted) as refused:
            await bot.mine_block(TARGET, face=4, timeout=2, continue_guard=lambda: False)
        self.assertFalse(any(block_changes(p) for p in wire.sent))
        self.assertIs(refused.exception.start_committed, False)

        allowed = True
        mining = self.task(bot.mine_block(TARGET, face=4, timeout=2, continue_guard=lambda: allowed))
        await self.start_break(wire, TARGET)
        allowed = False
        with self.assertRaises(MiningAborted) as interrupted:
            await asyncio.wait_for(mining, 1)
        self.assertIs(interrupted.exception.start_committed, True)
        self.assertEqual([name for p in wire.sent for name, _ in block_changes(p)],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

    async def test_continued_break_keeps_one_attempt_and_owes_stop_after_air(self):
        bot, wire = await self.play()
        await bot.start_mining(TARGET, face=4)
        await bot.continue_mining(TARGET, face=4)
        self.assertEqual(bot.mining_target.position, TARGET)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID))
        self.assertIsNone(bot.mining_target)
        self.assertIsNotNone(await bot.stop_mining())
        self.assertIsNone(await bot.stop_mining())
        self.assertEqual([name for frame in wire.sent for name, _ in block_changes(frame)],
                         ["START_DESTROY_BLOCK", "CONTINUE_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])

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


    async def test_stationary_collect_cancelled_while_queued_never_submits_start(self):
        bot, wire = await self.stationary_collect_world()
        # Use the actual lock while the real Wire receives equipment; only the
        # test clock is parked, so a waiter here belongs to this action.
        lock = bot._live.movement._action_lock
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
        self.assertFalse(bot._live.blocks.mining.release_unconfirmed)
        self.assertIsNone(bot.mining_target)


    async def test_nearby_queries_share_predicted_feet_between_server_reports(self):
        bot, wire = await self.play()
        original = bot.last_server_position
        await self.applied(bot, wire, self.drop(191, position=(-2.5, 100., 3.5)),
                           self.drop(192, position=(2.5, 100., 3.5)))
        self.assertEqual(bot.nearest_entity().runtime_id, 191)
        position = bot._live.movement._positions
        self.assertTrue(position.commit_input(position.input_origin, (2.5, original[1], 3.5)))
        self.assertEqual(bot.last_server_position, original)
        self.assertEqual(bot.nearest_entity().runtime_id, 192)
        self.assertEqual(bot.nearest_entity(lambda actor: actor.runtime_id == 191).runtime_id, 191)
        self.assertEqual(bot.find_blocks("air", radius=0).center, (2, 100, 3))
        from endpilot.mcp_server import create_server
        players = []
        server = create_server(lambda server, player: players.append(player))
        with patch.object(players[0], "connected_bot", return_value=bot):
            state = (await server.call_tool("observe", {"details": True})).structured_content
            items = (await server.call_tool("inventory", {})).structured_content["items"]
        overview = state
        self.assertEqual(overview["nearby"][0]["runtime_id"], 192)
        self.assertEqual(overview["nearby"][0]["entity_id"], bot.nearest_entity().entity_id)
        self.assertIsNone(overview["nearby"][0]["navigation_feet"])
        self.assertEqual(tuple(overview["feet_cell"]), (2, 100, 3))
        self.assertEqual(overview["observed_slots"], len(bot.inventory_slots))
        self.assertEqual({item["slot"] for item in items},
                         {index for index, item in bot.inventory_slots.items() if item.id})
        self.assertEqual(tuple(state["feet_position"]), bot.feet_position)
        self.assertEqual(tuple(state["server_position"]), original)
        self.assertEqual(state["position_sequence"], bot.position_observation.sequence)

    async def test_counted_collection_replaces_only_a_settled_lost_drop(self):
        from endpilot.block_data import _hashes_for_name

        dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
        for unrelated_gain in (False, True):
            with self.subTest(unrelated_gain=unrelated_gain):
                bot, wire = await self.play()
                await self.applied(bot, wire, self.block(NEXT, dirt), self.block(TARGET, dirt))
                starts = []

                async def respond(packet):
                    for action, target in block_changes(packet):
                        if action != "START_DESTROY_BLOCK":
                            continue
                        starts.append(target)
                        runtime = 190 + len(starts)
                        own = len(starts) == 2
                        gain = [self.slot(DIRT, 1)] if own or unrelated_gain else []
                        await self.applied(
                            bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID),
                            self.drop(runtime, position=tuple(x + .5 for x in target)),
                            self.b.TakeItemActorPacket(item_id=runtime, actor_id=PLAYER if own else 12), *gain,
                        )

                wire.on_send = respond
                result = await bot.collect_by_count("minecraft:dirt", item_id=DIRT, count=1,
                                                    radius=2, ticks=0, search_radius=0, timeout=2)
                self.assertEqual(result.results[0].status, "taken_by_other")
                self.assertEqual(result.results[0].confirmed_item_count(DIRT), 0)
                if unrelated_gain:
                    self.assertEqual(starts, [NEXT])
                    self.assertEqual((result.stop_reason, result.collected_count), ("target_stopped", 0))
                else:
                    self.assertEqual(starts, [NEXT, TARGET])
                    self.assertEqual((result.stop_reason, result.collected_count), ("count_reached", 1))
                    self.assertEqual(result.results[1].pickup_drop.runtime_id, 192)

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
        relabelled = replace(row, status="collected")
        self.assertFalse(relabelled.pickup_confirmed)
        self.assertEqual(relabelled.confirmed_item_count(DIRT), 0)
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assertEqual(bot.observed_block(NEXT).runtime_id, ORE)
        self.assertEqual([p for frame in wire.sent for name, p in block_changes(frame)
                          if name == "START_DESTROY_BLOCK"], [TARGET])


    async def test_own_take_waits_for_input_release_then_next_action_can_start(self):
        for mixed in (False, True):
            with self.subTest(api="mixed" if mixed else "standalone"):
                await self.check_owned_release(mixed=mixed)


    async def pickup_world(self, *, protocol=2259):
        # The shared pickup route now requires actual observed dry terrain.
        # This fixture proves it with the native block packet stream, rather
        # than relying on legacy direct pursuit through unobserved columns.
        from endpilot.block_data import _hashes_for_name
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            bot,wire=await self.play(protocol=protocol)
        b=self.b
        stone=_hashes_for_name("minecraft:stone",protocol=protocol)[0]
        await self.applied(bot,wire,
            *(self.block((x,y,z),stone if y==99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5,5) for y in range(99,104) for z in range(0,7)),
            *(self.block((x,y,z),HASHED_AIR_RUNTIME_ID,layer=1)
              for x in range(-5,5) for y in range(99,104) for z in range(0,7)),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
               target_player=PLAYER,layers=[b.SerializedAbilitiesData.SerializedLayer(
               abilities_set=sum(1<<int(f) for f in (b.AbilitiesIndex.FLYING,b.AbilitiesIndex.NO_CLIP,b.AbilitiesIndex.WALK_SPEED)),
               ability_values=0,walk_speed=.1)])))
        self.assertIsNotNone(bot.stationary_supported_feet())
        return bot,wire

    async def check_owned_release(self, *, mixed):
        bot, wire = await self.pickup_world()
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
            self.assertEqual(outcome.item, drop)
        self.assertTrue(completed.is_set())
        self.assertEqual(bot.inventory_count(DIRT), 1)
        self.assertTrue(frames and frames[0] and not frames[-1])
        self.assertNotIn(True, frames[1:])

        await self.applied(bot, wire, self.block(TARGET, ORE))
        mining = self.task(bot.mine_block(TARGET, face=4, timeout=2))
        await self.start_break(wire, TARGET)
        await self.applied(bot, wire, self.block(TARGET, HASHED_AIR_RUNTIME_ID))
        self.assertEqual(await asyncio.wait_for(mining, 1), BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
        await bot.close()
