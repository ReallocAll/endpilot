import asyncio
import unittest
from types import MethodType, SimpleNamespace

from endpilot import Bot
from endpilot.block_raycast import BlockRaycastResult
from endpilot.blocks import Blocks, HASHED_AIR_RUNTIME_ID
from endpilot.containers import Containers
from endpilot.protocol import Protocol, RawPacket
from endpilot.passages import _PassageObservation, _read_passage

LOW = (-2, 64, 1)
UPPER = (-2, 65, 1)
CLOSED, OPEN, TOP = 4093841938, 2625516407, 854181213
HIT = BlockRaycastResult("hit", 0, LOW, 5, (1., .56, .44), 2.06)


class Link:
    protocol = Protocol(2225)

    def __init__(self):
        self.callbacks = []

    def subscribe_raw(self, f):
        self.callbacks.append(f)
        return lambda: self.callbacks.remove(f)

    def subscribe_reader_end(self, f):
        return lambda: None

    def state_changed(self):
        update = RawPacket(self.protocol.binding.UpdateBlockPacket.ID, b"")
        for f in tuple(self.callbacks):
            f(update)


class FixtureBot:
    open_wooden_door = Bot.open_wooden_door
    _click_navigation_passage = Bot._click_navigation_passage
    _owned_dry_session = None
    session_end = None
    def __init__(self, *, opened=False, visible=True):
        self.link = Link()
        self._session = object()
        self._movement = SimpleNamespace(input_position=(.5, 65.62, .5))
        self._blocks = Blocks(self.link, self._movement, None, hashed_runtime_ids=True,
                              player_game_type="SURVIVAL")
        self._inventory = SimpleNamespace(
            selected_slot=0, selection_revision=1, _selection_writes=False,
            held_item=SimpleNamespace(predicted_count=None, selection_source="server"),
        )
        b = self.link.protocol.binding
        self._inventory.item_or_empty = lambda _: b.SerializedNetworkItemStackDescriptor(
            id=0, stack_size=0, aux_value=0, net_id_variant=None, block_runtime_id=0, user_data_buffer=b"",
        )
        self._containers = SimpleNamespace(inventory=self._inventory, packets=self.link, movement=self._movement)
        self._containers.click_block = MethodType(Containers.click_block, self._containers)
        self._containers._block_click_packet = MethodType(Containers._block_click_packet, self._containers)
        self.link.send = self.link_send
        self._blocks._updates[(*UPPER, 0)] = TOP
        for p in (LOW, UPPER):
            self._blocks._updates[(*p, 1)] = HASHED_AIR_RUNTIME_ID
        self._set_open(opened)
        self.hit = HIT if visible else BlockRaycastResult("unknown", 0)
        self.before_sync_return = lambda: None
        self.before_link = lambda: None
        self.effect = True
        self.sent = 0
        self.sending = asyncio.Event()
        self.waiting_sync = asyncio.Event()
        self.sync_gate = asyncio.Event()
        self.sync_gate.set()

    def _navigation_passage_permission(self):
        return None

    def _navigation_inventory_slot(self, inventory, index):
        return SimpleNamespace(id=0, stack_size=0)

    def _set_open(self, state):
        self._blocks._updates[(*LOW, 0)] = OPEN if state else CLOSED
        self.link.state_changed()

    def raycast_block(self, **kwargs):
        self.assert_reach(kwargs)
        return self.hit

    @staticmethod
    def assert_reach(kwargs):
        assert kwargs == {"max_distance": 6.7}

    async def wait_for_position_sync(self, timeout):
        self.waiting_sync.set()
        await self.sync_gate.wait()
        self.before_sync_return()

    async def link_send(self, packet, *, _before_send):
        q = self.link.protocol.decode(self.link.protocol.encode(packet)).variant_transaction
        assert (q.pos.x, q.pos.y, q.pos.z) == LOW and q.face == HIT.face
        assert q.target_block_id == CLOSED and q.item.id == 0 and q.item.stack_size == 0
        assert (0, LOW) in self._blocks._passage_clicks
        self.before_link()
        _before_send()
        self.sent += 1
        self.sending.set()
        if self.effect:
            self._set_open(True)


