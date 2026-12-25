"""One signed dry route produces typed inputs, not evidence of an effect."""

import asyncio
from hashlib import sha256
from math import hypot
from struct import pack
from unittest import IsolatedAsyncioTestCase

from bedrock_protocol import nbt

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import DryFrame, NoDryMotion, compile_dry_resume, forward_tail
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from endpilot._navigation_sections import SectionQuery, UnusableSectionReply
from endpilot._navigation_terrain import standing_box
from endpilot.block_data import _lookup_state_ids
from endpilot.compression import PacketConnection
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.navigation import FootGoal, NearXZGoal, NavigationPlanFailure, XZGoal
from endpilot.protocol import Protocol, read_batch

_AIR=3690217760
_STONE=_lookup_state_ids("minecraft:stone", {})[1]


def assert_navigation_input_tape(test, protocol, packets, expected):
    """Require current input metadata and compare the rest to the original tape."""
    b = protocol.binding
    digest = sha256()
    for packet in packets:
        test.assertEqual(
            (packet.input_mode, packet.new_interaction_model),
            (b.InputMode.TOUCH, b.NewInteractionModel.TOUCH),
        )
        # PR #36 intentionally changed just these two fields on movement frames.
        # Normalize a decoded copy, not the packet recorded by the wire fixture.
        encoded = protocol.encode(packet)
        normalized = protocol.decode(encoded)
        test.assertEqual(protocol.encode(normalized), encoded)
        normalized.input_mode = b.InputMode.MOUSE
        normalized.new_interaction_model = b.NewInteractionModel.CROSSHAIR
        digest.update(protocol.encode(normalized).body)
    test.assertEqual(digest.hexdigest(), expected)


def signed_varint(value):
    value=value if value<2**31 else value-2**32
    value=(value<<1)^(value>>31)
    result=[]
    while value>=128:
        result.append((value&127)|128)
        value>>=7
    return bytes(result+[value])


def dry_reply(protocol, plan, *, missing_floor=None, obstacle=None, actor=None,
              floor_holes=frozenset(), extra_obstacles=frozenset(), material=None,
              solid_runtime=None):
    b=protocol.binding
    stone=_lookup_state_ids("minecraft:stone",{})[1] if solid_runtime is None else solid_runtime
    palette=(_AIR,stone) if material is None else (_AIR,stone,material[1])
    bits=1 if material is None else 2
    slots=32//bits
    nwords=4096//slots
    entries=[]
    for key,offset in zip(plan.query.keys,plan.query.packet(protocol).sub_chunk_pos_offsets,strict=True):
        words=[0]*nwords
        for j in range(4096):
            pos=((key[0]<<4)+(j>>8),(key[1]<<4)+(j&15),(key[2]<<4)+((j>>4)&15))
            if material is not None and pos==material[0]:
                index=2
            else:
                index=int((pos[1]==plan.start[1]-1 and pos!=missing_floor and pos not in floor_holes)
                          or pos==obstacle or pos in extra_obstacles)
            words[j//slots] |= index << ((j%slots)*bits)
        data=bytes((9,1,key[1]&255,bits*2+1))+pack(f'<{nwords}I',*words)
        data+=signed_varint(len(palette))+b"".join(map(signed_varint,palette))
        if actor is not None and tuple(v>>4 for v in actor)==key:
            packet=b.BlockActorDataPacket(pos=b.BlockPos(x=0,y=0,z=0),data=nbt.CompoundTag({
                "id":nbt.StringTag("FlowerPot"),
                **{axis:nbt.IntTag(value) for axis,value in zip("xyz",actor,strict=True)},
            }))
            data+=b.encode(packet)[3:]
        entries.append(b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=offset,result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
            serialized_sub_chunk=data))
    return b.SubChunkPacket(center_pos=plan.query.packet(protocol).center_pos,
                            sub_chunk_data=list(reversed(entries)))


def sand_reply(protocol, plan, *, unsupported=None, plants=None, wet=None, actor=None, depth=5):
    """A signed sand chain, optionally with actual plant/secondary rows."""
    b = protocol.binding
    plants = plants or {}
    palette = (_AIR, 138639715, 2754680827, 2150698529)
    palette += tuple(sorted(set(plants.values()) - set(palette)))
    indices = {pos: palette.index(value) for pos, value in plants.items()}
    bits = (len(palette) - 1).bit_length()
    slots = 32 // bits
    word_count = (4096 + slots - 1) // slots
    entries = []
    top = plan.start[1] - 1
    bottom = top - depth
    for key, offset in zip(plan.query.keys, plan.query.packet(protocol).sub_chunk_pos_offsets, strict=True):
        words = [0] * word_count
        for j in range(4096):
            x = (key[0] << 4) + (j >> 8)
            y = (key[1] << 4) + (j & 15)
            z = (key[2] << 4) + ((j >> 4) & 15)
            value = indices.get((x, y, z), 1 if bottom < y <= top else 2 if y == bottom else 0)
            if (x, y, z) == unsupported:
                value = 0
            words[j // slots] |= value << ((j % slots) * bits)
        has_water = wet is not None and tuple(v >> 4 for v in wet) == key
        data = bytes((9, 2 if has_water else 1, key[1] & 255, bits * 2 + 1))
        data += pack(f"<{word_count}I", *words)
        data += signed_varint(len(palette)) + b"".join(map(signed_varint, palette))
        if has_water:
            water = _lookup_state_ids("minecraft:water", {"liquid_depth": 0})[1]
            words = [0] * 128
            j = ((wet[0] & 15) << 8) | ((wet[2] & 15) << 4) | (wet[1] & 15)
            words[j >> 5] |= 1 << (j & 31)
            data += bytes((3,)) + pack("<128I", *words)
            data += signed_varint(2) + signed_varint(_AIR) + signed_varint(water)
        if actor is not None and tuple(v >> 4 for v in actor) == key:
            packet = b.BlockActorDataPacket(pos=b.BlockPos(x=0, y=0, z=0), data=nbt.CompoundTag({
                "id": nbt.StringTag("FlowerPot"),
                **{axis: nbt.IntTag(v) for axis, v in zip("xyz", actor, strict=True)},
            }))
            data += b.encode(packet)[3:]
        entries.append(b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=offset, result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
            serialized_sub_chunk=data))
    return b.SubChunkPacket(center_pos=plan.query.packet(protocol).center_pos, sub_chunk_data=entries)


