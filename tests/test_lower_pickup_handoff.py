"""Conditional natural Normal terrain replay (seed20261227211973).

Primary states were decoded read-only from the original closed server WAL.
Player/actor coordinates come from actual input and item-ground events.
The full saved cache and air auxiliary layer are a model, not the original
client's exact observation. Packet submissions are typed, mocked transport;
no real pickup, inventory receipt, BDS or new player movement is asserted.
"""
import asyncio
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from native_ground import put_block
from endpilot import NavigationRules
from endpilot.block_data import _hashes_for_name, _vanilla_state_properties
from endpilot.blocks import Blocks
from endpilot.entities import Entities
from endpilot.movement import Movement
from endpilot.protocol import Protocol

FEET = (-413.5, 77., 41.50558001805793)
OBS = (-413.5, 77.62001037597656, 43.5)
ANCHOR = (-412.125, 75.125, 42.58586883544922)
ACTOR = -4294967287
RUNTIME = 9
GOAL = (-413, 75, 42)
SINGLE_STEP = NavigationRules(max_digs=0, max_placements=0, max_ledge_drop=1)

PALETTE = {'a': ('minecraft:stone', {}), 'b': ('minecraft:dirt', {}), 'c': ('minecraft:grass_block', {}), 'd': ('minecraft:air', {}), 'e': ('minecraft:spruce_leaves', {'persistent_bit': 0, 'update_bit': 0}), 'f': ('minecraft:spruce_log', {'pillar_axis': 'y'}), 'g': ('minecraft:spruce_leaves', {'persistent_bit': 0, 'update_bit': 1})}
COLUMNS = """
aaaaaabcdee aaaaaabbfff aaaaaaabcee aaaaaaaabce aaaaaaabbcd aaaaaaabbcd aaaaaaaabbb aaaaaaabbcd aaaaaabbcdd aaaaabbcddd
aaaabbcddeg aaaaabbcdeg aaaaabbcdge aaaaabbcdgg aaaaaabbcgd aaaaaabbcdd aaaaaabbcdd aaaaabbcddd aaaabbcdddd aaaabbcdddd
aaaabbcddgg aaaabbcddgg aaaaabbcdge aaaaabbcdgd aaaaabbcdgd aaaaabbcddd aaaaabbcddd aaaabbcdddd aaaabbcdddd aaabbcddddd
aaabbcdddgd aaaabbcddgd aaaabbcdded aaaabbcddgd aaaabbcdddd aaaabbcdddd aaaabbcdddd aaabbcddddd aabbcdddddd aabbcdddddd
aaabbcddddd aaabbcddddd aaabbcddddd aaabbcddddg aaabbcddddd aabbcdddddd aabbcdddddd abbcddddddd abbcddddddd bbcdddddddd
abbcddddddd abbcdgddddd abbcdeddddg abbbfddffff abbcdddddde bbcdddddddd bbcdddddddd bcddddddddd cdddddddddd cdddddddddd
bcdedgddgdd bcdgdgddddd bcdgggedgdd cddgdgdddde cddgdgddddd cdddddddddd cdddddddddd ddddddddddd ddddddddddd ddddddddddd
cddgdgddedd cddggggdedd bfffffffegd dddgggedgdd dddgdgddddd ddddddddddd ddddddddddd ddddddddddd ddddddddddd ddddddddddd
dddgdgddgdd dddgdeddddd dgdggggdedd dgdedgddddd dgdgdgddddd ddddddddddd ddddddddddd ddddddddddd ddddddddddd ddddddddddd
ddddddddddd dgdgdgddddd dedgdgddddd dggggeddddd dgddddddddd dgddddddddd ddddddddddd dgddddddddd deddddddddd deddddddddd
ddddddddddd deddddddddd deededddddd fffeeeddddd deededddddd deddddddddd deddddddddd deddddddddd eeededddddd deddddddddd
ddddddddddd deddddddddd deddddddddd deededddddd deddddddddd deddddddddd deddddddddd eeededddddd ffeeedddddd eeededddddd
""".split()