class TestOpenWoodenDoor(unittest.IsolatedAsyncioTestCase):
    async def test_already_open_never_toggles(self):
        b = FixtureBot(opened=True)
        self.assertEqual(await b.open_wooden_door(LOW), "already_open")
        self.assertEqual(b.sent, 0)
        self.assertFalse(b.waiting_sync.is_set())

    async def test_closed_is_clicked_once_and_observed(self):
        b = FixtureBot()
        self.assertEqual(await b.open_wooden_door(LOW), "opened")
        self.assertEqual(await b.open_wooden_door(LOW), "already_open")
        self.assertEqual(b.sent, 1)
        self.assertEqual(b._blocks._updates[(*UPPER, 0)], TOP)

    async def test_opens_during_sync_or_before_link(self):
        for where in ("before_sync_return", "before_link"):
            with self.subTest(where=where):
                b = FixtureBot()
                setattr(b, where, lambda: b._set_open(True))
                self.assertEqual(await b.open_wooden_door(LOW), "already_open")
                self.assertEqual(b.sent, 0)

    async def test_direct_and_navigation_require_observed_empty_hand(self):
        for action in ("direct", "navigation"):
            for mode in ("empty", "default_unknown", "default_nonempty", "selected_unknown",
                         "pending_selection", "revision_changed", "denied", "authorize_denied"):
                if action == "direct" and mode == "authorize_denied":
                    continue
                with self.subTest(action=action, mode=mode):
                    b = FixtureBot()
                    inv = b._inventory
                    if mode.startswith("default"):
                        inv.held_item.selection_source = "default"
                    if mode == "pending_selection":
                        inv._selection_writes = True
                    if mode == "denied":
                        b._navigation_passage_permission = lambda: False
                    if mode == "revision_changed":
                        def change_selection():
                            inv.selection_revision += 1
                        b.before_link = change_selection
                    reads = []
                    def read_slot(inventory, slot):
                        self.assertIs(inventory, inv)
                        reads.append(slot)
                        if mode == "selected_unknown" or mode == "default_unknown" and slot == 8:
                            return None
                        if mode == "default_nonempty" and slot == 8:
                            return SimpleNamespace(id=1, stack_size=1)
                        return SimpleNamespace(id=0, stack_size=0)
                    b._navigation_inventory_slot = read_slot
                    looks = []
                    async def look_at(point):
                        looks.append(point)
                    b._movement.look_at = look_at
                    if action == "direct":
                        result = await b.open_wooden_door(LOW)
                        self.assertEqual(looks, [])
                        self.assertEqual(result, "opened" if mode == "empty" else "unconfirmed")
                    else:
                        watch = _PassageObservation(b._blocks, LOW, 2, b._navigation_passage_permission)
                        watch.arm(_read_passage(b._blocks, LOW))
                        authorized = []
                        def authorize():
                            authorized.append(True)
                            if mode == "authorize_denied":
                                return False
                            watch.submitted = True
                            return True
                        try:
                            result = await b._click_navigation_passage(HIT, authorize, watch)
                        finally:
                            watch.release()
                        self.assertEqual(result, "sent" if mode == "empty" else (
                            "rejected" if mode == "denied" else "unknown"))
                        self.assertEqual(len(looks), int(mode in ("empty","revision_changed","authorize_denied")))
                        self.assertEqual(bool(authorized), mode in ("empty", "authorize_denied"))
                    self.assertEqual(b.sent, int(mode == "empty"))
                    if mode.startswith("default"):
                        self.assertEqual(reads, list(range(9)))
                    self.assertFalse(b._blocks._passage_clicks)

    async def test_direct_local_count_prediction_still_refuses_click(self):
        b = FixtureBot()
        b._inventory.held_item.predicted_count = 0
        self.assertEqual(await b.open_wooden_door(LOW), "unconfirmed")
        self.assertEqual(b.sent, 0)

    async def test_unknown_target_or_sight_has_no_click(self):
        for target in (LOW, UPPER, (0, 0, 0)):
            b = FixtureBot(visible=False)
            self.assertEqual(await b.open_wooden_door(target), "unconfirmed")
            self.assertEqual(b.sent, 0)

    async def test_cancel_before_sending_does_not_click(self):
        b = FixtureBot()
        b.sync_gate.clear()
        t = asyncio.create_task(b.open_wooden_door(LOW))
        await b.waiting_sync.wait()
        t.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t
        self.assertEqual(b.sent, 0)

    async def test_cancel_at_handoff_does_not_click(self):
        b = FixtureBot()
        b.before_link = lambda: asyncio.current_task().cancel()
        t = asyncio.create_task(b.open_wooden_door(LOW))
        with self.assertRaises(asyncio.CancelledError):
            await t
        self.assertEqual(b.sent, 0)
        self.assertFalse(b._blocks._passage_clicks)

    async def test_timeout_or_cancel_after_submit_does_not_retry(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                b = FixtureBot()
                b.effect = False
                if cancel:
                    t = asyncio.create_task(b.open_wooden_door(LOW))
                    await b.sending.wait()
                    t.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await t
                else:
                    self.assertEqual(await b.open_wooden_door(LOW, timeout=.01), "unconfirmed")
                self.assertEqual(await b.open_wooden_door(LOW), "unconfirmed")
                self.assertEqual(b.sent, 1)
                b._set_open(True)
                await asyncio.sleep(0)
                self.assertFalse(b._blocks._passage_clicks)
                self.assertEqual(await b.open_wooden_door(LOW), "already_open")


if __name__ == "__main__":
    unittest.main()