class DryNavigationContracts(IsolatedAsyncioTestCase):
    def setUp(self):
        self.protocol=Protocol(2225)
        self.plan=DryActionPlan.from_opening((-2.5,85.62001037597656,-2.5),(0.,0.),XZGoal((1,-1)))

    async def test_signed_route_and_typed_owned_writer(self):
        p=self.protocol
        b=p.binding
        request=self.plan.query.packet(p)
        self.assertEqual((request.center_pos.x,request.center_pos.y,request.center_pos.z),(-1,5,-1))
        self.assertEqual(tuple((q.x,q.y,q.z) for q in request.sub_chunk_pos_offsets),
                         ((0,0,0),(0,0,1),(1,0,0),(1,0,1)))
        reply=p.encode(dry_reply(p,self.plan))
        route,frames=self.plan.compile(p,reply)
        self.assertEqual(route.cells[0],self.plan.start)
        self.assertEqual(route.cells[-1],self.plan.target)
        self.assertEqual(len(route.spans),2)
        self.assertEqual(len(frames),40)
        self.assertTrue(all(frame.position==self.plan.ready and not frame.effort for frame in frames[:4]))
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        self.assertLess(hypot(frames[-1].position[0]-1.5,frames[-1].position[2]+.5),.12)
        packets=[frame.packet(p,tick) for tick,frame in enumerate(frames,1)]
        self.assertTrue(all(type(packet) is b.PlayerAuthInputPacket for packet in packets))

        # This is only the existing typed ownership gate, not a new live driver.
        class Link:
            def __init__(self):
                self.sent=[]
            async def send(self,data):
                self.sent.extend(read_batch(data))

        link=Link()
        connection=PacketConnection(link,p,b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        owner=connection._claim_player_input()
        with self.assertRaises(PermissionError):
            await connection.send(packets[0])
        with self.assertRaises(PermissionError):
            await connection.send(p.encode(packets[0]),_input_owner=owner)
        self.assertEqual(link.sent,[])
        await connection.send(request)
        for packet in packets:
            await connection.send(packet,_input_owner=owner)
        self.assertEqual(link.sent,[p.encode(request),*map(p.encode,packets)])
        connection._revoke_player_input(owner)
        with self.assertRaises(PermissionError):
            await connection.send(packets[-1],_input_owner=owner)

    def test_dry_plant_singletons_are_exterior_only(self):
        from endpilot._navigation_terrain import fit_roles, standing_box, TerrainFit
        from endpilot.block_data import vanilla_block_state

        roles = standing_box((1, 64, 1), (1, 64, 2))
        air = _lookup_state_ids("minecraft:air", {})[1]
        stone = _lookup_state_ids("minecraft:stone", {})[1]
        water = _lookup_state_ids("minecraft:water", {"liquid_depth": 0})[1]
        dry = {pos: (stone if pos in roles.support else air, None) for pos in roles.owners}
        halo = (0, 64, 1)
        body = (1, 64, 1)
        support = (1, 63, 1)
        self.assertIn(halo, roles.owners - roles.body - roles.support)
        self.assertEqual(fit_roles(roles, dry), TerrainFit.CLEAR)
        for name, runtime_id in (("brown_mushroom", 1548623150),
                                 ("deadbush", 4209375573),
                                 ("short_dry_grass", 1208577191),
                                 ("tall_dry_grass", 935230755)):
            with self.subTest(name=name):
                self.assertEqual(_lookup_state_ids("minecraft:" + name, {})[1], runtime_id)
                state = vanilla_block_state(runtime_id, hashed=True)
                self.assertTrue(state.dry_owner_contained)
                self.assertFalse(state.is_air)
                self.assertIsNone(state.collision_boxes)
                self.assertIsNone(state.dry_collision_boxes)
                for extra in (None, air):
                    self.assertEqual(fit_roles(roles, dry | {halo: (runtime_id, extra)}),
                                     TerrainFit.CLEAR)
                    for pos in (body, support):
                        self.assertEqual(fit_roles(roles, dry | {pos: (runtime_id, extra)}),
                                         TerrainFit.UNKNOWN)
                self.assertEqual(fit_roles(roles, dry | {halo: (runtime_id, water)}),
                                 TerrainFit.UNKNOWN)
                self.assertEqual(fit_roles(roles, {p: row for p, row in dry.items() if p != halo}),
                                 TerrainFit.UNKNOWN)

        red = _lookup_state_ids("minecraft:red_mushroom", {})[1]
        self.assertEqual(red, 2302531115)
        self.assertFalse(vanilla_block_state(red, hashed=True).dry_owner_contained)
        self.assertEqual(fit_roles(roles, dry | {halo: (red, None)}), TerrainFit.UNKNOWN)

    def test_short_dry_grass_proof_is_only_for_dry_same_height_feet(self):
        self._assert_grass_feet_boundary("short_dry_grass", (17496, 1208577191))

    def test_tall_dry_grass_proof_is_only_for_dry_same_height_feet(self):
        self._assert_grass_feet_boundary("tall_dry_grass", (13226, 935230755))

    def _assert_grass_feet_boundary(self, name, expected):
        from endpilot._navigation_terrain import (fit_drop, fit_rise, fit_roles, fit_standing,
                                                  dry_grass_feet_owners, standing_box, TerrainFit)
        from endpilot.block_data import vanilla_block_state
        a, b = (0, 64, 0), (0, 64, 2)
        roles = standing_box(a, b)
        air = _lookup_state_ids("minecraft:air", {})[1]
        floor = _lookup_state_ids("minecraft:stone", {})[1]
        water = _lookup_state_ids("minecraft:water", {"liquid_depth": 0})[1]
        pair = _lookup_state_ids("minecraft:" + name, {})
        self.assertEqual(pair, expected)
        short = pair[1]
        state = vanilla_block_state(short, hashed=True)
        self.assertEqual(state.dry_feet_collision_boxes, ())
        self.assertIsNone(state.dry_collision_boxes)
        dry = {p: (floor if p in roles.support else air, None) for p in roles.owners}
        feet = (0, 64, 1)
        good = dry | {feet: (short, None)}
        scoped = dry_grass_feet_owners(good)
        self.assertEqual(scoped, {feet})
        self.assertEqual(fit_standing(a, b, good, _grass_feet=scoped), TerrainFit.CLEAR)
        self.assertEqual(fit_standing(a, b, good), TerrainFit.UNKNOWN)
        self.assertEqual(fit_roles(roles, good), TerrainFit.UNKNOWN)
        self.assertEqual(fit_standing(a, b, good, sand_registered=roles.owners,
                                      _grass_feet=scoped), TerrainFit.UNKNOWN)
        explicit = dry | {feet: (short, air)}
        self.assertEqual(dry_grass_feet_owners(explicit), scoped)
        self.assertIs(fit_standing(a, b, explicit, _grass_feet=scoped), TerrainFit.CLEAR)
        self.assertEqual(explicit[feet], (short, air))
        for rows in (
            dry | {(0, 65, 1): (short, None)},
            dry | {(0, 63, 1): (short, None)},
            dry | {feet: (short, water)},
            dry | {feet: (short, floor)},
            good | {(-1, 63, 1): (water, None)},
            {p: row for p, row in good.items() if p != (-1, 63, 1)},
            good | {(0, 64, 2): (935230755 if short == 1208577191 else 1208577191, None)},
            dry | {feet: (0, None)},
            dry | {feet: (_lookup_state_ids("minecraft:deadbush", {})[1], None)},
        ):
            with self.subTest(short=dry_grass_feet_owners(rows)):
                self.assertEqual(fit_standing(a, b, rows, _grass_feet=dry_grass_feet_owners(rows)),
                                 TerrainFit.UNKNOWN)
        from endpilot._navigation_terrain import rise_envelope, drop_phases
        up = (0, 65, 1)
        roles = rise_envelope(a, up)
        clear = {p: (floor if p in roles.support else air, None) for p in roles.owners}
        self.assertEqual(fit_rise(a, up, clear), TerrainFit.CLEAR)
        for contact in ((0, 64, 0), up, (0, 66, 1)):
            self.assertEqual(fit_rise(a, up, clear | {contact: (short, None)}), TerrainFit.UNKNOWN)
        land, stop = (0, 63, 1), (0, 63, 2)
        phases = drop_phases(a, land, stop)
        supports = frozenset().union(*(p.support for p in phases))
        owners = frozenset().union(*(p.owners for p in phases))
        clear = {p: (floor if p in supports else air, None) for p in owners}
        self.assertEqual(fit_drop(a, land, stop, clear), TerrainFit.CLEAR)
        for contact in (a, land, stop, (0, 64, 1)):
            self.assertEqual(fit_drop(a, land, stop, clear | {contact: (short, None)}), TerrainFit.UNKNOWN)

    def test_short_dry_feet_compiles_same_tape_and_never_uses_dirty_owner(self):
        self._assert_grass_dry_feet_compiles_same_tape_and_never_uses_dirty_owner(1208577191)

    def test_tall_dry_feet_compiles_same_tape_and_never_uses_dirty_owner(self):
        self._assert_grass_dry_feet_compiles_same_tape_and_never_uses_dirty_owner(935230755)

    def _assert_grass_dry_feet_compiles_same_tape_and_never_uses_dirty_owner(self, short):
        p = self.protocol
        plan = DryActionPlan.from_opening((.5,65.62001037597656,.5), (0.,0.), XZGoal((0,3)))
        feet = (0,64,2)
        air_reply = p.encode(dry_reply(p,plan))
        short_reply = p.encode(dry_reply(p,plan,material=(feet,short)))
        old = plan.compile(p,air_reply,max_frames=24)
        self.assertEqual(plan.compile(p,short_reply,max_frames=24),old)
        route, frames = old
        self.assertEqual(len(frames),24)
        self.assertIn(feet, (plan.base_owners or plan.ordinary_owners) | plan.single_dependencies(route))
        for dirty in (feet, (1,64,2)):
            with self.subTest(dirty=dirty), self.assertRaises(NoDryRoute):
                plan.compile(p,short_reply,max_frames=24,dirty=frozenset((dirty,)))

    def test_flat_reverse_keeps_original_opening_and_refuses_short_feet_mix(self):
        self._assert_reverse_refuses_grass_feet(1208577191)

    def test_flat_reverse_keeps_original_opening_and_refuses_tall_feet_mix(self):
        self._assert_reverse_refuses_grass_feet(935230755)

    def _assert_reverse_refuses_grass_feet(self, short):
        from endpilot._navigation_plan import dry_route_candidates
        p = self.protocol
        plan = DryActionPlan.from_opening((3.5,85.62001037597656,3.5), (0.,0.), XZGoal((3,0)))
        clear = p.encode(dry_reply(p,plan))
        feet = (plan.start[0],plan.start[1],plan.start[2]-1)
        reply = p.encode(dry_reply(p,plan,material=(feet,short)))
        with self.assertRaises(NoDryRoute):
            plan.compile(p,clear)
        route, frames = plan.compile(p,clear,allow_flat_reverse=True)
        self.assertEqual(route.cells[1],feet)
        self.assertEqual(len(frames),24)
        with self.assertRaises(NoDryRoute):
            plan.compile(p,reply,allow_flat_reverse=True)
        # Also enforce the boundary at the planner even if a future caller
        # accidentally passes both independent opts.
        base = SectionQuery(plan.base_owners or plan.ordinary_owners)
        rows = base.decode(p, reply)
        with self.assertRaises(NoDryRoute):
            next(dry_route_candidates(rows,plan.start,plan.target,plan.bounds,excluded_heading=(0,0,-1),
                                      flat_reverse_only=True,allow_grass_feet=True))

    def test_short_dry_feet_opt_in_has_no_vertical_search_grant(self):
        self._assert_grass_dry_feet_opt_in_has_no_vertical_search_grant(1208577191)

    def test_tall_dry_feet_opt_in_has_no_vertical_search_grant(self):
        self._assert_grass_dry_feet_opt_in_has_no_vertical_search_grant(935230755)

    def _assert_grass_dry_feet_opt_in_has_no_vertical_search_grant(self, short):
        from endpilot._navigation_plan import dry_route_candidates
        from endpilot._navigation_terrain import standing_box
        a, b = (0, 64, 0), (0, 64, 3)
        roles = standing_box(a, b)
        floor = _lookup_state_ids("minecraft:grass_block", {})[1]
        rows = {p: (floor if p in roles.support else _AIR, None) for p in roles.owners}
        rows[b] = (short, None)
        bounds = (0, 0, 0, 3)
        excluded = (0, 0, -1)
        route = next(dry_route_candidates(rows, a, b, bounds, excluded_heading=excluded,
                                          allow_grass_feet=True))
        self.assertEqual(route.cells, tuple((0, 64, z) for z in range(4)))
        for opts in ({}, {"allow_grass_feet": True, "height_bounds": (63, 65)},
                     {"allow_grass_feet": True, "sand_registered": roles.owners}):
            with self.subTest(opts=opts), self.assertRaises(NoDryRoute):
                next(dry_route_candidates(rows, a, b, bounds, excluded_heading=excluded, **opts))

    def test_partial_foreign_or_unknown_geometry_cannot_compile(self):
        p=self.protocol
        reply=dry_reply(p,self.plan)
        entries=reply.sub_chunk_data
        for bad in (entries[:-1],entries[:-1]+entries[:1]):
            reply.sub_chunk_data=bad
            with self.assertRaises(UnusableSectionReply):
                self.plan.compile(p,p.encode(reply))
        goal=self.plan.target
        floor=(goal[0],goal[1]-1,goal[2])
        # A single full cube at the nominal target can itself support a
        # higher XZ endpoint. A three-cell column blocks all admitted heights.
        raised = p.encode(dry_reply(p,self.plan,obstacle=goal))
        route, _ = self.plan.compile(p,raised)
        self.assertEqual(route.cells[-1], (goal[0], goal[1] + 1, goal[2]))
        wall = frozenset((goal[0], goal[1] + h, goal[2]) for h in range(3))
        for changes in ({"missing_floor":floor},{"extra_obstacles":wall},{"actor":goal}):
            with self.subTest(changes=changes), self.assertRaises(NoDryRoute):
                self.plan.compile(p,p.encode(dry_reply(p,self.plan,**changes)))

        with self.assertRaises(NoDryMotion):
            self.plan.compile(p,p.encode(dry_reply(p,self.plan)),max_frames=5)
        with self.assertRaises(NoDryRoute):
            DryActionPlan.from_opening((-2.4,85.62,-2.5),(0.,0.),XZGoal((1,-1)))


class _VirtualInputClock:
    """Deterministic current-slot clock; only action time is virtualized."""

    def __init__(self, *, first_wake_late_ns=0):
        self.now_ns = 0
        self.tick = 0
        self.deadline_ns = 0
        self.first_wake_late_ns = first_wake_late_ns
        self.on_sleep = None
        self.closed = False

    def now(self):
        return self.now_ns

    def get_tick(self):
        if self.closed:
            raise ConnectionError("virtual clock closed")
        return self.tick

    def stop(self, failure=None):
        self.closed = True

    def advance(self, nanoseconds, *, publish=True):
        self.now_ns += nanoseconds
        if publish:
            self.tick = self.now_ns // TICK_PERIOD_NS
            self.deadline_ns = self.tick * TICK_PERIOD_NS

    async def wait_until_tick(self, target):
        if self.tick < target:
            late = self.first_wake_late_ns if target == 1 else 0
            self.advance(max(0, target * TICK_PERIOD_NS + late - self.now_ns))
        await asyncio.sleep(0)
        return self.tick

    async def sleep(self, seconds):
        if self.on_sleep is not None:
            await self.on_sleep()
        self.advance(round(seconds * 1_000_000_000))
        await asyncio.sleep(0)


class OwnedDrySessionContracts(IsolatedAsyncioTestCase):
    async def make_bot(self, *, replay=False, version="1.26.65", ready=True, stock=True,
                       startup_fault=None, expect_reader_error=False, unit_route=None, staged_goal=None, xz_height=False,
                       dynamic_goal=None, dynamic_columns=None, unit_columns=None, opening_ready=None,
                       place_registry=False, near_goal=None, public_experimental=False, ticker_release=None):
        import asyncio
        from contextlib import nullcontext
        from unittest.mock import patch

        from endpilot import Bot
        from endpilot.protocol import write_batch

        bot = Bot("DryRoute", protocol=2225)
        async def close_bot():
            if ticker_release is not None:
                ticker_release.set()
            if expect_reader_error:
                with self.assertRaisesRegex(ConnectionError, "PLAY reader ended"):
                    await bot.close()
            else:
                await bot.close()

        self.addAsyncCleanup(close_bot)
        p = bot.protocol
        b = p.binding
        if unit_route is None:
            start = (3.5, 85.62001037597656, 3.5) if opening_ready is None else opening_ready
            goal = near_goal if near_goal is not None else XZGoal(
                dynamic_goal if dynamic_goal is not None else
                staged_goal if staged_goal is not None else (3, 6))
            if dynamic_goal is None:
                plan = DryActionPlan.from_opening(start, (0., 0.), goal)
                response = dry_reply(p, plan)
            else:
                plan = response = None
        else:
            from test_navigation_unit_height import _terrain_reply

            x, y, z = unit_route[0]
            start = (x + .5, y + 1.62001037597656, z + .5)
            goal = XZGoal(unit_route[-1][::2]) if xz_height else FootGoal(unit_route[-1])
            plan = DryActionPlan.from_opening(start, (0., 0.), goal)
            solids = ({(a, yy, c) for a, y, c in unit_route for yy in range(min(q[1] for q in unit_route) - 1, y)}
                      if xz_height else {(a, b - 1, c) for a, b, c in unit_route})
            response = _terrain_reply(p, plan, solids)

        class Wire:
            def __init__(self):
                self.incoming = asyncio.Queue()
                self.sent = []
                self.sent_raw = []
                self.on_send = None
                self.closes = 0

            def emit(self, *packets):
                self.incoming.put_nowait(write_batch(map(p.encode, packets)))

            def emit_raw(self, *raw):
                self.incoming.put_nowait(write_batch(raw))

            async def recv(self):
                message = await self.incoming.get()
                if isinstance(message, Exception):
                    raise message
                return message

            async def send(self, data):
                for raw in read_batch(data):
                    self.sent_raw.append(raw)
                    packet = p.decode(raw)
                    self.sent.append(packet)
                    if self.on_send is not None:
                        await self.on_send(packet)

            async def close(self):
                self.closes += 1

        wire = Wire()
        wire.emit(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        collision = sum(1 << int(flag) for flag in
                        (b.ActorFlags.HAS_COLLISION, b.ActorFlags.HAS_GRAVITY))
        abilities = sum(1 << int(flag) for flag in
                        (b.AbilitiesIndex.FLYING, b.AbilitiesIndex.NO_CLIP, b.AbilitiesIndex.WALK_SPEED))
        startup = [
            b.StartGamePacket(runtime_id=17, entity_id=18, block_network_ids_are_hashes=True,
                              server_version=version),
            b.UpdateAttributesPacket(runtime_id=17, attribute_data=[
                b.AttributeData(name="minecraft:movement", current_value=.1, default_value=.1,
                                max_value=.5, default_max_value=.5)]),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                target_player=18, layers=[b.SerializedAbilitiesData.SerializedLayer(
                    abilities_set=abilities, ability_values=0, walk_speed=.1)])),
            b.SetActorDataPacket(id=17, packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=collision)),
                b.DataItemEntry(id=26, payload=b.DataItemBytePayload(value=0)),
                b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=0)),
                b.DataItemEntry(id=130, payload=b.DataItemVec3Payload(value=b.Vec3(x=.6, y=1.8))),
            ])),
            b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=3, y=84, z=3), radius=32),
            b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), client_request_sub_chunk_limit=10),
        ]
        if staged_goal is not None or dynamic_goal is not None:
            radius = int(max(abs(start[0] - goal.position[0]), abs(start[2] - goal.position[1]))) + 32
            columns = (dynamic_columns if dynamic_goal is not None else
                       sorted({(x, z) for stage in plan.read_stages for x, _, z in stage.query.keys}))
            startup[-2:] = [
                b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=int(start[0]), y=84,
                                                                          z=int(start[2])), radius=radius),
                *(b.LevelChunkPacket(pos=b.ChunkPos(x=x, z=z), client_request_sub_chunk_limit=10)
                  for x, z in columns),
            ]
        if unit_columns is not None:
            startup[-2:] = [
                b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(
                    x=plan.start[0], y=plan.start[1], z=plan.start[2]), radius=96),
                *(b.LevelChunkPacket(pos=b.ChunkPos(x=x, z=z), client_request_sub_chunk_limit=20)
                  for x, z in unit_columns),
            ]
        if place_registry:
            startup.append(b.ItemRegistryPacket(items=[b.ItemData(id=1, name="minecraft:stone")]))
        if startup_fault == "dead":
            startup.append(b.SetHealthPacket(health=0))
        elif startup_fault == "creative":
            startup.append(b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE))
        if replay:
            startup.append(response)
        if ready:
            startup.append(b.RespawnPacket(runtime_id=17, state=b.PlayerRespawnState.READY_TO_SPAWN,
                                           pos=b.Vec3(x=start[0], y=start[1], z=start[2])))
        startup.append(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        wire.emit(*startup)
        # Synthetic StartGame has no real vanilla block declarations. Stub
        # only the static classifier; the actual JOIN, original READY,
        # gameplay packets, reader, typed writer and clock remain real.
        # A test may choose which legitimate consumer sees the final report
        # first. Only defer the actual ordinary ticker; never replace input
        # authorization, the PLAY reader or the ticker's implementation.
        ticker_gate = nullcontext()
        if ticker_release is not None:
            from endpilot.movement import Movement
            run_inputs = Movement._run_inputs

            async def gated_inputs(movement, reader):
                await ticker_release.wait()
                await run_inputs(movement, reader)

            ticker_gate = patch.object(Movement, "_run_inputs", new=gated_inputs)
        with patch("endpilot.login.matches_vanilla_palette", return_value=stock), ticker_gate:
            await bot.join_transport(wire, server_address="127.0.0.1:19132", timeout=2,
                                     retain_initial_chunks=replay, **({"experimental_dry_navigation":True} if public_experimental
                                        else {"_owned_dry_navigation":True}))
        return bot, wire, plan, response, goal

    async def test_navigation_start_is_unused_original_model_not_position_observation(self):
        from endpilot import NavigationStart

        bot, wire, plan, _, _ = await self.make_bot()
        before = len(wire.sent)
        self.assertEqual(bot.navigation_start, NavigationStart(plan.start))
        self.assertEqual(len(wire.sent), before)
        self.assertIsNone(bot.position)
        self.assertIsNone(bot.position_observation)
        with self.assertRaises(PermissionError):
            _ = bot.movement_state
        await bot.close()

        for options in ({"ready": False}, {"stock": False},
                        {"dynamic_goal": (5, 35), "dynamic_columns": ((0, 0),),
                         "opening_ready": (3.25, 85.62001037597656, 3.5)}):
            with self.subTest(options=options):
                bot, wire, _, _, _ = await self.make_bot(**options)
                before = len(wire.sent)
                self.assertIsNone(bot.navigation_start)
                self.assertEqual(len(wire.sent), before)
                await bot.close()

    async def test_selected_bot_uses_original_play_reply_and_single_owner(self):
        import asyncio

        from endpilot.protocol import RawPacket

        bot, wire, plan, response, goal = await self.make_bot(replay=True)
        p = bot.protocol
        b = p.binding
        request_seen = asyncio.Event()
        seen = []

        def observe(raw):
            if raw.packet_id == b.SubChunkPacket.ID:
                seen.append((bot.packets._original_ingress(raw),
                             bot.packets._original_ingress(RawPacket(raw.header, bytes(raw.body)))))

        bot.packets.subscribe_raw(observe)
        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                request_seen.set()

        wire.on_send = on_send
        # Public typed/raw input and other terrain sends cannot use this lane.
        with self.assertRaises(PermissionError):
            await bot.packets.send(b.PlayerAuthInputPacket())
        with self.assertRaises(PermissionError):
            await bot.packets.send(plan.query.packet(p), _before_send=lambda: self.fail("foreign callback"))
        task = asyncio.create_task(bot.navigate(goal, timeout=4))
        self.addAsyncCleanup(self.cancel_task, task)
        await asyncio.wait_for(request_seen.wait(), 1)
        await asyncio.sleep(.07)
        self.assertEqual([packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket], [])
        wire.emit(response)
        result = await asyncio.wait_for(task, 4)
        inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        self.assertEqual((result.status, result.reason, result.frames, result.stand_position),
                         ("unknown", "effect_unobserved", 24, None))
        self.assertEqual([packet.client_tick for packet in inputs], list(range(1, 25)))
        self.assertEqual(len([packet for packet in wire.sent if type(packet) is b.SubChunkRequestPacket]), 1)
        self.assertTrue(all(not packet.move.y for packet in inputs[:4]))
        self.assertEqual((inputs[-1].move.y, inputs[-1].pos_delta.x, inputs[-1].pos_delta.z), (0., 0., 0.))
        self.assertIsNone(bot.position)
        self.assertIsNone(bot.position_observation)
        self.assertIsNone(bot.navigation_start)
        self.assertIsNotNone(bot._movement)
        self.assertIs(bot._owned_dry_session.reader, bot.packets._reader_task)
        self.assertTrue(seen and any(epoch is not None for epoch, _ in seen))
        self.assertTrue(all(copied is None for _, copied in seen))
        with self.assertRaises(PermissionError):
            await bot.use_item_on((3, 84, 6))
        self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
        self.assertIs(bot.packets._input_owner, bot._movement._input_owner)

    async def test_near_goal_uses_one_existing_cut_and_unobserved_result(self):
        goal = NearXZGoal((3, 6), 1)
        bot, wire, plan, _, _ = await self.make_bot(near_goal=goal)
        b = bot.protocol.binding
        response = dry_reply(bot.protocol, plan, obstacle=plan.target)
        route, frames = plan.compile(bot.protocol, bot.protocol.encode(response))
        self.assertEqual(route.cells[-1], (3, 84, 5))
        self.assertEqual(plan.read_stages[0].required_owners, standing_box(plan.start, plan.target).owners)
        self.assertEqual(bot.protocol.encode(SectionQuery(plan.read_stages[0].required_owners).packet(bot.protocol)),
                         bot.protocol.encode(plan.query.packet(bot.protocol)))

        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)

        wire.on_send = on_send
        result = await bot.navigate(goal, timeout=4)
        self.assertEqual((result.status, result.reason, result.frames, result.stand_position),
                         ("unknown", "effect_unobserved", len(frames), None))
        self.assertEqual(sum(type(packet) is b.SubChunkRequestPacket for packet in wire.sent), 1)
        self.assertEqual(sum(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent), len(frames))
        self.assertIsNone(bot.position_observation)

    async def test_local_near_rise_requires_registered_current_headroom(self):
        from unittest.mock import patch

        from test_navigation_unit_height import _terrain_reply

        goal = NearXZGoal((6, 8), 0)
        for fault in (None, "missing", "dirty", "signed_boundary"):
            with self.subTest(fault=fault):
                y = 77 if fault == "signed_boundary" else 75
                opening = (5.5, y + 1.62001037597656, 6.5)
                bot, wire, plan, _, _ = await self.make_bot(near_goal=goal, opening_ready=opening)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                cells = ((5, y, 6), (5, y, 7), (5, y + 1, 8), (6, y + 1, 8))
                peak = (5, y + 3, 7)
                floors = {(x, height - 1, z) for x, height, z in cells}
                response = _terrain_reply(p, plan, floors, actor=peak if fault == "missing" else None)
                base = plan.read_stages[0].base_query
                self.assertEqual(p.encode(plan.query.packet(p)), p.encode(base.packet(p)))
                self.assertNotIn(peak, base.owners)
                self.assertEqual(peak in plan.ordinary_owners, fault != "signed_boundary")

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=peak[0], y=peak[1], z=peak[2])))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(peak, driver._watched_owners)

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                reads = [packet for packet in wire.sent if type(packet) is b.SubChunkRequestPacket]
                inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual(len(reads), 1)
                self.assertEqual((result.status, result.stand_position), ("unknown", None))
                if fault is None:
                    exact = DryActionPlan.from_opening(opening, (0., 0.), FootGoal(cells[-1]))
                    _, expected = exact.compile(p, p.encode(response))
                    self.assertEqual((result.reason, result.frames), ("effect_unobserved", len(expected)))
                    self.assertEqual([p.encode(packet) for packet in inputs],
                                     [p.encode(frame.packet(p, tick)) for tick, frame in enumerate(expected, 1)])
                else:
                    self.assertEqual((result.reason, result.frames, inputs), ("geometry_unproven", 0, []))
                await bot.close()

    async def test_grounded_side_sand_keeps_motion_and_watches_chain(self):
        from unittest.mock import patch

        goal=NearXZGoal((5,8),1)
        opening=(5.5,68.62001037597656,5.5)
        side,cap=(6,67,6),(6,65,6)
        for changed in (False,True):
            with self.subTest(changed=changed):
                bot,wire,plan,_,_=await self.make_bot(near_goal=goal,opening_ready=opening)
                driver=bot._owned_dry_session
                p,b=bot.protocol,bot.protocol.binding
                _,control=plan.compile(p,p.encode(sand_reply(p,plan,depth=1)))
                response=sand_reply(p,plan,depth=1,plants={side:138639715})
                route,frames=plan.compile(p,p.encode(response))
                self.assertEqual(frames,control)
                self.assertTrue({side,cap} <= route.sand_dependencies)
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)

                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue({side,cap} <= driver._watched_owners)
                        if changed and packet.client_tick==1:
                            x,y,z=cap
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=_AIR))
                            await observed.wait()
                wire.on_send=send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,timeout=5)
                self.assertEqual((result.frames,result.reason),
                    (1,"terrain_cell_changed") if changed else (len(frames),"effect_unobserved"))
                self.assertIsNone(result.stand_position)
                await bot.close()

    async def test_near_goal_reuses_registered_sand_and_watches_actual_backing(self):
        from dataclasses import replace
        from unittest.mock import patch

        goal = NearXZGoal((5, 8), 1)
        opening = (5.5, 68.62001037597656, 5.5)
        deep = (5, 65, 6)
        for fault in (None, "missing", "wet", "wrong", "dirty", "changed"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, _ = await self.make_bot(near_goal=goal, opening_ready=opening)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                ordinary = plan.read_stages[0].base_query
                old = replace(plan, query=ordinary, sand_extra=None, base_owners=None, height_bounds=None)
                self.assertIn(deep, plan.query.owners - ordinary.owners)
                self.assertNotIn(deep, plan.read_stages[0].required_owners)
                self.assertEqual(p.encode(ordinary.packet(p)), p.encode(plan.query.packet(p)))
                raw = p.encode(sand_reply(p, plan, depth=1))
                with self.assertRaises(NoDryRoute):
                    old.compile(p, raw)
                route, frames = plan.compile(p, raw)
                exact = DryActionPlan.from_opening(opening, (0., 0.), XZGoal(goal.position))
                self.assertEqual((route, frames), exact.compile(p, raw))
                self.assertEqual(len(frames), 24)
                self.assertTrue(goal._contains_column(route.cells[-1][::2]))
                self.assertIn(deep, plan.single_dependencies(route))
                self.assertEqual(len(route.sand_dependencies), 36)
                flat = p.encode(dry_reply(p, plan))
                self.assertEqual(plan.compile(p, flat), old.compile(p, flat))
                self.assertEqual(plan.compile(p, flat, dirty=frozenset({deep})), old.compile(p, flat))
                response = sand_reply(p, plan, depth=1, actor=deep if fault == "missing" else None,
                                      wet=deep if fault == "wet" else None,
                                      plants={deep: _STONE} if fault == "wrong" else None)
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertIn(deep, driver._registered_owners)
                        self.assertNotIn(deep, driver._watched_owners)
                        if fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=65, z=6)), response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                        if fault == "changed" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=65, z=6)))
                            await observed.wait()

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                expected = 24 if fault is None else 1 if fault == "changed" else 0
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", expected, None))
                if fault is None:
                    self.assertEqual(result.reason, "effect_unobserved")
                elif fault == "changed":
                    self.assertEqual(result.reason, "terrain_cell_changed")
                requests = [p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual(requests, [p.encode(ordinary.packet(p))])
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(frames[:expected], 1)])
                await bot.close()

        # Lower sandstone belongs to a different signed group, not an
        # implicit permission to issue an extra observation.
        cross = DryActionPlan.from_opening((5.5, 66.62001037597656, 5.5), (0., 0.), goal)
        self.assertEqual(cross.query.keys, ((0, 4, 0),))
        self.assertFalse(cross.sand_extra)
        with self.assertRaises(NoDryRoute):
            cross.compile(p, p.encode(sand_reply(p, cross, depth=1)))

    async def test_local_near_gravel_halo_retains_registered_backing(self):
        from unittest.mock import patch

        goal = NearXZGoal((5, 8), 1)
        opening = (5.5, 68.62001037597656, 5.5)
        halo, base = (6, 66, 6), (6, 65, 6)
        gravel = _lookup_state_ids("minecraft:gravel", {})[1]
        for fault in (None, "stone", "missing", "wet", "wrong", "dirty", "changed"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, _ = await self.make_bot(near_goal=goal, opening_ready=opening)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                plants = {pos: _STONE for pos in plan.query.owners if pos[1] == 66}
                plants[halo] = gravel
                if fault == "stone":
                    plants[base] = _STONE
                self.assertIn(base, plan.query.owners)
                self.assertNotIn(base, plan.read_stages[0].required_owners)
                good = sand_reply(p, plan, depth=1, plants=plants)
                route, frames = plan.compile(p, p.encode(good))
                flat_route, flat_frames = plan.compile(p, p.encode(dry_reply(p, plan)))
                self.assertEqual(route.cells, flat_route.cells)
                self.assertEqual(frames, flat_frames)
                self.assertEqual(route.sand_dependencies, frozenset({halo, base}))
                if fault == "wrong":
                    plants[base] = 2186211206
                response = sand_reply(p, plan, depth=1, plants=plants, wet=base if fault == "wet" else None,
                                      actor=base if fault == "missing" else None)
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=65, z=6)), response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                        if fault == "changed" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=65, z=6)))
                            await observed.wait()

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                expected = len(frames) if fault in (None, "stone") else 1 if fault == "changed" else 0
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", expected, None))
                if fault in (None, "stone"):
                    self.assertEqual(result.reason, "effect_unobserved")
                elif fault == "changed":
                    self.assertEqual(result.reason, "terrain_cell_changed")
                self.assertEqual(sum(type(packet) is b.SubChunkRequestPacket for packet in wire.sent), 1)
                await bot.close()

    async def test_near_goal_already_in_model_region_never_reports_arrival(self):
        bot, wire, _, _, _ = await self.make_bot()
        b = bot.protocol.binding
        result = await bot.navigate(NearXZGoal((3, 4), 1))
        self.assertEqual((result.status, result.reason, result.frames, result.stand_position),
                         ("unknown", "near_goal_stance_unobserved", 0, None))
        self.assertFalse(any(type(packet) in (b.SubChunkRequestPacket, b.PlayerAuthInputPacket)
                             for packet in wire.sent))

    async def test_near_goal_no_route_and_frame_budget_never_start_movement(self):
        for ticks, missing in ((160, True), (5, False)):
            with self.subTest(ticks=ticks, missing=missing):
                goal = NearXZGoal((3, 6), 1)
                bot, wire, plan, _, _ = await self.make_bot(near_goal=goal)
                b = bot.protocol.binding
                holes = frozenset((x, plan.start[1] - 1, z) for x, z in
                                  ((3, 5), (3, 6), (2, 6), (4, 6), (3, 7)))
                response = dry_reply(bot.protocol, plan,
                                     floor_holes=holes if missing else frozenset())

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)

                wire.on_send = on_send
                result = await bot.navigate(goal, ticks=ticks, timeout=4)
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", 0, None))
                if missing:
                    self.assertEqual(result.reason, "geometry_unproven")
                else:
                    self.assertNotEqual(result.reason, "effect_unobserved")
                self.assertEqual(sum(type(packet) is b.SubChunkRequestPacket for packet in wire.sent), 1)
                self.assertFalse(any(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent))
                await bot.close()

    async def test_owned_route_then_observed_place_and_same_writer_item_input(self):
        from time import perf_counter_ns

        ticker_release = asyncio.Event()
        bot, wire, plan, response, goal = await self.make_bot(ticker_release=ticker_release)
        p, reader, owner = bot.protocol, bot.packets._reader_task, bot.packets._input_owner
        b = p.binding
        write_slot = lambda count: b.InventorySlotPacket(
            inventory_id=b.ContainerID.INVENTORY, slot=0,
            item=b.SerializedNetworkItemStackDescriptor(id=1, stack_size=count),
        )
        support, target = (4, 83, 6), (4, 84, 6)
        placed_id = _lookup_state_ids("minecraft:stone", {})[1]
        request = asyncio.Event()
        place_sent, finish_place_write = asyncio.Event(), asyncio.Event()
        entered_at = {}

        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                request.set()
            elif type(packet) is b.PlayerAuthInputPacket:
                entered_at[packet.client_tick] = perf_counter_ns()
            elif type(packet) is b.InventoryTransactionPacket:
                place_sent.set()
                await finish_place_write.wait()

        wire.on_send = on_send
        raw_click = p.encode(b.InventoryTransactionPacket())
        for active in (False, True):
            if active:
                running = asyncio.create_task(bot.navigate(goal, timeout=4))
                self.addAsyncCleanup(self.cancel_task, running)
                await asyncio.wait_for(request.wait(), 1)
            with self.assertRaisesRegex(PermissionError, "current observed pose"):
                await bot.packets.send(raw_click, _before_send=lambda: self.fail("a refused click was marked"))
            self.assertFalse(place_sent.is_set())
        wire.emit(response, b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL), write_slot(2))
        result = await asyncio.wait_for(running, 4)
        self.assertEqual((result.reason, result.frames, result.stand_position), ("effect_unobserved", 24, None))
        self.assertIsNone(bot.position)
        with self.assertRaises(PermissionError):
            await bot.use_item_on(support)
        _, frames = plan.compile(p, p.encode(response))
        tape = [raw for raw in wire.sent_raw if raw.packet_id in (
            b.SubChunkRequestPacket.ID, b.PlayerAuthInputPacket.ID)]
        self.assertEqual(tape, [p.encode(plan.query.packet(p)),
                                *(p.encode(f.packet(p, i)) for i, f in enumerate(frames, 1))])
        self.assertEqual(bot.held_item.observed_item.count, 2)
        self.assertTrue(bot._blocks.observed_block(target).is_air)
        self.assertEqual(bot._creative.game_mode, b.GameType.SURVIVAL)
        self.assertIs(bot.held_item.predicted_count, None)
        self.assertIs(bot._blocks.observed_block(support).is_air, False)

        # Grounded, exact-tick report on the original reader, not the nominal
        # terminal. An observed different coordinate supplies the use origin.
        final = next(packet for packet in reversed(wire.sent) if type(packet) is b.PlayerAuthInputPacket)
        pose = b.MovePlayerPacket(player_id=17, pos=b.Vec3(x=3.52, y=final.pos.y, z=final.pos.z),
                                  rot=b.Vec2(x=0., y=0.), on_ground=True, tick=final.client_tick)
        got_pose = asyncio.create_task(bot.packets.wait_for_packet(b.MovePlayerPacket.ID, timeout=1))
        await asyncio.sleep(0)
        wire.emit(pose)
        self.assertEqual(await got_pose, p.encode(pose))
        await asyncio.wait_for(bot.packets._wait_navigation_reader_idle(),1)
        expected_position = pose.pos.x, pose.pos.y, pose.pos.z
        report = bot.navigation_observation
        self.assertEqual(report.position, expected_position)
        self.assertEqual(report.client_tick, final.client_tick)
        self.assertEqual(bot.navigation_observation, report)
        self.assertEqual(bot.position, expected_position)
        self.assertIsNone(bot.navigation_observation)
        ticker_release.set()
        self.assertEqual(await bot.wait_for_position_sync(), expected_position)

        placement = asyncio.create_task(bot.place_block(
            support, face=1, expected_runtime_id=placed_id, timeout=2))
        self.addAsyncCleanup(self.cancel_task, placement)
        await asyncio.wait_for(place_sent.wait(), 1)
        click = next(packet for packet in reversed(wire.sent) if type(packet) is b.InventoryTransactionPacket)
        tx = click.variant_transaction
        self.assertEqual((tx.from_pos.x, tx.from_pos.y, tx.from_pos.z), expected_position)
        self.assertEqual((tx.slot, tx.item.stack_size), (0, 2))
        terrain_applied = asyncio.create_task(bot.packets.wait_for_packet(b.UpdateBlockPacket.ID, timeout=1))
        await asyncio.sleep(0)
        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=4, y=84, z=6), runtime_id=placed_id))
        await terrain_applied
        self.assertFalse(placement.done(), "world change alone is not survival placement")
        inventory_applied = asyncio.create_task(bot.packets.wait_for_packet(b.InventorySlotPacket.ID, timeout=1))
        await asyncio.sleep(0)
        wire.emit(write_slot(1))
        await inventory_applied
        self.assertFalse(placement.done(), "both receipts do not turn an in-flight write into a definite one")
        finish_place_write.set()
        placed = await placement
        self.assertEqual((placed.reason, placed.inventory_change.before.count, placed.inventory_change.after.count),
                         ("observations_complete", 2, 1))

        item_tick = await bot.place_against(bot._blocks.observed_block((4, 83, 5)), face=1)
        movement = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        item_input = next(packet for packet in movement if packet.client_tick == item_tick)
        self.assertIsNotNone(item_input.item_use_transaction)
        self.assertGreater(item_tick, final.client_tick)
        self.assertEqual([packet.client_tick for packet in movement], list(range(1, item_tick + 1)))
        self.assertTrue(all(entered_at[packet.client_tick] - entered_at[packet.client_tick - 1] >= TICK_PERIOD_NS
                            for packet in movement if packet.client_tick > final.client_tick))
        self.assertIs(bot.packets._reader_task, reader)
        self.assertIs(bot.packets._input_owner, owner)
        self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")

        async def uncertain_click(packet):
            if type(packet) is b.InventoryTransactionPacket:
                raise OSError("unknown link disposition")

        wire.on_send = uncertain_click
        with self.assertRaisesRegex(OSError, "unknown link disposition"):
            await bot.use_item_on(support)
        sent = len(wire.sent)
        with self.assertRaises(PermissionError):
            await bot.packets.send(raw_click)
        self.assertEqual(len(wire.sent), sent)
        self.assertIsNone(bot.position)

    async def test_navigation_observation_is_latest_read_only_original_final_report(self):
        from dataclasses import FrozenInstanceError
        from unittest.mock import patch
        from endpilot import Bot, NavigationObservation

        self.assertIsNone(Bot("Unjoined", protocol=2225).navigation_observation)
        ticker_release=asyncio.Event()
        bot,wire,_,response,goal=await self.make_bot(public_experimental=True,ticker_release=ticker_release)
        b=bot.protocol.binding
        driver=bot._owned_dry_session
        movement=bot._movement
        self.assertIsNone(bot.navigation_observation)
        clock=_VirtualInputClock()
        async def send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
            elif type(packet) is b.PlayerAuthInputPacket:
                self.assertIsNone(bot.navigation_observation)
        wire.on_send=send
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result=await bot.navigate(goal,ticks=160,timeout=20)
        self.assertEqual((result.status,result.reason,result.frames,result.stand_position),
                         ("unknown","effect_unobserved",24,None))
        self.assertIsNone(bot.navigation_observation)
        self.assertIsNone(bot.navigation_start)
        def snapshot():
            return (driver._resume_cut,driver._resume_pose,driver._prediction,driver._ordinary,
                    movement.position_observation,movement.input_position,movement._input_origin_revision,
                    movement._rotation,movement._tick,len(wire.sent_raw))
        before_dispatch=[]
        bot.packets.subscribe_raw(lambda raw:before_dispatch.append(bot.navigation_observation)
                                  if raw.packet_id==b.MovePlayerPacket.ID else None)
        previous=None
        for x,z in ((3.5,6.5),(4.5,8.5)):
            pose=b.MovePlayerPacket(player_id=17,pos=b.Vec3(x=x,y=85.62,z=z),
                                    rot=b.Vec2(x=0.,y=90.),on_ground=True,tick=24)
            pending=asyncio.create_task(bot.packets.wait_for_packet(b.MovePlayerPacket.ID,timeout=1))
            await asyncio.sleep(0)
            wire.emit(pose)
            self.assertEqual(await pending,bot.protocol.encode(pose))
            await asyncio.wait_for(bot.packets._wait_navigation_reader_idle(),1)
            # A report can be received while another part of the same batch
            # remains pending; no control or public pose proof during dispatch.
            self.assertIsNone(before_dispatch[-1])
            actual=movement.position_observation
            before=snapshot()
            with (patch.object(driver,"allows_ordinary_input",side_effect=AssertionError("consumed")),
                  patch.object(driver,"_current",side_effect=AssertionError("retired action"))):
                report=bot.navigation_observation
                self.assertEqual(report,bot.navigation_observation)
            self.assertEqual(snapshot(),before)
            self.assertIs(type(report),NavigationObservation)
            self.assertEqual((report.position,report.sequence,report.client_tick,report.source,report.on_ground),
                             (actual.position,actual.sequence,24,"MovePlayer",True))
            self.assertEqual(report.position,(pose.pos.x,pose.pos.y,pose.pos.z))
            with self.assertRaises(FrozenInstanceError):
                report.client_tick=25
            if previous is not None:
                self.assertGreater(report.sequence,previous.sequence)
                self.assertNotEqual(report.position,previous.position)
            previous=report
            self.assertEqual((result.status,result.reason,result.frames,result.stand_position),
                             ("unknown","effect_unobserved",24,None))
            self.assertFalse(driver._ordinary)
            with patch.object(movement,"_input_position",(0.,0.,0.)):
                self.assertIsNone(bot.navigation_observation)
            with patch.object(driver.controls,"current",return_value=False):
                self.assertIsNone(bot.navigation_observation)
            self.assertEqual(snapshot(),before)
            if x == 3.5:
                # Copy/replay can update the ordinary observation but cannot
                # replace the original reader's pinned certificate.
                pinned=driver._resume_pose
                bot.packets._notify(bot.packets._subscribers,bot.protocol.encode(pose))
                self.assertIs(driver._resume_pose,pinned)
                self.assertIsNot(movement.position_observation,pinned[0])
                self.assertIsNone(bot.navigation_observation)
                self.assertIs(driver._resume_pose,pinned)
        # The existing ordinary getter can consume the still-current proof;
        # the new getter never does so itself.
        self.assertEqual(bot.position,previous.position)
        self.assertTrue(driver._ordinary)
        self.assertIsNone(bot.navigation_observation)
        self.assertEqual((await bot.navigate(goal)).reason,"owned_navigation_retired")
        ticker_release.set()
        await bot.close()
        self.assertIsNone(bot.navigation_observation)

    async def test_ordinary_ticker_can_consume_an_original_final_report(self):
        from unittest.mock import patch

        ticker_release=asyncio.Event()
        bot,wire,_,response,goal=await self.make_bot(public_experimental=True,ticker_release=ticker_release)
        b=bot.protocol.binding
        driver=bot._owned_dry_session
        movement=bot._movement
        clock=_VirtualInputClock()

        async def send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
        wire.on_send=send
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result=await bot.navigate(goal,ticks=160,timeout=20)
        self.assertEqual((result.status,result.reason,result.frames,result.stand_position),
                         ("unknown","effect_unobserved",24,None))
        pose=b.MovePlayerPacket(player_id=17,pos=b.Vec3(x=3.5,y=85.62,z=6.5),
                                rot=b.Vec2(x=0.,y=90.),on_ground=True,tick=24)
        pending=asyncio.create_task(bot.packets.wait_for_packet(b.MovePlayerPacket.ID,timeout=1))
        await asyncio.sleep(0)
        wire.emit(pose)
        self.assertEqual(await pending,bot.protocol.encode(pose))
        await asyncio.wait_for(bot.packets._wait_navigation_reader_idle(),1)
        # The original reader pinned the report. Do not call the public
        # getter until after the competing ordinary ticker consumes it.
        self.assertIsNotNone(driver._resume_pose)
        self.assertIsNotNone(driver._resume_cut)
        observation,_=driver._resume_pose
        self.assertIs(observation,movement.position_observation)
        self.assertEqual((observation.position,observation.source,driver._resume_cut[0]),
                         ((pose.pos.x,pose.pos.y,pose.pos.z),"MovePlayer",24))
        self.assertFalse(driver._ordinary)
        sent=len(wire.sent_raw)
        consumed=asyncio.Event()
        transitions=[]
        allow_input=driver.allows_ordinary_input

        def observe_consumption():
            had_report=driver._resume_pose is not None
            permitted=allow_input()
            if had_report and driver._ordinary and driver._resume_pose is None:
                transitions.append((asyncio.current_task(),len(wire.sent_raw),permitted))
                consumed.set()
            return permitted

        with patch.object(driver,"allows_ordinary_input",new=observe_consumption):
            ticker_release.set()
            await asyncio.wait_for(consumed.wait(),1)
        self.assertEqual(transitions,[(movement._ticker,sent,True)])
        self.assertIsNone(driver._resume_cut)
        self.assertIsNone(driver._resume_pose)
        self.assertTrue(driver._ordinary)
        self.assertIsNone(bot.navigation_observation)
        await bot.close()

    async def test_navigation_observation_withholds_pose_during_pending_terrain(self):
        from unittest.mock import patch
        bot,wire,_,response,goal=await self.make_bot(public_experimental=True)
        b=bot.protocol.binding
        d=bot._owned_dry_session
        clock=_VirtualInputClock()
        async def send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
        wire.on_send=send
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result=await bot.navigate(goal,ticks=160,timeout=20)
        self.assertEqual((result.reason,result.frames),("effect_unobserved",24))
        pose=b.MovePlayerPacket(player_id=17,pos=b.Vec3(x=3.5,y=85.62,z=6.5),
                                on_ground=True,tick=result.frames)
        intermediate=[]
        def observe(raw):
            if raw.packet_id==b.MovePlayerPacket.ID:
                intermediate.append((d._resume_pose is not None,bot.navigation_observation))
        bot.packets.subscribe_raw(observe)
        applied=asyncio.create_task(bot.packets.wait_for_packet(b.UpdateBlockPacket.ID,timeout=1))
        await asyncio.sleep(0)
        wire.emit(pose,b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=83,z=6),runtime_id=_AIR))
        await applied
        await asyncio.sleep(0)
        self.assertEqual(intermediate,[(True,None)])
        self.assertIsNone(bot.navigation_observation)
        self.assertIsNone(d._resume_pose)
        self.assertIsNone(bot.position)
        await bot.close()

    async def test_owned_post_cut_wrong_tick_correction_or_new_life_does_not_resume(self):
        from unittest.mock import patch

        for fault in ("old_tick", "future_tick", "correction", "respawn", "unlanded", "riding", "wrong_reader",
                      "floor_changed", "late_terrain", "dimension"):
            with self.subTest(fault=fault):
                bot, wire, plan, response, goal = await self.make_bot()
                b = bot.protocol.binding
                clock = _VirtualInputClock()

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=4)
                self.assertEqual((result.reason, result.frames), ("effect_unobserved", 24))
                self.assertIsNone(bot.navigation_observation)
                # Replaying a typed report outside original dispatch cannot rebase.
                pose = b.MovePlayerPacket(player_id=17, pos=b.Vec3(x=3.5, y=85.62, z=6.5),
                                          on_ground=True, tick=result.frames)
                if fault == "wrong_reader":
                    raw = bot.protocol.encode(pose)
                    bot.packets._notify(bot.packets._subscribers, raw)
                else:
                    wrong = {
                        "old_tick": b.MovePlayerPacket(player_id=17, pos=pose.pos, on_ground=True, tick=23),
                        "future_tick": b.MovePlayerPacket(player_id=17, pos=pose.pos, on_ground=True, tick=25),
                        "correction": b.CorrectPlayerMovePredictionPacket(tick=24, pos=pose.pos, on_ground=True),
                        "respawn": b.RespawnPacket(runtime_id=17, state=b.PlayerRespawnState.READY_TO_SPAWN,
                                                   pos=pose.pos),
                        "unlanded": b.MovePlayerPacket(player_id=17, pos=pose.pos, on_ground=False, tick=24),
                        "riding": b.MovePlayerPacket(player_id=17, pos=pose.pos, on_ground=True, tick=24, riding_id=44),
                        "floor_changed": b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=83, z=6), runtime_id=_AIR),
                        "late_terrain": response,
                        "dimension": b.ChangeDimensionPacket(dimension_id=1, pos=pose.pos),
                    }[fault]
                    final = asyncio.create_task(bot.packets.wait_for_packet(b.MovePlayerPacket.ID, timeout=1))
                    await asyncio.sleep(0)
                    if fault == "dimension":
                        wire.emit(wrong, b.PlayerActionPacket(
                            runtime_id=17, action=b.PlayerActionType.CHANGE_DIMENSION_ACK), pose)
                    else:
                        wire.emit(wrong, pose)
                    await final
                    await asyncio.sleep(0)
                    if fault == "dimension":
                        self.assertTrue(any(type(q) is b.PlayerActionPacket
                                            and q.action == b.PlayerActionType.CHANGE_DIMENSION_ACK for q in wire.sent))
                self.assertIsNone(bot.navigation_observation)
                with self.assertRaises(PermissionError):
                    await bot.packets.send(b.InventoryTransactionPacket(),
                                           _before_send=lambda: self.fail("fault admitted a position write"))
                self.assertFalse(any(type(packet) is b.InventoryTransactionPacket for packet in wire.sent))
                self.assertIsNone(bot.position)
                await bot.close()

    async def test_matching_receipt_duplicate_and_inflight_edit_stop(self):
        import asyncio

        normal_tape = None
        for fault in ("clean", "duplicate", "edit", "correction", "same", "same_early", "same_then_edit",
                      "secondary", "unknown", "block_event", "aggregate", "synced"):
            with self.subTest(fault=fault):
                bot, wire, plan, response, goal = await self.make_bot()
                b = bot.protocol.binding
                observed = asyncio.Event()
                pos = b.BlockPos(x=3, y=84, z=4)
                edit = {
                    "edit": b.UpdateBlockPacket(pos=pos,runtime_id=_STONE),
                    "same": b.UpdateBlockPacket(pos=pos,runtime_id=_AIR),
                    "same_early": b.UpdateBlockPacket(pos=pos,runtime_id=_AIR),
                    "same_then_edit": b.UpdateBlockPacket(pos=pos,runtime_id=_AIR),
                    "secondary": b.UpdateBlockPacket(pos=pos,layer=1,runtime_id=_AIR),
                    "unknown": b.UpdateBlockPacket(pos=pos,runtime_id=1),
                    "block_event": b.BlockEventPacket(pos=pos),
                    "aggregate": b.UpdateSubChunkBlocksPacket(
                        sub_chunk_block_position=b.BlockPos(x=0,y=80,z=0),
                        blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=[
                            b.UpdateSubChunkNetworkBlockInfo(pos=b.BlockPos(x=10,y=84,z=4),runtime_id=_AIR),
                            b.UpdateSubChunkNetworkBlockInfo(pos=pos,runtime_id=_STONE),
                        ])),
                    "synced": b.UpdateBlockSyncedPacket(pos=pos,runtime_id=_AIR),
                }.get(fault, b.CorrectPlayerMovePredictionPacket())
                bot.packets.subscribe_raw(
                    lambda raw: observed.set() if raw.packet_id == type(edit).ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "duplicate":
                            wire.emit(response,response)
                        elif fault == "same_early":
                            wire.emit(response,edit)  # No increasing receipt epoch / no committed frames.
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == (
                            2 if fault in ("same","same_then_edit") else 1) and fault!="clean":
                        wire.emit(edit)
                        await asyncio.wait_for(observed.wait(), 1)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 3 and fault=="same_then_edit":
                        observed.clear()
                        wire.emit(b.UpdateBlockPacket(pos=pos,runtime_id=_STONE))
                        await asyncio.wait_for(observed.wait(), 1)

                wire.on_send = on_send
                result = await bot.navigate(goal, timeout=3)
                expected = {"clean": (24, "effect_unobserved"),
                            "duplicate": (0, "terrain_receipt_replaced"),
                            "edit": (1, "terrain_cell_changed"),
                            "correction": (1, "navigation_prediction_corrected"),
                            "same": (24, "effect_unobserved"), "same_early": (0, "terrain_cell_changed"),
                            "same_then_edit": (3, "terrain_cell_changed"), "secondary": (1, "terrain_cell_changed"),
                            "unknown": (1, "terrain_cell_changed"),
                            "block_event": (1, "terrain_cell_changed"), "aggregate": (1, "terrain_cell_changed"),
                            "synced": (1, "terrain_cell_changed")}[fault]
                self.assertEqual((result.frames, result.reason), expected)
                diagnostic=result.terrain_update
                if fault in ("clean","duplicate","correction","same"):
                    self.assertIsNone(diagnostic)
                else:
                    self.assertEqual((diagnostic.position,diagnostic.kind),((3,84,4),type(edit).__name__))
                    if fault=="block_event":
                        self.assertEqual((diagnostic.layer,diagnostic.before,diagnostic.after),(None,None,None))
                    elif fault=="secondary":
                        self.assertEqual(diagnostic.layer,1)
                        self.assertIsNone(diagnostic.before)
                    else:
                        self.assertEqual((diagnostic.layer,diagnostic.before.name),(0,"minecraft:air"))
                        if fault=="unknown":
                            self.assertIsNone(diagnostic.after)
                        elif fault in ("same_early","synced"):
                            self.assertEqual(diagnostic.before,diagnostic.after)
                        else:
                            self.assertEqual(diagnostic.after.runtime_id,_STONE)
                tape=[bot.protocol.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len(tape),expected[0])
                if fault=="clean":
                    normal_tape=tape
                elif fault=="same":
                    self.assertEqual(tape,normal_tape)
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                await bot.close()

    async def test_no_ready_or_wrong_stock_and_cancelled_query_retire(self):
        import asyncio

        for options in ({"ready": False}, {"stock": False}, {"version": "1.26.66"},
                        {"startup_fault": "dead"}, {"startup_fault": "creative"}):
            with self.subTest(options=options):
                bot, wire, plan, response, goal = await self.make_bot(**options)
                b = bot.protocol.binding
                result = await bot.navigate(goal, timeout=1)
                self.assertEqual((result.frames, result.reason), (0, "original_stance_unavailable"))
                self.assertFalse(any(type(packet) in (b.PlayerAuthInputPacket, b.SubChunkRequestPacket)
                                     for packet in wire.sent))
                await bot.close()
        bot, wire, plan, response, goal = await self.make_bot()
        b = bot.protocol.binding
        entered = asyncio.Event()

        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                entered.set()
                await asyncio.Event().wait()

        wire.on_send = on_send
        task = asyncio.create_task(bot.navigate(goal, timeout=4))
        self.addAsyncCleanup(self.cancel_task, task)
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
        self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
        self.assertFalse(any(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent))

        bot, wire, plan, response, goal = await self.make_bot(expect_reader_error=True)
        b = bot.protocol.binding

        async def close_reader_on_request(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.incoming.put_nowait(ConnectionError("PLAY reader ended"))

        wire.on_send = close_reader_on_request
        result = await bot.navigate(goal, timeout=2)
        self.assertEqual(result.frames, 0)
        self.assertIn(result.reason, ("play_reader_ended", "navigation_life_changed"))
        self.assertFalse(any(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent))
        self.assertIsNone(bot.packets._input_owner)

    async def test_final_release_and_uncertain_write_preserve_evidence(self):
        import asyncio

        cases = {
            "outside": (24, "effect_unobserved"),
            "final_edit": (24, "terrain_cell_changed"),
            "uncertain": (0, "navigation_write_uncertain"),
            "final_uncertain_edit": (23, "terrain_cell_changed"),
        }
        for fault, expected in cases.items():
            with self.subTest(fault=fault):
                bot, wire, plan, response, goal = await self.make_bot()
                b = bot.protocol.binding
                observed = asyncio.Event()
                bot.packets.subscribe_raw(
                    lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if fault == "outside" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=10, y=84, z=4)))
                            await asyncio.wait_for(observed.wait(), 1)
                        elif fault.startswith("final_") and packet.client_tick == 24:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=84, z=4)))
                            await asyncio.wait_for(observed.wait(), 1)
                            if fault == "final_uncertain_edit":
                                raise RuntimeError("link did not acknowledge final write")
                        elif fault == "uncertain" and packet.client_tick == 1:
                            raise RuntimeError("link did not acknowledge first write")

                wire.on_send = on_send
                result = await bot.navigate(goal, timeout=4)
                self.assertEqual((result.frames, result.reason), expected)
                self.assertEqual((result.status, result.stand_position), ("unknown", None))
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                if fault != "outside":
                    with self.assertRaises(PermissionError):
                        await bot.packets.send(b.InventoryTransactionPacket())
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_owned_cadence_uses_definite_completion_without_skipping_normal_slots(self):
        from unittest.mock import patch

        for case, late_ns, delay_ns in (
                ("grid", 0, 0), ("late", 49_000_000, 500_000),
                ("slow", 0, 120_000_000), ("expired_slot", 0, 0)):
            with self.subTest(case=case):
                bot, wire, plan, response, goal = await self.make_bot()
                p = bot.protocol
                b = p.binding
                clock = _VirtualInputClock(first_wake_late_ns=late_ns)
                entries, completions = [], []
                _, frames = plan.compile(p, p.encode(response))
                expected = [p.encode(frame.packet(p, tick))
                            for tick, frame in enumerate(frames, 1)]
                original_send = bot.packets.send
                expired = False

                async def send_after_possible_delay(packet, **kwargs):
                    nonlocal expired
                    if (case == "expired_slot" and not expired
                            and type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 2):
                        # Synchronous encoding/preemption exhausted the selected slot.
                        # The clock cannot publish another tick until this code yields.
                        clock.advance(TICK_PERIOD_NS + 1, publish=False)
                        expired = True
                    await original_send(packet, **kwargs)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)
                        if packet.client_tick == 1:
                            clock.advance(delay_ns)
                        completions.append(clock.now_ns)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch.object(bot.packets, "send", new=send_after_possible_delay)):
                    result = await bot.navigate(goal, timeout=4)
                self.assertEqual((result.frames, result.reason), (24, "effect_unobserved"))
                actual = [p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual(actual, expected)
                self.assertEqual(len([packet for packet in wire.sent
                                      if type(packet) is b.SubChunkRequestPacket]), 1)
                self.assertEqual(len(entries), 24)
                self.assertTrue(all(start - completed >= TICK_PERIOD_NS
                                    for completed, start in zip(completions, entries[1:])))
                self.assertTrue(all(following - previous == TICK_PERIOD_NS
                                    for previous, following in zip(entries[1:], entries[2:])))
                if case == "grid":
                    self.assertEqual(entries[0], TICK_PERIOD_NS)
                    self.assertEqual(entries[1] - entries[0], TICK_PERIOD_NS)
                elif case == "late":
                    # The old nominal grid could have sent at 100ms after an
                    # entry at 99ms and completion at 99.5ms. A full period
                    # from definite completion still uses the same live slot.
                    self.assertEqual(entries[:2], [99_000_000, 149_500_000])
                elif case == "slow":
                    self.assertEqual(entries[:2], [50_000_000, 220_000_000])
                else:
                    self.assertTrue(expired)
                    self.assertEqual(entries[:2], [50_000_000, 150_000_001])
                await bot.close()

    async def test_owned_cadence_cancel_or_invalidate_during_remaining_wait(self):
        from unittest.mock import patch

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                bot, wire, plan, response, goal = await self.make_bot()
                b = bot.protocol.binding
                clock = _VirtualInputClock(first_wake_late_ns=49_000_000)
                waiting, observed = asyncio.Event(), asyncio.Event()
                bot.packets.subscribe_raw(
                    lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)

                async def on_wait():
                    waiting.set()
                    if cancel:
                        await asyncio.Future()
                    else:
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=84, z=4)))
                        await observed.wait()

                wire.on_send = on_send
                clock.on_sleep = on_wait
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    task = asyncio.create_task(bot.navigate(goal, timeout=3))
                    self.addAsyncCleanup(self.cancel_task, task)
                    await asyncio.wait_for(waiting.wait(), 1)
                    if cancel:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        result = await task
                        self.assertEqual((result.frames, result.reason), (1, "terrain_cell_changed"))
                inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual([packet.client_tick for packet in inputs], [1])
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_selected_session_unit_height_uses_same_owned_reader_and_slot(self):
        from unittest.mock import patch

        rise = ((5, 61, 6), (5, 61, 7), (5, 62, 8), (6, 62, 8))
        drop = ((5, 65, 6), (5, 65, 7), (5, 64, 8), (5, 64, 9), (6, 64, 9))
        for cells, edited in ((rise, False), (drop, False), (rise, True)):
            with self.subTest(cells=cells, edited=edited):
                bot, wire, plan, response, goal = await self.make_bot(unit_route=cells)
                p = bot.protocol
                b = p.binding
                clock = _VirtualInputClock()
                _, frames = plan.compile(p, p.encode(response))
                seen = asyncio.Event()
                bot.packets.subscribe_raw(
                    lambda raw: seen.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)
                entries = []

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)
                        if edited and packet.client_tick == 1:
                            # The new upper headroom row must be watched too.
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=64, z=7)))
                            await seen.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=4)
                count = 1 if edited else len(frames)
                self.assertEqual((result.status, result.frames, result.reason, result.stand_position),
                                 ("unknown", count, "terrain_cell_changed" if edited else "effect_unobserved", None))
                requests = [p.encode(packet) for packet in wire.sent if type(packet) is b.SubChunkRequestPacket]
                self.assertEqual(requests, [p.encode(plan.query.packet(p))])
                inputs = [p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual(inputs, [p.encode(frame.packet(p, tick))
                                          for tick, frame in enumerate(frames[:count], 1)])
                self.assertTrue(all(b - a == TICK_PERIOD_NS for a, b in zip(entries, entries[1:])))
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertIsNotNone(bot._movement)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()


    async def test_direct_flat_reverse_preserves_one_scope_and_reader(self):
        from unittest.mock import patch

        flat = ((5,64,6),(5,64,5),(5,64,4),(5,64,3))
        drop = ((5,64,6),(5,63,5),(5,63,4),(5,63,3))
        for cells, edit, scope in ((flat, False, True), (flat, True, True),
                                   (flat, False, False), (drop, False, True)):
            with self.subTest(cells=cells, edit=edit, scope=scope):
                bot, wire, plan, response, goal = await self.make_bot(
                    unit_route=cells, unit_columns=((0,0),) if scope else ())
                p = bot.protocol
                b = p.binding
                clock = _VirtualInputClock()
                owner = bot.packets._input_owner
                reader = bot.packets._reader_task
                writes = []

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if edit:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=63,z=5)))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIs(bot.packets._reader_task, reader)
                        self.assertIs(bot.packets._input_owner, owner)
                        self.assertIsNotNone(owner)
                        writes.append(clock.now_ns)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=4)
                actual = [raw for raw in wire.sent_raw if raw.packet_id == 144]
                requests = [raw for raw in wire.sent_raw if raw.packet_id == 175]
                self.assertEqual(requests, [p.encode(plan.query.packet(p))] if scope else [])
                if cells == flat and not edit and scope:
                    _, predicted = plan.compile(p, p.encode(response), allow_flat_reverse=True)
                    self.assertEqual(actual, [p.encode(frame.packet(p, i))
                                              for i, frame in enumerate(predicted, 1)])
                    self.assertEqual((result.frames,result.reason,result.stand_position),
                                     (len(predicted),"effect_unobserved",None))
                    self.assertTrue(all(b-a == TICK_PERIOD_NS for a,b in zip(writes,writes[1:])))
                else:
                    self.assertEqual((actual,result.frames), ([],0))
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                await bot.close()

    def _staged_programs(self, p, plan, ticks=320):
        rows = {}
        terminal = None
        history = ()
        responses, programs = [], []
        work = DryWorkBudget()
        for index, stage in enumerate(plan.stages):
            reply = dry_reply(p, stage)
            responses.append(reply)
            rows.update(stage.query.decode(p, p.encode(reply)))
            route, frames = plan.compile_stage(rows, index, terminal, history,
                                               max_frames=min(160, ticks), work_budget=work)
            self.assertEqual((route.cells[0], route.cells[-1]), (stage.start, stage.end))
            self.assertEqual((frames[-1].effort, frames[-1].delta, frames[-1].jump_edge),
                             (0., (0., 0., 0.), 0))
            programs.append(frames)
            ticks -= len(frames)
            terminal = frames[-1]
            history = forward_tail(history, frames)
        return responses, programs

    def test_recovered_level_resume_uses_off_center_neutral_without_opening_inputs(self):
        route = DryRoute(tuple((17, 102, z) for z in range(49, 45, -1)))
        position = 17.504837036132812, 103.62000274658203, 49.496795654296875
        terminal = DryFrame((0., -90.), position, (0., 0., 0.), 0.)
        frames = compile_dry_resume(route, terminal, max_frames=20, forward_history=())
        self.assertEqual(len(frames), 20)
        self.assertEqual((frames[0].look, frames[0].effort), ((0., 180.), 1.))
        self.assertTrue(all(f.position[:2] == position[:2] and not f.jump_edge for f in frames))
        self.assertAlmostEqual(frames[0].position[2], position[2] - .098, places=5)
        self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
        with self.assertRaises(NoDryMotion):
            compile_dry_resume(route, terminal, max_frames=19, forward_history=())
        moving = DryFrame(terminal.look, terminal.position, (0., 0., .01), 0.)
        with self.assertRaises(NoDryMotion):
            compile_dry_resume(route, moving, max_frames=20, forward_history=())
        wide = DryFrame(terminal.look, (17.6, *position[1:]), terminal.delta, 0.)
        with self.assertRaises(NoDryMotion):
            compile_dry_resume(route, wide, max_frames=20, forward_history=())

    async def test_selected_axial_goal_retains_one_clock_reader_and_disjoint_stages(self):
        from unittest.mock import patch

        for goal_z, expected_reads in ((36, 2), (52, 3)):
            with self.subTest(goal_z=goal_z):
                bot, wire, plan, _, goal = await self.make_bot(staged_goal=(3, goal_z))
                p, b = bot.protocol, bot.protocol.binding
                clock = _VirtualInputClock()
                responses, programs = self._staged_programs(p, plan)
                self.assertEqual(len(programs), expected_reads)
                self.assertEqual(tuple(map(len, programs)),
                                 (135, 34) if expected_reads == 2 else (135, 80, 34))
                self.assertEqual(len(set(key for stage in plan.stages for key in stage.query.keys)),
                                 sum(len(stage.query.keys) for stage in plan.stages))
                self.assertEqual(plan.stages[-1].end, plan.target)
                self.assertGreater(sum(len(program) for program in programs), 160)
                expected, read_index, client_tick = [], 0, 0
                for stage, program in zip(plan.stages, programs, strict=True):
                    expected.append(p.encode(stage.query.packet(p)))
                    for frame in program:
                        client_tick += 1
                        expected.append(p.encode(frame.packet(p, client_tick)))

                entries = []

                async def on_send(packet):
                    nonlocal read_index
                    if type(packet) is b.SubChunkRequestPacket:
                        if read_index:
                            self.assertEqual(len(entries), sum(len(f) for f in programs[:read_index]))
                        self.assertEqual(p.encode(packet), p.encode(plan.stages[read_index].query.packet(p)))
                        wire.emit(responses[read_index])
                        read_index += 1
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)

                original_reader = bot.packets._reader_task
                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=320, timeout=4)
                actual = [p.encode(packet) for packet in wire.sent
                          if type(packet) in (b.SubChunkRequestPacket, b.PlayerAuthInputPacket)]
                self.assertEqual(actual, expected)
                self.assertEqual((result.status, result.reason, result.frames, result.stand_position),
                                 ("unknown", "effect_unobserved", client_tick, None))
                self.assertIsNone(result.plan_failure)
                self.assertEqual(read_index, expected_reads)
                self.assertTrue(all(b - a >= TICK_PERIOD_NS for a, b in zip(entries, entries[1:])))
                self.assertIs(original_reader, bot._owned_dry_session.reader)
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertIsNotNone(bot._movement)
                with self.assertRaises(PermissionError):
                    await bot.use_item_on(plan.target)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_axial_near_goal_finishes_without_reading_later_fixed_stages(self):
        from math import floor
        from types import SimpleNamespace
        from unittest.mock import patch

        for goal, expected_reads, block_center in (
                (NearXZGoal((3, 52), 24), 1, False),
                (NearXZGoal((3, 36), 2), 2, True)):
            with self.subTest(goal=goal):
                options = {"unit_columns": ((0, 0), (0, 1))} if expected_reads == 1 else {}
                bot, wire, plan, _, _ = await self.make_bot(
                    staged_goal=goal.position, near_goal=goal, **options)
                p, b = bot.protocol, bot.protocol.binding
                clock = _VirtualInputClock()
                self.assertEqual(len(plan.stages), 3 if expected_reads == 1 else 2)
                cuts = []
                reader, owner = bot.packets._reader_task, bot.packets._input_owner

                async def on_send(packet):
                    self.assertIs(bot.packets._reader_task, reader)
                    self.assertIs(bot.packets._input_owner, owner)
                    if type(packet) is b.SubChunkRequestPacket:
                        stage = plan.stages[len(cuts)]
                        self.assertEqual(p.encode(packet), p.encode(stage.query.packet(p)))
                        if cuts:
                            previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                            self.assertEqual((previous.move.y, previous.pos_delta.x,
                                              previous.pos_delta.y, previous.pos_delta.z), (0., 0., 0., 0.))
                        cuts.append(stage.query)
                        response = dry_reply(p, SimpleNamespace(query=stage.query, start=plan.start),
                                             obstacle=plan.target if block_center else None)
                        wire.emit(response)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=320, timeout=4)
                self.assertEqual((result.status, result.reason, result.stand_position),
                                 ("unknown", "effect_unobserved", None))
                self.assertEqual(len(cuts), expected_reads)
                inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual(result.frames, len(inputs))
                self.assertTrue(goal._contains_column((floor(inputs[-1].pos.x), floor(inputs[-1].pos.z))))
                self.assertNotEqual((floor(inputs[-1].pos.x), floor(inputs[-1].pos.z)), goal.position)
                self.assertEqual((inputs[-1].move.y, inputs[-1].pos_delta.x,
                                  inputs[-1].pos_delta.y, inputs[-1].pos_delta.z), (0., 0., 0., 0.))
                self.assertIsNone(bot.position_observation)
                await bot.close()

    async def test_axial_near_goal_no_final_proof_cannot_advance_inside_region(self):
        from types import SimpleNamespace

        for name, goal, ticks in (
                ("missing_support", NearXZGoal((3, 52), 24), 320),
                ("no_next_publication", NearXZGoal((3, 36), 2), 320),
                ("frame_budget", NearXZGoal((3, 52), 24), 5)):
            with self.subTest(name=name):
                bot, wire, plan, _, _ = await self.make_bot(
                    staged_goal=goal.position, near_goal=goal, unit_columns=((0, 0), (0, 1)))
                p, b = bot.protocol, bot.protocol.binding

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        stage = plan.stages[0]
                        holes = (frozenset(pos for pos in stage.query.owners
                                           if pos[1] == plan.start[1] - 1
                                           and goal._contains_column(pos[::2]))
                                 if name == "missing_support" else frozenset())
                        wire.emit(dry_reply(p, SimpleNamespace(query=stage.query, start=plan.start),
                                            floor_holes=holes))

                wire.on_send = on_send
                result = await bot.navigate(goal, ticks=ticks, timeout=4)
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", 0, None))
                self.assertNotEqual(result.reason, "effect_unobserved")
                self.assertEqual(sum(type(packet) is b.SubChunkRequestPacket for packet in wire.sent), 1)
                self.assertFalse(any(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent))
                await bot.close()

    async def test_staged_handoff_never_drops_old_owner_or_receipt_authority(self):
        from unittest.mock import patch

        faults = ("known_frontier_obstruction", "later_goal_obstruction", "motion_budget", "next_announcement_lost", "neutral_uncertain",
                  "neutral_corrected", "old_edit_during_read", "old_receipt_during_read",
                  "correction_during_read", "reader_end", "old_edit_during_tail_write")
        for fault in faults:
            with self.subTest(fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(
                    staged_goal=(3, 36), expect_reader_error=fault == "reader_end")
                p, b = bot.protocol, bot.protocol.binding
                clock = _VirtualInputClock()
                responses, programs = self._staged_programs(p, plan)
                head = len(programs[0])
                read_count = 0
                observed = asyncio.Event()
                old_pos = plan.start
                old_edit = b.UpdateBlockPacket(pos=b.BlockPos(x=old_pos[0], y=old_pos[1] - 1,
                                                               z=old_pos[2]))
                correction = b.CorrectPlayerMovePredictionPacket()
                bot.packets.subscribe_raw(
                    lambda raw: observed.set() if raw.packet_id in (type(old_edit).ID, type(correction).ID)
                    else None)

                async def on_send(packet):
                    nonlocal read_count
                    if type(packet) is b.SubChunkRequestPacket:
                        read_count += 1
                        if read_count == 1:
                            if fault == "known_frontier_obstruction":
                                x, y, z = plan.stages[0].end
                                wire.emit(dry_reply(p, plan.stages[0], obstacle=(x, y, z + 1)))
                            elif fault == "next_announcement_lost":
                                wire.emit(responses[0], b.NetworkChunkPublisherUpdatePacket(
                                    position=b.BlockPos(x=3, y=84, z=3), radius=16))
                            else:
                                wire.emit(responses[0])
                        elif read_count == 2:
                            if fault == "later_goal_obstruction":
                                wire.emit(dry_reply(p, plan.stages[1], obstacle=plan.target))
                            elif fault == "old_edit_during_read":
                                wire.emit(old_edit)
                                await observed.wait()
                            elif fault == "old_receipt_during_read":
                                wire.emit(responses[0], responses[1])
                            elif fault == "correction_during_read":
                                wire.emit(correction)
                                await observed.wait()
                            elif fault == "reader_end":
                                wire.incoming.put_nowait(ConnectionError("PLAY reader ended"))
                            else:
                                wire.emit(responses[1])
                        else:
                            self.fail("unexpected extra request")
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if packet.client_tick == head:
                            if fault == "neutral_uncertain":
                                raise RuntimeError("transport did not acknowledge neutral handoff")
                            if fault == "neutral_corrected":
                                wire.emit(correction)
                                await observed.wait()
                        if packet.client_tick == head + 1 and fault == "old_edit_during_tail_write":
                            wire.emit(old_edit)
                            await observed.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=6 if fault == "motion_budget" else 320, timeout=4)
                definite, attempted, reads, reasons = {
                    "known_frontier_obstruction": (0, 0, 1, ("frontier_geometry_unproven",)),
                    "later_goal_obstruction": (head, head, 2, ("goal_stance_blocked_in_window",)),
                    "motion_budget": (0, 0, 1, ("input_budget",)),
                    "next_announcement_lost": (0, 0, 1, ("frontier_terrain_unavailable",)),
                    "neutral_uncertain": (head - 1, head, 1, ("navigation_write_uncertain",)),
                    "neutral_corrected": (head, head, 1, ("navigation_prediction_corrected",)),
                    "old_edit_during_read": (head, head, 2, ("terrain_cell_changed",)),
                    "old_receipt_during_read": (head, head, 2, ("terrain_receipt_replaced",)),
                    "correction_during_read": (head, head, 2, ("navigation_prediction_corrected",)),
                    "reader_end": (head, head, 2, ("play_reader_ended", "navigation_life_changed")),
                    "old_edit_during_tail_write": (head + 1, head + 1, 2, ("terrain_cell_changed",)),
                }[fault]
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", definite, None))
                self.assertIn(result.reason, reasons)
                failures = {
                    "known_frontier_obstruction": NavigationPlanFailure(0, "frontier_search", "geometry_unproven"),
                    "later_goal_obstruction": NavigationPlanFailure(1, "frontier_search", "stance_blocked"),
                    "motion_budget": NavigationPlanFailure(0, "motion_compile", "candidate_refused"),
                }
                self.assertEqual(result.plan_failure, failures.get(fault))
                self.assertEqual(read_count, reads)
                self.assertEqual([packet.client_tick for packet in wire.sent
                                  if type(packet) is b.PlayerAuthInputPacket], list(range(1, attempted + 1)))
                self.assertIs(bot.packets._input_owner, None if fault == "reader_end" else bot._movement._input_owner)
                if fault != "reader_end":
                    await bot.close()


    def _fringe_replies(self, p, plan, lane, *, gap=37, actor=None):
        stage = plan.stages[1]
        # A cross-section floor gap leaves exactly one lateral support lane.
        holes = frozenset((x, stage.start[1] - 1, gap)
                          for x in range(stage.fringe_bounds[0] - 1, stage.fringe_bounds[2] + 2)
                          if x != lane)
        return [dry_reply(p, step, floor_holes=holes if i == 1 else frozenset(),
                          actor=actor if i == 1 else None)
                for i, step in enumerate(plan.stages)]

    def _fringe_programs(self, p, plan, responses):
        rows, history, terminal = {}, (), None
        routes, programs = [], []
        work, ticks = DryWorkBudget(), 400
        for index, (stage, reply) in enumerate(zip(plan.stages, responses, strict=True)):
            rows.update(stage.query.decode(p, p.encode(reply)))
            route, frames = plan.compile_stage(rows, index, terminal, history,
                                               max_frames=min(160, ticks), work_budget=work)
            routes.append(route)
            programs.append(frames)
            ticks -= len(frames)
            terminal = frames[-1]
            history = forward_tail(history, frames)
        return routes, programs

    async def test_axial_stage_detours_both_sides_with_lazy_existing_signed_proof(self):
        from unittest.mock import patch

        for lane in (2, 4):
            with self.subTest(lane=lane):
                bot, wire, plan, _, goal = await self.make_bot(staged_goal=(3, 52))
                p, b = bot.protocol, bot.protocol.binding
                self.assertLessEqual(sum(len(stage.query.owners) for stage in plan.stages), 4096)
                for stage in plan.stages:
                    self.assertEqual(p.encode(stage.query.packet(p)), p.encode(stage.base_query.packet(p)))
                responses = self._fringe_replies(p, plan, lane)
                routes, programs = self._fringe_programs(p, plan, responses)
                self.assertEqual(tuple(map(len, programs)), (135, 93, 34))
                self.assertIn((lane, 84, 37), routes[1].cells)
                self.assertEqual(routes[1].cells[-1], plan.stages[1].end)

                # Probe the shared A* work cap in the actual obstructed cut.
                rows = {}
                for stage, reply in zip(plan.stages[:2], responses[:2], strict=True):
                    rows.update(stage.query.decode(p, p.encode(reply)))
                work = DryWorkBudget(1)
                with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
                    plan.compile_stage(rows, 1, programs[0][-1], forward_tail((), programs[0]),
                                       max_frames=160, work_budget=work)
                self.assertEqual(work.remaining, 0)

                expected, tick = [], 0
                for stage, program in zip(plan.stages, programs, strict=True):
                    expected.append(p.encode(stage.base_query.packet(p)))
                    for frame in program:
                        tick += 1
                        expected.append(p.encode(frame.packet(p, tick)))
                decoded, requests = [], 0
                original_decode = SectionQuery.decode

                def record_decode(query, protocol, raw):
                    decoded.append(len(query.owners))
                    return original_decode(query, protocol, raw)

                async def on_send(packet):
                    nonlocal requests
                    if type(packet) is b.SubChunkRequestPacket:
                        if requests == 1:
                            self.assertEqual(decoded, [len(plan.stages[0].required_owners)])
                        wire.emit(responses[requests])
                        requests += 1

                clock = _VirtualInputClock()
                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch.object(SectionQuery, "decode", new=record_decode)):
                    result = await bot.navigate(goal, ticks=400, timeout=4)
                actual = [p.encode(packet) for packet in wire.sent
                          if type(packet) in (b.SubChunkRequestPacket, b.PlayerAuthInputPacket)]
                self.assertEqual(actual, expected)
                self.assertEqual((result.status, result.frames, result.reason, result.stand_position),
                                 ("unknown", 262, "effect_unobserved", None))
                self.assertEqual(requests, 3)
                self.assertEqual(decoded, [len(plan.stages[0].required_owners),
                                          len(plan.stages[1].required_owners),
                                          len(plan.stages[0].query.owners),
                                          len(plan.stages[1].query.owners),
                                          len(plan.stages[2].required_owners)])
                await bot.close()

    async def test_optional_fringe_dirty_unknown_and_promoted_owners(self):
        from unittest.mock import patch

        faults = ("unselected_edit", "dirty_selected", "missing_boundary", "both_blocked",
                  "dirty_prior", "promoted_prior", "global_frame_budget")
        for fault in faults:
            with self.subTest(fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(staged_goal=(3, 52))
                p, b = bot.protocol, bot.protocol.binding
                # At z32 the only side lane needs a fringe halo in the old
                # z0..31 group; at z37 the same need is in the current group.
                gap = 32 if fault in ("dirty_prior", "promoted_prior") else 37
                critical = (1, 83, 30 if gap == 32 else 37)
                unselected = (10, 83, 37)
                responses = self._fringe_replies(
                    p, plan, None if fault == "both_blocked" else 2, gap=gap,
                    actor=critical if fault == "missing_boundary" else None)
                ordinary = self._fringe_replies(p, plan, 2, gap=gap)
                routes, programs = self._fringe_programs(p, plan, ordinary)
                head = len(programs[0])
                self.assertIn(critical, plan.stage_dependencies(1, routes[1]))
                self.assertNotIn(critical, set().union(*(stage.required_owners for stage in plan.stages)))
                self.assertNotIn(unselected, plan.stage_dependencies(1, routes[1]))
                query_index, observed = 0, asyncio.Event()
                change_pos = unselected if fault == "unselected_edit" else critical
                edit = b.UpdateBlockPacket(pos=b.BlockPos(x=change_pos[0], y=change_pos[1], z=change_pos[2]))
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == type(edit).ID else None)

                async def on_send(packet):
                    nonlocal query_index
                    if type(packet) is b.SubChunkRequestPacket:
                        response = responses[query_index]
                        query_index += 1
                        if query_index == 2 and fault in ("unselected_edit", "dirty_selected", "dirty_prior"):
                            wire.emit(response, edit)
                        else:
                            wire.emit(response)
                    elif (type(packet) is b.PlayerAuthInputPacket and packet.client_tick == head + 1
                          and fault == "promoted_prior"):
                        wire.emit(edit)
                        await observed.wait()

                clock = _VirtualInputClock()
                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=head + 1 if fault == "global_frame_budget" else 400,
                                                timeout=4)
                if fault == "unselected_edit":
                    expected = sum(len(program) for program in programs)
                    self.assertEqual((result.frames, result.reason, query_index),
                                     (expected, "effect_unobserved", 3))
                elif fault == "promoted_prior":
                    self.assertEqual((result.frames, result.reason, query_index),
                                     (head + 1, "terrain_cell_changed", 2))
                else:
                    self.assertEqual((result.frames, query_index), (head, 2))
                    self.assertIn(result.reason, ("geometry_unproven", "ordinary_plan_unavailable",
                                                  "frontier_geometry_unproven", "input_budget"))
                self.assertEqual(result.status, "unknown")
                self.assertIsNone(result.stand_position)
                self.assertEqual([packet.client_tick for packet in wire.sent
                                  if type(packet) is b.PlayerAuthInputPacket], list(range(1, result.frames + 1)))
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                await bot.close()

    async def test_short_feet_actual_reader_watches_same_signed_owners(self):
        await self._assert_grass_feet_actual_reader(1208577191)

    async def test_tall_feet_actual_reader_watches_same_signed_owners(self):
        await self._assert_grass_feet_actual_reader(935230755)

    async def _assert_grass_feet_actual_reader(self, runtime):
        from unittest.mock import patch

        feet = (0,64,2)
        cells = tuple((0,64,z) for z in range(4))
        for dirty in (False, True):
            with self.subTest(dirty=dirty):
                bot, wire, plan, _, goal = await self.make_bot(unit_route=cells, xz_height=True, staged_goal=(0,3))
                p, b = bot.protocol, bot.protocol.binding
                response = dry_reply(p, plan, material=(feet,runtime))
                ordinary = p.encode(dry_reply(p, plan))
                _, frames = plan.compile(p, ordinary, max_frames=24)
                edit = b.UpdateBlockPacket(pos=b.BlockPos(x=feet[0], y=feet[1], z=feet[2]))

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(*((response, edit) if dirty else (response,)))

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=24, timeout=3)
                sent = [p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(sent, [] if dirty else [p.encode(f.packet(p,i)) for i,f in enumerate(frames,1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if not dirty:
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertIn(feet,bot._owned_dry_session._watched_owners)
                    # The optional corridor side band is preregistered
                    # but neither alters this tape nor adds watched authority.
                    self.assertEqual(bot._owned_dry_session._registered_owners,plan.read_stages[0].query.owners)
                    self.assertEqual(bot._owned_dry_session._watched_owners,plan.read_stages[0].required_owners)
                    self.assertTrue(plan.query.owners <= bot._owned_dry_session._registered_owners)
                else:
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()

    async def test_single_cut_xz_height_same_reader_and_dirty_band(self):
        # Real synthetic transport/reader/clock/ownership; no runtime test patch
        # beyond the existing synthetic JOIN palette classification.
        for fault in ("unselected_edit", "selected_dirty", "promoted_edit", "reader_life", "owner_lost"):
            with self.subTest(fault=fault):
                heights = (70,) * 8 if fault == "unselected_edit" else (70, 70, 69, 69, 69, 68, 68, 68)
                cells = tuple((3, y, z + 3) for z, y in enumerate(heights))
                bot, wire, plan, response, goal = await self.make_bot(unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                route, frames = plan.compile(p, p.encode(response))
                old = plan.read_stages[0].required_owners
                fringe = plan.query.owners - old
                critical = min(fringe if fault == "unselected_edit" else plan.single_dependencies(route) - old)
                edit = b.UpdateBlockPacket(pos=b.BlockPos(x=critical[0], y=critical[1], z=critical[2]))
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == type(edit).ID else None)
                reader = bot.packets._reader_task
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault in ("unselected_edit", "selected_dirty"):
                            wire.emit(edit, response)
                        elif fault == "reader_life":
                            wire.emit(b.SetHealthPacket(health=0), response)
                        elif fault == "owner_lost":
                            bot.packets._revoke_player_input(bot._owned_dry_session.owner)
                            wire.emit(response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 1 and fault == "promoted_edit":
                        wire.emit(edit)
                        await observed.wait()
                wire.on_send = on_send
                result = await bot.navigate(goal, timeout=5)
                expected = len(frames) if fault == "unselected_edit" else 1 if fault == "promoted_edit" else 0
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", expected, None))
                self.assertIsNone(result.plan_failure)
                if fault == "unselected_edit":
                    self.assertEqual(result.reason, "effect_unobserved")
                elif fault == "promoted_edit":
                    self.assertEqual(result.reason, "terrain_cell_changed")
                elif fault == "reader_life":
                    self.assertEqual(result.reason, "navigation_life_changed")
                elif fault == "owner_lost":
                    self.assertEqual(result.reason, "navigation_input_owner_lost")
                requests = [p.encode(packet) for packet in wire.sent if type(packet) is b.SubChunkRequestPacket]
                self.assertEqual(requests, [p.encode(plan.query.packet(p))])
                inputs = [p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
                self.assertEqual(inputs, [p.encode(frame.packet(p, i)) for i, frame in enumerate(frames[:expected], 1)])
                self.assertIs(bot._owned_dry_session.reader, reader)
                self.assertIs(bot.packets._input_owner, None if fault == "owner_lost" else bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_single_cut_two_rises_preserve_equivalent_floor_update(self):
        from unittest.mock import patch

        grass = _lookup_state_ids("minecraft:grass_block", {})[1]
        dirt = _lookup_state_ids("minecraft:dirt", {})[1]
        cells = tuple((3, y, z + 3) for z, y in enumerate((70, 70, 71, 71, 72, 72, 72)))
        covered = (3, 69, 9)
        obstacles = frozenset((x, yy, z) for x, y, z in cells for yy in range(70, y))
        for fault in ("equivalent", "air", "secondary", "equivalent_then_air"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                response = dry_reply(p, plan, extra_obstacles=obstacles, material=(covered, grass))
                route, frames = plan.compile(p, p.encode(response))
                self.assertEqual((route.cells, len(frames)), (cells, 68))
                self.assertIn(covered, plan.read_stages[0].required_owners)
                seen = asyncio.Event()
                bot.packets.subscribe_raw(
                    lambda raw: seen.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)
                clock = _VirtualInputClock()

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if packet.client_tick == 6 or (fault == "equivalent_then_air" and packet.client_tick == 10):
                            seen.clear()
                            wire.emit(b.UpdateBlockPacket(
                                pos=b.BlockPos(x=covered[0], y=covered[1], z=covered[2]),
                                runtime_id=_AIR if fault == "air" or packet.client_tick == 10 else dirt,
                                layer=1 if fault == "secondary" else 0))
                            await seen.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                count = 68 if fault == "equivalent" else 10 if fault == "equivalent_then_air" else 6
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", count, None))
                self.assertEqual(result.reason, "effect_unobserved" if count == 68 else "terrain_cell_changed")
                if count == 68:
                    self.assertIsNone(result.terrain_update)
                else:
                    update = result.terrain_update
                    self.assertEqual(update.position, covered)
                    self.assertEqual(update.layer, 1 if fault == "secondary" else 0)
                    if fault != "secondary":
                        self.assertEqual(update.before.runtime_id, dirt if fault == "equivalent_then_air" else grass)
                    self.assertEqual(update.after.runtime_id, dirt if fault == "secondary" else _AIR)
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.SubChunkRequestPacket],
                                 [p.encode(plan.query.packet(p))])
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket],
                                 [p.encode(frame.packet(p, i)) for i, frame in enumerate(frames[:count], 1)])
                await bot.close()

    async def test_two_drops_accept_only_unique_ordinary_floor_members(self):
        from unittest.mock import patch

        grass = _lookup_state_ids("minecraft:grass_block", {})[1]
        dirt = _lookup_state_ids("minecraft:dirt", {})[1]
        cells = tuple((3, y, z + 3) for z, y in enumerate((70, 70, 69, 69, 69, 68, 68, 68)))
        near_drop, other, air_halo = (2, 68, 5), (4, 69, 3), (2, 71, 3)
        solids = ({(x, yy, z) for x, y, z in cells for yy in range(67, y)}
                  | {near_drop})
        for fault in ("batch_reverse", "batch_two", "mixed", "duplicate", "secondary",
                      "actor_message", "actor_identity", "same_state", "unproved",
                      "early", "single_reverse_then_change"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                holes = frozenset(pos for pos in plan.query.owners if pos[1] == 69 and pos not in solids)
                response = dry_reply(p, plan, solid_runtime=dirt, floor_holes=holes,
                                     extra_obstacles=solids, material=(other, grass))
                route, frames = plan.compile(p, p.encode(response))
                self.assertEqual((route.cells, len(frames)), (cells, 61))
                pos = lambda cell: b.BlockPos(x=cell[0], y=cell[1], z=cell[2])

                def member(cell, runtime, **metadata):
                    return b.UpdateSubChunkNetworkBlockInfo(pos=pos(cell), runtime_id=runtime, **metadata)

                normal = member(near_drop, grass)
                self.assertEqual((normal.message, int(normal.entity_unique_id)),
                                 (b.ActorBlockSyncMessage.MessageId.NONE, 0))
                standards, extras = [normal], []
                if fault == "batch_two":
                    standards.append(member(other, dirt))
                elif fault == "mixed":
                    standards.append(member(other, _AIR))
                elif fault == "duplicate":
                    standards.append(member(near_drop, grass))
                elif fault == "secondary":
                    extras.append(member(near_drop, _AIR))
                elif fault == "actor_message":
                    standards = [member(near_drop, grass, message=b.ActorBlockSyncMessage.MessageId.CREATE)]
                elif fault == "actor_identity":
                    standards = [member(near_drop, grass, entity_unique_id=9)]
                elif fault == "same_state":
                    standards = [member(near_drop, dirt)]
                elif fault == "unproved":
                    standards = [member(air_halo, grass)]
                elif fault == "early":
                    standards = [member(other, dirt)]
                batch = b.UpdateSubChunkBlocksPacket(
                    sub_chunk_block_position=b.BlockPos(x=0, y=64, z=0),
                    blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=standards, extras=extras))
                seen = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: seen.set()
                    if raw.packet_id in (b.UpdateBlockPacket.ID, b.UpdateSubChunkBlocksPacket.ID) else None)
                clock = _VirtualInputClock()

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "early":
                            wire.emit(batch)
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 39:
                        seen.clear()
                        wire.emit(b.UpdateBlockPacket(pos=pos(near_drop), runtime_id=grass)
                                  if fault == "single_reverse_then_change" else batch)
                        await seen.wait()
                    elif (type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 45
                          and fault == "single_reverse_then_change"):
                        seen.clear()
                        wire.emit(b.UpdateBlockPacket(pos=pos(near_drop), runtime_id=_AIR))
                        await seen.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                count = (61 if fault in ("batch_reverse", "batch_two") else 0 if fault == "early"
                         else 45 if fault == "single_reverse_then_change" else 39)
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", count, None))
                self.assertEqual(result.reason, "effect_unobserved" if count == 61 else "terrain_cell_changed")
                if count == 61:
                    self.assertIsNone(result.terrain_update)
                elif fault != "early":
                    update = result.terrain_update
                    expected = other if fault == "mixed" else air_halo if fault == "unproved" else near_drop
                    self.assertEqual((update.position, update.layer), (expected, 0))
                    before = grass if fault in ("mixed", "single_reverse_then_change") else _AIR if fault == "unproved" else dirt
                    after = _AIR if fault in ("mixed", "single_reverse_then_change") else dirt if fault == "same_state" else grass
                    self.assertEqual((update.before.runtime_id, update.after.runtime_id), (before, after))
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.SubChunkRequestPacket],
                                 [p.encode(plan.query.packet(p))])
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket],
                                 [p.encode(frame.packet(p, i)) for i, frame in enumerate(frames[:count], 1)])
                await bot.close()

    async def test_same_xz_composed_level_watches_intermediate_height(self):
        from unittest.mock import patch

        cells = tuple((3, y, z + 3) for z, y in enumerate((70, 70, 71, 71, 70, 70, 70)))
        for fault in ("clean", "dirty", "promoted_edit"):
            with self.subTest(fault=fault):
                bot, wire, plan, response, goal = await self.make_bot(unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                raw = p.encode(response)
                budget = DryWorkBudget()
                with self.assertRaises(NoDryRoute) as refused:
                    plan.compile(p, raw, work_budget=budget)
                route, frames = plan.compile_composed_level(
                    p, raw, max_frames=160, dirty=frozenset(), work_budget=budget,
                    max_attempts=refused.exception.composed_level_attempts)
                self.assertEqual(route.cells, cells)
                self.assertIsNotNone(plan.corridor_query)
                critical = (3, 73, 5)
                self.assertIn(critical, plan.single_dependencies(route) - plan.read_stages[0].required_owners)
                edit = b.UpdateBlockPacket(pos=b.BlockPos(x=critical[0], y=critical[1], z=critical[2]))
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == type(edit).ID else None)
                clock = _VirtualInputClock()

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "dirty":
                            wire.emit(edit, response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 1 and fault == "promoted_edit":
                        wire.emit(edit)
                        await observed.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    outcome = await bot.navigate(goal, timeout=5)
                expected = len(frames) if fault == "clean" else 1 if fault == "promoted_edit" else 0
                self.assertEqual((outcome.status, outcome.frames, outcome.stand_position),
                                 ("unknown", expected, None))
                if fault == "clean":
                    self.assertEqual(outcome.reason, "effect_unobserved")
                elif fault == "promoted_edit":
                    self.assertEqual(outcome.reason, "terrain_cell_changed")
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.SubChunkRequestPacket],
                                 [p.encode(plan.query.packet(p))])
                self.assertEqual([p.encode(packet) for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket],
                                 [p.encode(frame.packet(p, i)) for i, frame in enumerate(frames[:expected], 1)])
                await bot.close()

    async def test_fixed_opening_geometry_reuses_original_read_for_dynamic_side_cut(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        ready = (3.5, 85.62001037597656, 11.5)
        for fault in ("none", "dirty", "missing", "no_side", "unpublished", "frame_budget", "motion_limit"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(
                    staged_goal=(3, 56), opening_ready=ready,
                    unit_columns=((0, 0), (0, 1)) if fault == "unpublished" else None)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                reader, owner = bot.packets._reader_task, bot.packets._input_owner
                clock = _VirtualInputClock()
                cuts, handoffs = [], []
                first_epoch = None

                async def on_send(packet):
                    nonlocal first_epoch
                    self.assertIs(bot.packets._reader_task, reader)
                    self.assertIs(bot.packets._input_owner, owner)
                    if type(packet) is b.SubChunkRequestPacket:
                        query = driver._query
                        self.assertEqual(p.encode(packet), p.encode(query.packet(p)))
                        self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                        cuts.append(query)
                        if len(cuts) == 1:
                            self.assertEqual(query, plan.stages[0].query)
                            first_epoch = driver._reads[0][1]
                        else:
                            self.assertIs(driver._reads[0][0], cuts[0])
                            self.assertEqual(driver._reads[0][1], first_epoch)
                            previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                            self.assertEqual((previous.move.y, previous.pos_delta.x,
                                              previous.pos_delta.y, previous.pos_delta.z), (0., 0., 0., 0.))
                            handoffs.append(previous.client_tick)
                        obstacle = (3, 84, 30) if len(cuts) == 1 and fault != "motion_limit" else None
                        wall = (frozenset((x, 84, 30) for x in range(16))
                                if len(cuts) == 1 and fault == "no_side" else frozenset())
                        response = dry_reply(p, SimpleNamespace(query=query, start=plan.start),
                                             obstacle=obstacle, extra_obstacles=wall)
                        if len(cuts) == 1 and fault == "missing":
                            response.sub_chunk_data = response.sub_chunk_data[:-1]
                        if len(cuts) == 1 and fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=84, z=30)))
                        wire.emit(response)

                wire.on_send = on_send
                ticks = 20 if fault in ("frame_budget", "motion_limit") else 320
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=ticks, timeout=30)
                self.assertEqual((result.status, result.stand_position), ("unknown", None))
                inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                if fault == "none":
                    self.assertTrue(driver._dynamic)
                    self.assertEqual(result.reason, "effect_unobserved")
                    self.assertGreaterEqual(len(cuts), 2)
                    self.assertEqual(handoffs[0], 105)
                    self.assertLess(hypot(inputs[104].pos.x - 2.5, inputs[104].pos.z - 30.5), .12)
                    self.assertLess(hypot(inputs[-1].pos.x - 3.5, inputs[-1].pos.z - 56.5), .12)
                    self.assertEqual([q.client_tick for q in inputs], list(range(1, result.frames + 1)))
                    self.assertLessEqual(sum(len(q.owners) for q in cuts), 4096)
                else:
                    self.assertEqual((result.frames, len(inputs), len(cuts)), (0, 0, 1))
                    self.assertNotEqual(result.reason, "effect_unobserved")
                    if fault in ("dirty", "missing", "unpublished", "motion_limit"):
                        self.assertFalse(driver._dynamic)
                self.assertIs(driver.reader, reader)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_dynamic_nonaxial_original_reader_and_disjoint_neutral_cuts(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        bot, wire, _, _, goal = await self.make_bot(
            dynamic_goal=(5, 35), dynamic_columns=((0, 0), (0, 1), (0, 2)))
        p, b = bot.protocol, bot.protocol.binding
        driver = bot._owned_dry_session
        reader, owner = bot.packets._reader_task, bot.packets._input_owner
        with self.assertRaises(ValueError):
            DryActionPlan.from_opening(driver.opening.ready, driver.opening.look, goal)
        clock = _VirtualInputClock()
        cuts, entries, handoffs, reads, completions = [], [], [], [], []

        async def on_send(packet):
            self.assertIs(bot.packets._reader_task, reader)
            self.assertIs(bot.packets._input_owner, owner)
            if type(packet) is b.SubChunkRequestPacket:
                query = driver._query
                self.assertEqual(p.encode(packet), p.encode(query.packet(p)))
                self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                cuts.append(query)
                reads.append(clock.now_ns)
                if len(cuts) > 1:
                    previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                    self.assertEqual((previous.move.y, previous.pos_delta.x,
                                      previous.pos_delta.y, previous.pos_delta.z), (0., 0., 0., 0.))
                    handoffs.append(previous.client_tick)
                wire.emit(dry_reply(p, SimpleNamespace(query=query, start=(3, 84, 3))))
            elif type(packet) is b.PlayerAuthInputPacket:
                entries.append(clock.now_ns)
                if packet.client_tick in (72, 152):
                    clock.advance(7_000_000, publish=False)
                completions.append(clock.now_ns)

        wire.on_send = on_send
        with (patch.object(bot._session, "clock", clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
              patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
            result = await bot.navigate(goal, ticks=400, timeout=30)
        self.assertEqual((result.status, result.reason, result.stand_position),
                         ("unknown", "effect_unobserved", None))
        self.assertEqual(len(cuts), 3)
        self.assertEqual((result.frames, handoffs), (182, [72, 152]))
        self.assertLessEqual(sum(len(q.owners) for q in cuts), 4096)
        inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        self.assertEqual([packet.client_tick for packet in inputs], list(range(1, result.frames + 1)))
        self.assertTrue(all(not q.move.y for q in inputs[:4]))
        self.assertTrue(all(inputs[i].move.y > 0. for i in handoffs))
        self.assertTrue(all(b-a >= TICK_PERIOD_NS for a, b in zip(entries, entries[1:])))
        for j, handoff in enumerate(handoffs, 1):
            self.assertEqual(reads[j], completions[handoff - 1])
            self.assertGreaterEqual(entries[handoff] - completions[handoff - 1],
                                    4 * TICK_PERIOD_NS)
        self.assertLess(hypot(inputs[-1].pos.x - 5.5, inputs[-1].pos.z - 35.5), .12)
        self.assertEqual(inputs[-1].move.y, 0.)
        self.assertIs(driver.reader, reader)
        self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
        self.assertIsNotNone(bot._movement)
        self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
        await bot.close()

    async def test_dynamic_gravity_halo_reproves_registered_cuts(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        opening = (7.5, 68.62001037597656, 3.5)
        material = _lookup_state_ids("minecraft:gravel", {})[1]
        halos = {(8,66,4), (5,66,15), (5,66,34)}
        bases = {(x,y-1,z) for x,y,z in halos}
        first_base = (8,65,4)
        baseline = None
        for fault in ("air", None, "missing", "wet", "dirty", "changed"):
            with self.subTest(fault=fault):
                bot, wire, _, _, goal = await self.make_bot(
                    dynamic_goal=(6,35), dynamic_columns=((0,0),(0,1),(0,2)), opening_ready=opening)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                cuts, handoffs = [], []
                watched = set()
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query = driver._query
                        self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                        cuts.append(query)
                        if len(cuts) > 1:
                            previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                            self.assertEqual((previous.move.y, previous.pos_delta.x,
                                              previous.pos_delta.y, previous.pos_delta.z), (0.,0.,0.,0.))
                            handoffs.append(previous.client_tick)
                        fixture = SimpleNamespace(query=query, start=(7,67,3))
                        if fault == "air":
                            wire.emit(dry_reply(p, fixture))
                            return
                        plants = {pos: _STONE for pos in query.owners if pos[1] == 66}
                        plants.update({pos:material for pos in halos & query.owners})
                        reply = sand_reply(p, fixture, depth=1, plants=plants,
                                           actor=first_base if fault == "missing" else None,
                                           wet=first_base if fault == "wet" else None)
                        if fault == "dirty" and len(cuts) == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=8,y=65,z=4)), reply)
                        else:
                            wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        watched.update(driver._watched_owners & bases)
                        if fault == "changed" and packet.client_tick == 1:
                            self.assertIn(first_base, driver._watched_owners)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=8,y=65,z=4)))
                            await observed.wait()

                wire.on_send = on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result = await bot.navigate(goal,ticks=400,timeout=30)
                self.assertEqual((result.status,result.stand_position),("unknown",None))
                if fault in ("air", None):
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertGreaterEqual(len(cuts),2)
                    self.assertLessEqual(sum(len(q.owners) for q in cuts),4096)
                    inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                    self.assertLess(hypot(inputs[-1].pos.x-6.5,inputs[-1].pos.z-35.5),.12)
                    if fault == "air":
                        baseline = tuple(q.keys for q in cuts)
                    else:
                        self.assertEqual(tuple(q.keys for q in cuts), baseline)
                        self.assertEqual(watched,bases)
                else:
                    self.assertEqual(result.frames, 1 if fault == "changed" else 0)
                    self.assertEqual(len(cuts),1)
                    if fault == "changed":
                        self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()

    async def test_dynamic_near_goal_finishes_in_observed_region_before_center_cut(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        goal = NearXZGoal((5, 35), 8)
        bot, wire, _, _, _ = await self.make_bot(
            dynamic_goal=goal.position, dynamic_columns=((0, 0), (0, 1), (0, 2)))
        p, b = bot.protocol, bot.protocol.binding
        driver = bot._owned_dry_session
        reader, owner = bot.packets._reader_task, bot.packets._input_owner
        clock = _VirtualInputClock()
        cuts = []

        async def on_send(packet):
            self.assertIs(bot.packets._reader_task, reader)
            self.assertIs(bot.packets._input_owner, owner)
            if type(packet) is b.SubChunkRequestPacket:
                query = driver._query
                self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                if cuts:
                    previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                    self.assertEqual((previous.move.y, previous.pos_delta.x,
                                      previous.pos_delta.y, previous.pos_delta.z), (0., 0., 0., 0.))
                cuts.append(query)
                wire.emit(dry_reply(p, SimpleNamespace(query=query, start=(3, 84, 3))))

        wire.on_send = on_send
        with (patch.object(bot._session, "clock", clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
              patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
            result = await bot.navigate(goal, ticks=400, timeout=30)
        self.assertEqual((result.status, result.reason, result.stand_position),
                         ("unknown", "effect_unobserved", None))
        self.assertEqual(len(cuts), 2)
        self.assertLessEqual(sum(len(q.owners) for q in cuts), 4096)
        inputs = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        self.assertEqual(result.frames, len(inputs))
        self.assertEqual([packet.client_tick for packet in inputs], list(range(1, result.frames + 1)))
        final = inputs[-1]
        from math import floor

        column = floor(final.pos.x), floor(final.pos.z)
        self.assertTrue(goal._contains_column(column))
        self.assertNotEqual(column, goal.position)
        self.assertEqual((final.move.y, final.pos_delta.x, final.pos_delta.y, final.pos_delta.z),
                         (0., 0., 0., 0.))
        self.assertIsNone(bot.position_observation)

    async def test_adjacent_elbow_observation_waits_for_first_neutral_cut(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from endpilot._navigation_frontier import initial_frontier
        from test_navigation_unit_height import _terrain_reply

        goal = NearXZGoal((12,16),2)
        opening = (.5,72.62001037597656,.5)
        cut = initial_frontier(opening,(0.,0.),goal)
        columns = tuple(sorted({(x,z) for x,y,z in cut.query.keys} | {(0,1)}))
        bot,wire,*_ = await self.make_bot(dynamic_goal=goal.position,opening_ready=opening,
                                         dynamic_columns=columns)
        driver = bot._owned_dry_session
        p,b = bot.protocol,bot.protocol.binding
        cuts,handoff = [],[]
        async def send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                q = driver._query
                cuts.append(q)
                if len(cuts)==2:
                    inputs = [e for e in wire.sent if type(e) is b.PlayerAuthInputPacket]
                    handoff.append(len(inputs))
                    self.assertEqual((inputs[-1].move.y,inputs[-1].pos_delta.z),(0.,0.))
                wire.emit(_terrain_reply(p,SimpleNamespace(query=q),
                                          {pos for pos in q.owners if pos[1]<71}))
            elif type(packet) is b.PlayerAuthInputPacket and len(cuts)==1:
                self.assertFalse(cut.turn_owners & driver._watched_owners)
        wire.on_send = send
        clock = _VirtualInputClock()
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result = await bot.navigate(goal,ticks=240,timeout=8)
        self.assertEqual((result.frames,result.reason,handoff),(150,"effect_unobserved",[86]))
        self.assertIsNone(result.stand_position)
        self.assertEqual([len(q.owners) for q in cuts],[1494,864])
        self.assertTrue(set(cuts[0].keys).isdisjoint(cuts[1].keys))
        await bot.close()

    async def test_dynamic_near_goal_finishes_on_backed_sand_in_first_registered_cut(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from endpilot._navigation_frontier import initial_frontier, finish_near_frontier

        goal = NearXZGoal((35, 10), 22)
        for fault in ("ordinary", None, "missing", "wet", "wrong", "dirty", "changed", "cross"):
            with self.subTest(fault=fault):
                y = 65 if fault == "cross" else 67
                opening = (12.5, y + 1.62001037597656, 8.5)
                bot, wire, _, _, _ = await self.make_bot(dynamic_goal=goal.position,
                    dynamic_columns=((0, 0),), opening_ready=opening)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                deep = (12, y - 2, 8)
                with self.assertRaises(ValueError):
                    DryActionPlan.from_opening(opening, (0., 0.), goal)
                cut = initial_frontier(opening, (0., 0.), goal)
                query = cut.query
                self.assertEqual(query.keys, ((0, 4, 0),))
                plan = SimpleNamespace(query=query, start=cut.start)
                if fault == "ordinary":
                    response = dry_reply(p, plan)
                else:
                    response = sand_reply(p, plan, depth=1, actor=deep if fault == "missing" else None,
                                          wet=deep if fault == "wet" else None,
                                          plants={deep: _STONE} if fault == "wrong" else None)
                rows = query.decode(p, p.encode(response))

                def finish(view, *, sand=None):
                    return finish_near_frontier(view, goal, cut.start, opening, (0., 0.),
                                                terminal=None, forward_history=(), budget=DryWorkBudget(),
                                                max_frames=160, sand_registered=sand)

                if fault == "ordinary":
                    expected = finish(rows)
                    self.assertIsNotNone(expected)
                else:
                    self.assertIsNone(finish(rows))
                    tested = ({pos: row for pos, row in rows.items() if pos != deep}
                              if fault == "dirty" else rows)
                    expected = finish(tested, sand=query.owners)
                if fault in (None, "changed"):
                    self.assertEqual((len(expected.frames), len(expected.route.sand_dependencies)), (32, 42))
                    self.assertIn(deep, expected.dependencies)
                    self.assertTrue(goal._contains_column(expected.route.cells[-1][::2]))
                elif fault != "ordinary":
                    self.assertIsNone(expected)
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(driver._query, query)
                        if fault == "dirty":
                            self.assertIn(deep, driver._registered_owners)
                            self.assertNotIn(deep, driver._watched_owners)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=12, y=y-2, z=8)), response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIsNotNone(expected)
                        self.assertTrue(expected.dependencies <= driver._watched_owners)
                        if fault == "changed" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=12, y=y-2, z=8)))
                            await observed.wait()

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                count = 1 if fault == "changed" else len(expected.frames) if expected is not None else 0
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", count, None))
                if fault in (None, "ordinary"):
                    self.assertEqual(result.reason, "effect_unobserved")
                elif fault == "changed":
                    self.assertEqual(result.reason, "terrain_cell_changed")
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket],
                                 [p.encode(query.packet(p))])
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(expected.frames[:count], 1)]
                                 if expected is not None else [])
                await bot.close()

    async def test_dynamic_near_goal_does_not_expand_on_unavailable_scope(self):
        from types import SimpleNamespace

        for goal, announced, expected_reads in (
                (NearXZGoal((3, 35), 1), ((0, 0),), 0),
                (NearXZGoal((5, 35), 40), ((0, 0),), 0),
                (NearXZGoal((5, 35), 8), ((0, 0),), 1)):
            with self.subTest(goal=goal):
                bot, wire, _, _, _ = await self.make_bot(
                    dynamic_goal=goal.position, dynamic_columns=announced)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(dry_reply(p, SimpleNamespace(query=driver._query, start=(3, 84, 3))))

                wire.on_send = on_send
                result = await bot.navigate(goal, ticks=400, timeout=4)
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", 0, None))
                self.assertNotEqual(result.reason, "effect_unobserved")
                self.assertEqual(sum(type(packet) is b.SubChunkRequestPacket for packet in wire.sent),
                                 expected_reads)
                self.assertFalse(any(type(packet) is b.PlayerAuthInputPacket for packet in wire.sent))
                await bot.close()

    async def test_dynamic_frontier_refuses_dirty_unknown_and_lost_authority(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import patch
        from endpilot._navigation_frontier import propose_frontier

        for fault in ("unpublished", "unknown", "dirty", "correction",
                      "lost_future", "old_edit", "old_reply", "budget", "frame_budget",
                      "dwell_correction", "dwell_old_edit", "dwell_deadline"):
            with self.subTest(fault=fault):
                columns = ((0, 0),) if fault == "unpublished" else ((0, 0), (0, 1), (0, 2))
                bot, wire, _, _, goal = await self.make_bot(
                    dynamic_goal=(5, 35), dynamic_columns=columns)
                b = bot.protocol.binding
                p = bot.protocol
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                raw_responses = []
                observed = asyncio.Event()

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query = driver._query
                        response = dry_reply(p, SimpleNamespace(query=query, start=(3, 84, 3)),
                                             missing_floor=(3, 83, 3) if fault == "unknown" else None)
                        raw_responses.append(response)
                        if len(raw_responses) == 1 and fault == "dirty":
                            wire.emit(*(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=83, z=14))
                                        for x in range(1, 6)), response)
                        elif len(raw_responses) == 2 and fault == "old_edit":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=83, z=3)), response)
                        elif len(raw_responses) == 2 and fault == "old_reply":
                            wire.emit(raw_responses[0], response)
                        else:
                            wire.emit(response)
                        if len(raw_responses) == 2 and fault == "dwell_deadline":
                            # A synthetic deadline shorter than the remaining
                            # settle fence must not authorize a second program.
                            driver._deadline = asyncio.get_running_loop().time() + .15
                        if len(raw_responses) == 2 and fault in ("dwell_correction", "dwell_old_edit"):
                            async def invalidate_during_settle():
                                clock.on_sleep = None
                                observed.clear()
                                if fault == "dwell_correction":
                                    wire.emit(b.CorrectPlayerMovePredictionPacket())
                                else:
                                    wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=83, z=3)))
                                await observed.wait()
                            clock.on_sleep = invalidate_during_settle
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick == 1:
                        if fault == "correction":
                            wire.emit(b.CorrectPlayerMovePredictionPacket())
                            await observed.wait()
                        elif fault == "lost_future":
                            wire.emit(b.NetworkChunkPublisherUpdatePacket(
                                position=b.BlockPos(x=3, y=84, z=3), radius=0))
                            await observed.wait()

                def observe(raw):
                    if raw.packet_id in (b.CorrectPlayerMovePredictionPacket.ID,
                                         b.NetworkChunkPublisherUpdatePacket.ID,
                                         b.UpdateBlockPacket.ID):
                        observed.set()

                bot.packets.subscribe_raw(observe)
                wire.on_send = on_send

                def oversized_proposal(*args, **kwargs):
                    # Even a faulty pure proposer cannot enlarge an actual
                    # action's cumulative registered scope at the read cut.
                    proposal = propose_frontier(*args, **kwargs)
                    if fault != "budget":
                        return proposal
                    x, y, z = proposal.next_query.keys[0]
                    oversized = SectionQuery(frozenset(
                        (a, h, c) for a in range(x * 16, x * 16 + 16)
                        for h in range(y * 16, y * 16 + 16)
                        for c in range(z * 16, z * 16 + 16)))
                    return replace(proposal, next_query=oversized)

                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch("endpilot._navigation_owned_session.propose_frontier", new=oversized_proposal)):
                    result = await bot.navigate(goal, ticks=10 if fault == "frame_budget" else 400, timeout=30)
                expected = (72 if fault in ("old_edit", "old_reply", "dwell_correction", "dwell_old_edit", "dwell_deadline") else
                            1 if fault in ("correction", "lost_future") else 0)
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", expected, None))
                self.assertNotEqual(result.reason, "effect_unobserved")
                if fault in ("old_edit", "old_reply", "correction", "lost_future", "budget",
                             "dwell_correction", "dwell_old_edit", "dwell_deadline"):
                    self.assertEqual(result.reason, {
                        "old_edit": "terrain_cell_changed", "old_reply": "terrain_receipt_replaced",
                        "correction": "navigation_prediction_corrected",
                        "lost_future": "terrain_publication_lost",
                        "budget": "frontier_scope_unavailable",
                        "dwell_correction": "navigation_prediction_corrected",
                        "dwell_old_edit": "terrain_cell_changed",
                        "dwell_deadline": "input_budget"}[fault])
                reads = [q for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual(len(reads), 2 if fault in ("old_edit", "old_reply", "dwell_correction", "dwell_old_edit", "dwell_deadline") else 1)
                self.assertLessEqual(len(driver._registered_owners), 4096)
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_dynamic_second_cut_uses_only_proved_single_drop(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from test_navigation_unit_height import _terrain_reply
        from endpilot._navigation_frontier import propose_frontier

        for fault in (None, "missing_runout", "dirty_runout", "ambiguous_lip",
                      "correction", "promoted_dirty", "rise", "consecutive_drop", "level_budget"):
            with self.subTest(fault=fault):
                bot, wire, _, _, goal = await self.make_bot(
                    dynamic_goal=(5, 35), dynamic_columns=((0, 0), (0, 1), (0, 2)))
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                reader, owner = bot.packets._reader_task, bot.packets._input_owner
                clock = _VirtualInputClock()
                cuts, entries, handoffs = [], [], []
                drop_attempts = []
                observed = asyncio.Event()

                def observe(raw):
                    if raw.packet_id in (b.UpdateBlockPacket.ID, b.CorrectPlayerMovePredictionPacket.ID):
                        observed.set()

                bot.packets.subscribe_raw(observe)

                async def on_send(packet):
                    self.assertIs(bot.packets._reader_task, reader)
                    self.assertIs(bot.packets._input_owner, owner)
                    if type(packet) is b.SubChunkRequestPacket:
                        query = driver._query
                        self.assertEqual(p.encode(packet), p.encode(query.packet(p)))
                        self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                        cuts.append(query)
                        index = len(cuts) - 1
                        if index:
                            previous = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                            self.assertEqual((previous.move.y, previous.pos_delta.x,
                                              previous.pos_delta.y, previous.pos_delta.z), (0., 0., 0., 0.))
                            handoffs.append(previous.client_tick)
                        solids = set()
                        for x, y, z in query.owners:
                            if index == 0:
                                top = 83
                            elif index == 1:
                                if fault == "rise":
                                    top = 84
                                elif fault == "level_budget" or (fault == "ambiguous_lip" and z <= 16):
                                    top = 83
                                else:
                                    top = 82
                            else:
                                top = 81 if fault == "consecutive_drop" else 82
                            if y <= top or (index == 1 and fault != "level_budget"
                                            and x == 5 and 24 <= z <= 30 and 83 <= y <= 85):
                                if not (index == 1 and fault == "missing_runout" and y == 82 and z == 17):
                                    solids.add((x, y, z))
                        response = _terrain_reply(p, SimpleNamespace(query=query), solids)
                        if index == 1 and fault == "dirty_runout":
                            changed = (b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=82, z=17))
                                       for x in range(2, 9))
                            wire.emit(*changed, response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)
                        if packet.client_tick == 73 and fault in ("correction", "promoted_dirty"):
                            observed.clear()
                            if fault == "promoted_dirty":
                                self.assertIn((5, 82, 17), driver._watched_owners)
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=82, z=17)))
                            else:
                                wire.emit(b.CorrectPlayerMovePredictionPacket())
                            await observed.wait()

                def observe_proposal(*args, **kwargs):
                    drop_attempts.append(kwargs.get("resume_drop", False))
                    return propose_frontier(*args, **kwargs)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch("endpilot._navigation_owned_session.propose_frontier", new=observe_proposal)):
                    result = await bot.navigate(goal, ticks=80 if fault == "level_budget" else 400,
                                                timeout=30)
                expected = (219 if fault is None else 182 if fault == "consecutive_drop"
                            else 73 if fault in ("correction", "promoted_dirty") else 72)
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", expected, None))
                self.assertEqual(len(cuts), 3 if fault in (None, "consecutive_drop") else 2)
                inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual([q.client_tick for q in inputs], list(range(1, expected + 1)))
                self.assertTrue(all(b-a >= TICK_PERIOD_NS for a, b in zip(entries, entries[1:])))
                self.assertLessEqual(sum(len(q.owners) for q in cuts), 4096)
                if fault is None:
                    self.assertEqual(result.reason, "effect_unobserved")
                    self.assertEqual(handoffs, [72, 182])
                    self.assertTrue(inputs[72].move.y > 0. and inputs[182].move.y > 0.)
                    self.assertTrue(any(q.pos_delta.y < 0. for q in inputs[72:182]))
                    self.assertAlmostEqual(inputs[181].pos.y, inputs[71].pos.y - 1., places=5)
                    self.assertAlmostEqual(inputs[-1].pos.y, inputs[181].pos.y, places=5)
                    self.assertLess(hypot(inputs[-1].pos.x - 5.5, inputs[-1].pos.z - 35.5), .12)
                    self.assertTrue(any(q.rot.y != inputs[72].rot.y and q.move.y > 0.
                                        for q in inputs[90:182]))
                else:
                    self.assertNotEqual(result.reason, "effect_unobserved")
                    if fault == "level_budget":
                        self.assertTrue(drop_attempts and not any(drop_attempts))
                    if fault in ("correction", "promoted_dirty"):
                        self.assertEqual(result.reason, "navigation_prediction_corrected"
                                         if fault == "correction" else "terrain_cell_changed")
                self.assertIs(driver.reader, reader)
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    async def test_single_cut_sand_backing_registered_and_watched(self):
        from unittest.mock import patch

        from endpilot._navigation_sections import SectionQuery

        cells = tuple((3, 88, z) for z in range(3, 7))
        deep, halo = (3, 82, 4), (2, 88, 4)
        cases = (("xz", None), ("foot", None), ("xz", "unsupported"),
                 ("xz", "dirty"), ("xz", "changed"), ("xz", "duplicate"),
                 ("xz", "correction"))
        cases += tuple(("combo", fault) for fault in (
            None, "body", "missing_halo", "wet_halo", "unsupported", "dirty",
            "dirty_halo", "changed", "changed_halo"))
        for kind, fault in cases:
            with self.subTest(kind=kind, fault=fault):
                bot, wire, plan, _, goal = await self.make_bot(
                    unit_route=cells, xz_height=kind != "foot")
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                plants = {}
                if kind == "combo":
                    plants = {halo: 4209375573, (4, 88, 5): 1208577191, (2, 88, 6): 935230755}
                    if fault == "body":
                        plants[3, 88, 4] = 1208577191
                response = sand_reply(p, plan, plants=plants,
                                      unsupported=deep if fault == "unsupported" else None,
                                      wet=halo if fault == "wet_halo" else None,
                                      actor=halo if fault == "missing_halo" else None)
                raw = p.encode(response)
                self.assertTrue(plan.sand_extra)
                self.assertIn(deep, plan.sand_extra)
                self.assertNotIn(deep, plan.read_stages[0].required_owners)
                ordinary = SectionQuery(plan.ordinary_owners)
                self.assertEqual(p.encode(ordinary.packet(p)), p.encode(plan.query.packet(p)))
                decoded = []
                original_decode = SectionQuery.decode

                def record_decode(query, protocol, reply):
                    decoded.append(len(query.owners))
                    return original_decode(query, protocol, reply)

                if fault not in ("unsupported", "body", "missing_halo", "wet_halo"):
                    route, frames = plan.compile(p, raw)
                    if kind == "combo":
                        self.assertEqual((route, frames), plan.compile(p, p.encode(sand_reply(p, plan))))
                    self.assertEqual(route.cells, cells)
                    self.assertEqual(len(frames), 24)
                    self.assertEqual(len(route.sand_dependencies), 108)
                    self.assertIn(deep, plan.single_dependencies(route))
                    self.assertTrue(route.sand_dependencies <= plan.query.owners)
                else:
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p, raw)
                    frames = ()

                observed = asyncio.Event()

                def observe(raw):
                    if raw.packet_id in (b.UpdateBlockPacket.ID, b.CorrectPlayerMovePredictionPacket.ID):
                        observed.set()

                bot.packets.subscribe_raw(observe)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertIn(deep, driver._registered_owners)
                        self.assertNotIn(deep, driver._watched_owners)
                        if fault in ("dirty", "dirty_halo"):
                            x, y, z = deep if fault == "dirty" else halo
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z)), response)
                        elif fault == "duplicate":
                            wire.emit(response, response)
                        else:
                            wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(deep, driver._watched_owners)
                        self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                        if kind == "combo":
                            self.assertTrue(plants.keys() <= driver._watched_owners)
                        if packet.client_tick == 1 and fault in ("changed", "changed_halo", "correction"):
                            if fault in ("changed", "changed_halo"):
                                x, y, z = deep if fault == "changed" else halo
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z)))
                            else:
                                wire.emit(b.CorrectPlayerMovePredictionPacket())
                            await observed.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch.object(SectionQuery, "decode", new=record_decode)):
                    result = await bot.navigate(goal, timeout=5)
                expected = 24 if fault is None else 1 if fault in ("changed", "changed_halo", "correction") else 0
                self.assertEqual((result.status, result.frames, result.stand_position),
                                 ("unknown", expected, None))
                requests = [p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual(requests, [p.encode(plan.query.packet(p))])
                inputs = [p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(inputs, [p.encode(frame.packet(p, i)) for i, frame in enumerate(frames[:expected], 1)])
                if fault is None:
                    self.assertEqual(result.reason, "effect_unobserved")
                    self.assertEqual(decoded[-1], len(plan.query.owners))
                    self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                elif fault in ("changed", "changed_halo", "dirty_halo", "correction", "duplicate"):
                    self.assertEqual(result.reason, {"changed": "terrain_cell_changed",
                                                     "changed_halo": "terrain_cell_changed",
                                                     "dirty_halo": "terrain_cell_changed",
                                                     "correction": "navigation_prediction_corrected",
                                                     "duplicate": "terrain_receipt_replaced"}[fault])
                else:
                    self.assertNotEqual(result.reason, "effect_unobserved")
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()

    def test_sand_registration_budget_keeps_ordinary_scope(self):
        plan = DryActionPlan.from_opening((3.5, 89.62001037597656, 3.5),
                                          (0., 0.), XZGoal((27, 27)))
        self.assertIsNone(plan.sand_extra)
        self.assertEqual(len(plan.query.owners), 3645)
        self.assertEqual(plan.ordinary_owners, plan.query.owners)
        self.assertEqual(plan.query.keys, ((0, 5, 0), (0, 5, 1), (1, 5, 0), (1, 5, 1)))

        # An ordinary route does not materialize its optional deeper rows.
        from unittest.mock import patch
        p = Protocol(2225)
        ordinary = DryActionPlan.from_opening((3.5, 89.62001037597656, 3.5),
                                               (0., 0.), XZGoal((3, 6)))
        self.assertTrue(ordinary.sand_extra)
        raw = p.encode(dry_reply(p, ordinary))
        decoded = []
        original_decode = SectionQuery.decode

        def record(query, protocol, reply):
            decoded.append(len(query.owners))
            return original_decode(query, protocol, reply)

        with patch.object(SectionQuery, "decode", new=record):
            route, frames = ordinary.compile(p, raw)
        self.assertEqual(decoded, [len(ordinary.base_owners or ordinary.ordinary_owners)])
        self.assertFalse(route.sand_dependencies)
        self.assertEqual(len(frames), 24)

    async def cancel_task(self, task):
        task.cancel()
        await __import__("asyncio").gather(task, return_exceptions=True)