class NaturalLowerPickup(IsolatedAsyncioTestCase):
    def fixture(self, *, pos=ANCHOR, grounded=True):
        protocol = Protocol(2259)
        b = protocol.binding
        wire = NS(protocol=protocol, subscribe_raw=lambda _: lambda: None,
                  subscribe_reader_end=lambda _: lambda: None, _reader_end_result=lambda: (False, None))
        player = Movement(wire, 1, _gap_jump_allowed=lambda: True, movement_speed=.1)
        blocks = Blocks(wire, player, None, hashed_runtime_ids=True, player_game_type="SURVIVAL",
                        _verified_vanilla_palette_protocol=2259)
        hashes = {}
        for char, (name, states) in PALETTE.items():
            exact = [i for i in _hashes_for_name(name, protocol=2259)
                     if _vanilla_state_properties(name, i, hashed=True, protocol=2259) == states]
            self.assertEqual(len(exact), 1, name)
            hashes[char] = exact[0]
        for i, col in enumerate(COLUMNS):
            x, z = -418 + i // 10, 38 + i % 10
            for y, char in enumerate(col, 71):
                if char != "?":
                    put_block(blocks, (x, y, z, 0), hashes[char])
                    put_block(blocks, (x, y, z, 1), hashes["d"])
        eye = FEET[0], FEET[1] + 1.62, FEET[2]
        player._positions.observe(OBS, "Respawn")
        player._positions.set_origin(eye)
        player._ray_pose_current = True
        player._observed_feet_ride_epoch = 0
        player._actor_flag_words = {0: 0, 92: 0}
        player._swimming = False
        player._predicted_jump_blocks = blocks
        player._positions.set_origin(eye)
        entities = Entities(wire, own_runtime_id=1)
        player._entities = entities

        def spawn():
            item = b.SerializedNetworkItemStackDescriptor(id=569, stack_size=1)
            entities._on_packet(protocol.encode(b.AddItemActorPacket(
                id=ACTOR, runtime_id=RUNTIME, item=item, pos=b.Vec3(x=pos[0], y=pos[1]+.5, z=pos[2]))))
        def move(on_ground, point=pos):
            entities._on_packet(protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=RUNTIME, new_position_x=point[0], new_position_y=point[1], new_position_z=point[2],
                is_on_ground=on_ground))))
        spawn()
        move(grounded)
        return player, blocks, entities, hashes, spawn, move

    async def trial(self, fault=None, *, rules=None):
        player, blocks, entities, hashes, spawn, move = self.fixture()
        actor = entities.get(RUNTIME)
        packets, routes, stops, submitted = [], [], [], []
        stale = None
        p=player.packets.protocol
        b=p.binding
        async def send(packet, before_send=None):
            nonlocal stale
            jumping = any("JUMP" in f.name for f in packet.input_data)
            if stale is None and jumping and fault not in (None,"stop_after"):
                stale = packet
                if fault == "airborne":
                    move(False)
                elif fault == "moved":
                    move(True,(ANCHOR[0]+.02,ANCHOR[1],ANCHOR[2]))
                elif fault == "replace":
                    entities._on_packet(p.encode(b.RemoveActorPacket(entity_id=ACTOR)))
                    spawn()
                    move(True)
                elif fault == "head":
                    blocks._on_packet(p.encode(b.UpdateBlockPacket(
                        pos=b.BlockPos(x=-413,y=76,z=42),runtime_id=hashes["a"],layer=0)))
            if before_send:
                before_send()
            submitted.append(packet)
            packets.append(p.decode(p.encode(packet)))
            if jumping and fault=="stop_after" and not stops:
                stops.append(asyncio.create_task(player.stop_moving()))

        def done(result, endpoint):
            routes.append((result,endpoint,player.state))
        with patch.object(player,"_send_typed_input",side_effect=send):
            await player._approach_drop(
                blocks,entities,actor,
                entities.get,
                rules=rules, ticks=120,deadline=asyncio.get_running_loop().time()+(12 if fault is None else 5),on_route_result=done)
            if stops:
                await asyncio.gather(*stops)
        return player,packets,routes,(stale, submitted)

    async def test_compact_descent_reaches_same_item_without_a_detour_or_pickup_claim(self):
        player, packets, routes, _ = await self.trial()
        result, endpoint, state = routes[0]
        self.assertEqual((result.status, result.stand_position, endpoint), ("reached", GOAL, GOAL))
        self.assertFalse(any("JUMP" in flag.name for p in packets for flag in p.input_data))
        self.assertTrue(any(p.pos_delta.y < -.07 for p in packets))
        self.assertEqual(state.velocity, (0., 0., 0.))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertIsNotNone(player._entities.get(RUNTIME))

    async def test_known_lower_item_uses_native_hop_and_budget_without_pickup_claim(self):
        player,packets,routes,_=await self.trial(rules=SINGLE_STEP)
        result,endpoint,state=routes[0]
        self.assertEqual((result.status,result.stand_position,endpoint),("reached",GOAL,GOAL))
        self.assertTrue(any(p.pos_delta.y<-.07 for p in packets))
        self.assertTrue(any(any("JUMP" in flag.name for flag in p.input_data) for p in packets))
        self.assertAlmostEqual(state.feet_position[1],75.,places=4)
        self.assertIsNone(state.on_ground)
        self.assertEqual(state.velocity,(0.,0.,0.))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertLessEqual(result.budget_ticks_charged,120)
        self.assertLessEqual(len(packets),122)
        self.assertFalse(packets[-1].move.x or packets[-1].move.y)
        self.assertIsNotNone(player._entities.get(RUNTIME))

    async def test_stale_irreversible_hop_never_reaches_transport(self):
        for fault in ("airborne","moved","replace","head"):
            with self.subTest(fault=fault):
                player,packets,routes,(stale,submitted)=await self.trial(fault, rules=SINGLE_STEP)
                self.assertIsNotNone(stale)
                # Later replanning may choose a fresh jump; the previous
                # irreversible input must never enter the actual transport.
                self.assertFalse(any(q is stale for q in submitted))
                for result,_,_ in routes:
                    self.assertLessEqual(result.budget_ticks_charged,120)
                if fault == "moved":
                    # The obsolete jump was refused before handoff. The same
                    # grounded item still permits a fresh route and launch.
                    self.assertTrue(any(any("JUMP" in flag.name for flag in q.input_data)
                                        for q in submitted))
                    self.assertTrue(player._entities.get(RUNTIME))
                if fault in ("airborne","replace"):
                    self.assertFalse(any(any("JUMP" in f.name for f in q.input_data)
                                         for q in packets))
