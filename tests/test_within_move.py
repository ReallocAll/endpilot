"""Planned player and chest moves through real command and verdict codecs."""
import asyncio
from unittest import IsolatedAsyncioTestCase

from endpilot.containers import Containers
from endpilot.inventory import Inventory, _stack_snapshot
from test_ordinary_protocol_actions import ChestObservation, Wire


class Move:
    def __init__(self, version, chest):
        self.wire = Wire(version)
        self.protocol = self.wire.protocol
        b = self.b = self.protocol.binding
        self.inventory = Inventory(self.wire, 17)
        self.chest = chest
        self.owner = Containers(self.wire, None, self.inventory, blocks=ChestObservation()) if chest else self.inventory
        self.domain = "LEVEL_ENTITY_CONTAINER" if chest else "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        self.window_id = 1 if chest else b.ContainerID.INVENTORY
        self.effects = []
        self.open()

    def item(self, count, net):
        return self.b.SerializedNetworkItemStackDescriptor(id=1, stack_size=count, net_id_variant=net)

    def receive(self, packet):
        self.owner._on_packet(self.protocol.encode(packet))

    def open(self):
        b = self.b
        if self.chest:
            self.receive(b.ContainerOpenPacket(container_id=1, type=b.ContainerType.CONTAINER,
                                                pos=b.BlockPos(x=2, y=64, z=3), entity_unique_id=-1))
        slots = [b.SerializedNetworkItemStackDescriptor()] * (27 if self.chest else 36)
        slots[2] = self.item(3, 12)
        self.receive(b.InventoryContentPacket(inventory_id=self.window_id, slots=slots))

    def observe(self, index, count, net):
        self.receive(self.b.InventorySlotPacket(inventory_id=self.window_id, slot=index, item=self.item(count, net)))

    async def start(self, timeout=2):
        pair = self.owner.slots[2], self.owner.slots[3]
        if self.chest:
            window = self.owner.window
            action = self.owner._move_within_container(
                window, 2, 3, 2, domain=self.domain, expected=pair, timeout=timeout,
                window_is_current=lambda: self.owner.window is window,
                on_submitted=lambda reply: None, on_confirmed=self.effects.append)
        else:
            action = self.inventory.move_item(
                2, 3, 2, timeout=timeout, _expected_slots=tuple(map(_stack_snapshot, pair)),
                _window_is_current=lambda: True, _on_range_confirmed=self.effects.append)
        count = len(self.wire.sent)
        task = asyncio.create_task(action)
        while len(self.wire.sent) == count:
            if task.done():
                raise AssertionError(await task)
            await asyncio.sleep(0)
        return task, self.wire.sent[-1].requests[0].client_request_id.raw_id

    def reply(self, rid, *, error=False, duplicate=False, rows=((2, 1, 12), (3, 2, 13))):
        b = self.b
        group = b.ItemStackResponseContainerInfo(full_container_name=b.FullContainerName(
            name=b.ContainerEnumName[self.domain]), slots=[b.ItemStackResponseSlotInfo(
                slot=i, requested_slot=i, amount=n, item_stack_net_id=b.ItemStackNetId(raw_id=net))
                for i, n, net in rows])
        verdict = b.ItemStackResponseInfo(result=b.ItemStackNetResult.ERROR if error else b.ItemStackNetResult.SUCCESS,
            client_request_id=b.ItemStackRequestId(raw_id=rid), containers=[] if error else [group])
        self.inventory._on_packet(self.protocol.encode(b.ItemStackResponsePacket(
            responses=[verdict] * (2 if duplicate else 1))))

    def counts(self):
        return tuple(self.owner.slots[i].stack_size for i in (2, 3))


class WithinMove(IsolatedAsyncioTestCase):
    async def test_observation_and_response_are_independent(self):
        for version in (2225, 2259):
            for chest in (False, True):
                with self.subTest(version=version, chest=chest):
                    move = Move(version, chest)
                    first, old = await move.start()
                    move.reply(old, error=True)
                    self.assertEqual((await first).result.name, "ERROR")
                    self.assertEqual(move.counts(), (3, 0))
                    task, rid = await move.start()
                    move.reply(old)
                    move.observe(4, 2, 17)
                    move.observe(2, 1, 12)
                    self.assertEqual(move.counts(), (1, 0))
                    self.assertFalse(task.done())
                    self.assertFalse(move.effects)
                    move.reply(rid)
                    await task
                    self.assertEqual(move.counts(), (1, 2))
                    move.observe(3, 4, 13)
                    move.reply(rid)
                    self.assertEqual(move.counts(), (1, 4))
                    self.assertEqual(move.effects, [2])

    async def test_corrections_and_ambiguous_verdicts(self):
        for chest in (False, True):
            move = Move(2259, chest)
            task, rid = await move.start()
            move.observe(2, 2, 12)
            move.reply(rid)
            await task
            self.assertEqual(move.counts(), (2, 0 if chest else 2))
            self.assertFalse(move.effects)
            move = Move(2225, chest)
            task, rid = await move.start()
            move.reply(rid, duplicate=True)
            with self.assertRaises(ValueError):
                await task
            self.assertFalse(move.effects)
            self.assertEqual(move.counts(), (3, 0))

    async def test_timeout_retains_request_but_reused_window_cannot_receive_it(self):
        for chest in (False, True):
            move = Move(2259, chest)
            task, rid = await move.start(timeout=.05)
            with self.assertRaises(TimeoutError) as error:
                await task
            self.assertEqual(error.exception._item_stack_request_id, rid)
            self.assertIn(rid, move.inventory._pending_requests)
            self.assertFalse(move.effects)
            if chest:
                move.receive(move.b.ContainerClosePacket(container_id=1, container_type=move.b.ContainerType.CONTAINER))
                move.open()
            move.reply(rid)
            self.assertEqual(move.counts(), (3, 0) if chest else (1, 2))
            self.assertEqual(move.effects, [] if chest else [2])
            self.assertFalse(move.inventory._pending_requests)

    async def test_lost_send_and_disconnect(self):
        for chest in (False, True):
            move = Move(2225, chest)
            send = move.wire.send

            async def lost(*args, **kwargs):
                await send(*args, **kwargs)
                raise ConnectionError("lost after handoff")

            move.wire.send = lost
            task, rid = await move.start()
            with self.assertRaises(ConnectionError):
                await task
            self.assertTrue(move.inventory._pending_requests[rid].has_failed_submission())
            move.reply(rid)
            self.assertEqual(move.counts(), (1, 2))
            self.assertFalse(move.effects)
            self.assertFalse(move.inventory._pending_requests)

            move = Move(2259, chest)
            task, rid = await move.start()
            move.inventory._end_requests()
            with self.assertRaises(ConnectionError):
                await task
            move.reply(rid)
            self.assertFalse(move.effects)
            self.assertEqual(move.counts(), (3, 0))

    async def test_incomplete_or_unbalanced_success_never_proves_a_move(self):
        for chest in (False, True):
            for rows in (((2, 1, 12),), ((2, 1, 12), (3, 1, 13)), ((2, 1, 12), (3, 2, 0)),
                         ((2, 1, 12), (3, 2, 12))):
                move = Move(2259, chest)
                task, rid = await move.start()
                move.reply(rid, rows=rows)
                await task
                self.assertFalse(move.effects)
                self.assertEqual(move.counts(), (3, 0))
