"""Stock 2259 paired ordinary ground-body observation and strict invalidation."""
from unittest import TestCase

from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks, BlockObservation
from endpilot.entities import Entities
from endpilot.bot import Bot
from endpilot.movement import Movement
from endpilot.protocol import Protocol

# Real same-session stock 2259 spawn and first grounded delta fields.
# The SDK decoder is exercised by re-encoding captured fields; the ray pose
# and negative transitions below are synthetic controls, not live interactions.
FEET = (6.586503982543945, -60., 2.009932518005371)
WIDTH = .8999999761581421
HEIGHT = 1.2999999523162842
FLAGS = (844459294588928, 33554432)
EYE = (FEET[0], -58.4, FEET[2] - 2.)
POSE = (EYE, (30., 0.))
FIRST_XZ = (6.586640357971191, 2.0095651149749756)
SECOND_XZ = (6.591953754425049, 2.0063552856445312)


class Wire:
    def __init__(self, protocol):
        self.protocol = Protocol(protocol)

    def subscribe_raw(self, callback):
        return lambda: None

    def subscribe_reader_end(self, callback):
        return lambda: None

    def _reader_end_result(self):
        return False, None


class Geometry2259(TestCase):
    def fixture(self, protocol=2259, *, verified=True, actor_type="minecraft:sheep",
                missing_flags=False, feet=FEET, size=(WIDTH,HEIGHT), flags=FLAGS, velocity=(0.,0.,0.)):
        wire = Wire(protocol)
        b = wire.protocol.binding
        actors = Entities(wire, own_runtime_id=1)
        blocks = object.__new__(Blocks)
        blocks._protocol = protocol
        blocks.packets = wire
        blocks._custom_blocks = False
        blocks.hashed_runtime_ids = True
        blocks._verified_vanilla_palette_protocol = protocol if verified else None
        blocks.dimension_id = 0
        stone = _hashes_for_name("minecraft:stone", protocol=protocol)[0]
        def observed(position, layer=0):
            if layer == 0 and position[1] == -61:
                return BlockObservation(position, stone, layer, False)
            return BlockObservation(position, None, layer, True)
        blocks.observed_block = observed
        data = [
            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=flags[0])),
            b.DataItemEntry(id=38, payload=b.DataItemFloatPayload(value=1.)),
            b.DataItemEntry(id=53, payload=b.DataItemFloatPayload(value=size[0])),
            b.DataItemEntry(id=54, payload=b.DataItemFloatPayload(value=size[1])),
        ]
        if not missing_flags:
            data.append(b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=flags[1])))
        spawn = b.AddActorPacket(runtime_id=2, entity_id=-4294967295,
                                 actor_type=actor_type, pos=b.Vec3(x=feet[0], y=feet[1], z=feet[2]),
                                 velocity=b.Vec3(x=velocity[0],y=velocity[1],z=velocity[2]),
                                 data=b.SynchedActorData.CopyableDataList(data=data))
        actors._on_packet(wire.protocol.encode(spawn))
        return wire, actors, blocks

    def delta(self, wire, actors, **overrides):
        b = wire.protocol.binding
        values = {"runtime_id":2, "is_on_ground":True, "rot_y":1}
        packet = b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(**(values | overrides)))
        actors._on_packet(wire.protocol.encode(packet))

    def test_reported_spawn_fields_then_known_grounded_rotation(self):
        for protocol in (2259,):
            with self.subTest(protocol=protocol):
                wire, actors, blocks = self.fixture(protocol)
                partial = actors.observed_entity_geometry(2, blocks)
                self.assertIsNotNone(partial)
                self.assertEqual((partial.reported_width, partial.reported_height, partial.reported_scale),
                                 (WIDTH, HEIGHT, 1.))
                self.assertEqual(partial.feet_position, FEET)
                self.assertIsNone(partial.bounding_box)  # no ground observation
                self.assertEqual(actors.entity_at_cursor(POSE, blocks, 3.).status, "unknown")
                self.delta(wire, actors)
                known = actors.observed_entity_geometry(2, blocks)
                self.assertEqual(known.position_reference, "feet")
                self.assertEqual(known.feet_position, FEET)
                self.assertIsNotNone(known.bounding_box)
                hit = actors.entity_at_cursor(POSE, blocks, 3.)
                self.assertEqual(hit.status, "hit")
                self.assertEqual(hit.entity.runtime_id, 2)
                for x,z in (FIRST_XZ, SECOND_XZ):
                    self.delta(wire, actors, new_position_x=x, new_position_z=z)
                    known = actors.observed_entity_geometry(2, blocks)
                    self.assertEqual(known.feet_position, (x, FEET[1], z))
                    self.assertIsNotNone(known.bounding_box)

    def test_position_force_and_airborne_changes_invalidate_2259(self):
        for changed in ({"new_position_y": FEET[1]}, {"new_position_y": -59.5},
                        {"force_move": True}, {"force_completion": True},
                        {"force_move_local_entity": True}, {"is_on_ground": False}):
            with self.subTest(changed=changed):
                wire, actors, blocks = self.fixture()
                self.delta(wire, actors)
                self.assertIsNotNone(actors.observed_entity_geometry(2, blocks).bounding_box)
                self.delta(wire, actors, **changed)
                # A later grounded rotation-only report cannot re-establish
                # an unverified position reference.
                self.delta(wire, actors)
                self.assertIsNone(actors.observed_entity_geometry(2, blocks).bounding_box)
                self.assertEqual(actors.entity_at_cursor(POSE, blocks, 3.).status, "unknown")

    def test_unknown_flags_or_unverified_palette_or_other_type_stay_unknown(self):
        wire, actors, blocks = self.fixture(missing_flags=True)
        self.delta(wire, actors)
        self.assertIsNone(actors.observed_entity_geometry(2, blocks).bounding_box)
        self.assertEqual(actors.entity_at_cursor(POSE, blocks, 3.).status, "unknown")
        for kwargs in ({"verified":False}, {"actor_type":"minecraft:skeleton"}):
            with self.subTest(kwargs=kwargs):
                wire, actors, blocks = self.fixture(**kwargs)
                self.delta(wire, actors)
                self.assertIsNone(actors.observed_entity_geometry(2, blocks))
                self.assertEqual(actors.entity_at_cursor(POSE, blocks, 3.).status, "unknown")

    def test_current_block_occlusion_and_missing_local_pose(self):
        wire, actors, blocks = self.fixture()
        self.delta(wire, actors)
        self.assertEqual(actors.entity_at_cursor(None, blocks, 3.).status, "unknown")
        old = blocks.observed_block
        stone = _hashes_for_name("minecraft:stone", protocol=2259)[0]
        def obstructed(position, layer=0):
            if layer == 0 and position == (6, -59, 1):
                return BlockObservation(position, stone, layer, False)
            return old(position, layer=layer)
        blocks.observed_block = obstructed
        result = actors.entity_at_cursor(POSE, blocks, 3.)
        self.assertNotEqual(result.status, "hit")

    def test_motion_adult_pose_and_unqualified_actor_are_not_guessed(self):
        for event in ("absolute", "nonidle_motion", "baby", "other_actor"):
            with self.subTest(event=event):
                wire, actors, blocks = self.fixture()
                self.delta(wire, actors)
                b = wire.protocol.binding
                if event == "absolute":
                    packet = b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                        runtime_id=2, pos=b.Vec3(x=FEET[0], y=FEET[1], z=FEET[2])))
                elif event == "nonidle_motion":
                    packet = b.SetActorMotionPacket(runtime_id=2, motion=b.Vec3(x=.1))
                elif event == "baby":
                    bit = int(b.ActorFlags.BABY)
                    fields = [b.DataItemEntry(id=0 if bit < 64 else 92,
                        payload=b.DataItemInt64Payload(value=FLAGS[bit // 64] | (1 << (bit % 64))))]
                    packet = b.SetActorDataPacket(id=2, packed_items=b.SynchedActorData.CopyableDataList(data=fields))
                else:
                    packet = b.AddActorPacket(runtime_id=3, entity_id=8, actor_type="minecraft:skeleton",
                                              pos=b.Vec3(x=.5, y=-60., z=1.5))
                actors._on_packet(wire.protocol.encode(packet))
                if event != "other_actor":
                    self.delta(wire, actors)
                    self.assertIsNone(actors.observed_entity_geometry(2, blocks).bounding_box)
                else:
                    self.assertIsNotNone(actors.observed_entity_geometry(2, blocks).bounding_box)
                self.assertEqual(actors.entity_at_cursor(POSE, blocks, 3.).status, "unknown")

    def test_explicit_input_source_replays_real_near_pose_without_ground(self):
        # Nearby real 2259 sheep and Respawn eye from separate close fixture.
        # A synthetic aimed direction and re-encoded fields isolate ray behavior.
        wire, actors, blocks = self.fixture(feet=(1.5, -60., .5))
        self.delta(wire, actors)
        b = wire.protocol.binding
        movement = Movement(wire, 1)
        movement._on_packet(wire.protocol.encode(b.RespawnPacket(
            runtime_id=1, state=b.PlayerRespawnState.READY_TO_SPAWN,
            pos=b.Vec3(x=.5, y=-58.37998962402344, z=.5))))
        movement.set_rotation(44., -90.)
        bot = object.__new__(Bot)
        bot._entities, bot._movement, bot._blocks, bot._player_state = actors, movement, blocks, None
        self.assertIsNone(movement.state.on_ground)
        self.assertEqual(bot.entity_at_cursor().status, "unknown")
        self.assertEqual(bot.entity_at_cursor(source="head").status, "unknown")
        # The real close control initially had only a column announcement;
        # simulate the same absent eye-cell observation, then actual air.
        old=blocks.observed_block
        blocks.observed_block=lambda position,layer=0: (None if position==(0,-59,0) else old(position,layer=layer))
        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
        blocks.observed_block=old
        hit = bot.entity_at_cursor(source="input")
        self.assertEqual((hit.status,hit.entity.runtime_id), ("hit",2))
        self.assertLess(hit.distance, 1.5)
        # Separate synthetic longer ray with a full block clearly in front
        # of the actor's expanded hit box, not a coincident entry.
        self.delta(wire,actors,new_position_x=2.5,new_position_z=.5)
        movement.set_rotation(26.,-90.)
        self.assertEqual(bot.entity_at_cursor(source="input").status,"hit")
        old=blocks.observed_block
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        def blocked(position,layer=0):
            if layer==0 and position==(1,-59,0):
                return BlockObservation(position,stone,layer,False)
            return old(position,layer=layer)
        blocks.observed_block=blocked
        self.assertNotEqual(bot.entity_at_cursor(source="input").status,"hit")
        blocks.observed_block=old
        actors._on_packet(wire.protocol.encode(b.AddActorPacket(runtime_id=3,entity_id=8,
            actor_type="minecraft:skeleton",pos=b.Vec3(x=10.,y=-60.,z=.5))))
        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
        actors._on_packet(wire.protocol.encode(b.RemoveActorPacket(entity_id=8)))
        self.assertEqual(bot.entity_at_cursor(source="input").status,"hit")
        with self.assertRaisesRegex(ValueError, "source"):
            bot.entity_at_cursor(source="other")
        # Current pose invalidation or unresolved local external motion cannot
        # use the previous input eye. No test updates observed_ground.
        movement._ray_pose_current = False
        self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")
        movement._ray_pose_current = True
        movement._on_packet(wire.protocol.encode(b.SetActorMotionPacket(runtime_id=1,motion=b.Vec3(x=.1))))
        self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")
        self.assertIsNone(movement.state.on_ground)

    def test_known_drop_is_only_an_uncertain_envelope(self):
        for z,expected in ((8.,"hit"),(FEET[2]-.8,"unknown")):
            with self.subTest(z=z):
                wire,actors,blocks=self.fixture()
                self.delta(wire,actors)
                b=wire.protocol.binding
                data=[b.DataItemEntry(id=k,payload=b.DataItemFloatPayload(value=v))
                      for k,v in ((38,1.),(53,.25),(54,.25))]
                item=b.SerializedNetworkItemStackDescriptor(id=1,stack_size=1)
                actors._on_packet(wire.protocol.encode(b.AddItemActorPacket(id=8,runtime_id=3,item=item,
                    pos=b.Vec3(x=FEET[0],y=-59.2,z=z),data=b.SynchedActorData.CopyableDataList(data=data))))
                hit=actors.entity_at_cursor(POSE,blocks,3.)
                self.assertEqual(hit.status,expected)
                if expected=="hit":self.assertEqual(hit.entity.runtime_id,2)
                actors._on_packet(wire.protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                    runtime_id=3, is_on_ground=True, force_move=True, new_position_x=FEET[0],
                    new_position_y=-59.2,new_position_z=z))))
                self.assertEqual(actors.entity_at_cursor(POSE,blocks,3.).status,"unknown")

    # Actual 2259 close-zombie spawn and current metadata from a stock BDS
    # fixture. Ground and later same-plane motion are synthetic contract
    # controls until the independent dynamic zombie acceptance is complete.
    ZOMBIE_FEET = (.5,-60.,2.200000047683716)
    ZOMBIE_SIZE = (.6000000238418579,1.899999976158142)
    ZOMBIE_FLAGS = (844459294588928,4611686018460942336)
    ZOMBIE_POSE = ((.5,-58.4,.5),(20.,0.))

    def zombie(self, **overrides):
        settings=dict(actor_type="minecraft:zombie",feet=self.ZOMBIE_FEET,size=self.ZOMBIE_SIZE,
                      flags=self.ZOMBIE_FLAGS,velocity=(0.,-9.999999747378752e-6,0.))
        return self.fixture(**(settings|overrides))

    def test_zombie_2259_ordinary_dynamic_grounded_box_and_block_visibility(self):
        wire,actors,blocks=self.zombie()
        geom=actors.observed_entity_geometry(2,blocks)
        self.assertEqual((geom.reported_width,geom.reported_height,geom.reported_scale),(*self.ZOMBIE_SIZE,1.))
        self.assertIsNone(geom.bounding_box)
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")
        self.delta(wire,actors)
        geom=actors.observed_entity_geometry(2,blocks)
        self.assertEqual(geom.feet_position,self.ZOMBIE_FEET)
        self.assertIsNotNone(geom.bounding_box)
        for x,z in ((.51,2.22),(.52,2.24)):
            self.delta(wire,actors,new_position_x=x,new_position_z=z)
            geom=actors.observed_entity_geometry(2,blocks)
            self.assertAlmostEqual(geom.feet_position[0],x,places=6)
            self.assertAlmostEqual(geom.feet_position[2],z,places=6)
            self.assertIsNotNone(geom.bounding_box)
        b=wire.protocol.binding
        movement=Movement(wire,1)
        movement._on_packet(wire.protocol.encode(b.RespawnPacket(runtime_id=1,
            state=b.PlayerRespawnState.READY_TO_SPAWN,
            pos=b.Vec3(x=.5,y=-58.4,z=.5))))
        movement.set_rotation(20.,0.)
        bot=object.__new__(Bot)
        bot._entities,bot._movement,bot._blocks,bot._player_state=actors,movement,blocks,None
        self.assertIsNone(movement.state.on_ground)
        self.assertEqual(bot.entity_at_cursor(source="head",max_distance=6.5).status,"unknown")
        hit=bot.entity_at_cursor(source="input",max_distance=6.5)
        self.assertEqual((hit.status,hit.entity.runtime_id,hit.entity.entity_id),("hit",2,-4294967295))
        self.assertLess(hit.distance,3.5)
        old=blocks.observed_block
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        def blocked(position,layer=0):
            if layer==0 and position==(0,-59,1):
                return BlockObservation(position,stone,layer,False)
            return old(position,layer=layer)
        blocks.observed_block=blocked
        self.assertNotEqual(bot.entity_at_cursor(source="input",max_distance=6.5).status,"hit")

    def test_zombie_2259_retains_unknown_pose_and_identity_guards(self):
        for fault in (dict(force_move=True),dict(force_completion=True),dict(force_move_local_entity=True),
                      dict(new_position_y=-60.),dict(is_on_ground=False),dict(new_position_x=.6)):
            with self.subTest(fault=fault):
                wire,actors,blocks=self.zombie()
                self.delta(wire,actors)
                self.assertIsNotNone(actors.observed_entity_geometry(2,blocks).bounding_box)
                self.delta(wire,actors,**fault)
                self.delta(wire,actors)
                self.assertIsNone(actors.observed_entity_geometry(2,blocks).bounding_box)
                self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")
        for settings in (dict(missing_flags=True),dict(size=(.5,1.)),dict(velocity=(.1,0.,0.))):
            with self.subTest(settings=settings):
                wire,actors,blocks=self.zombie(**settings)
                self.delta(wire,actors)
                self.assertIsNone(actors.observed_entity_geometry(2,blocks).bounding_box)
        wire,actors,blocks=self.zombie()
        self.delta(wire,actors)
        b=wire.protocol.binding
        actors._on_packet(wire.protocol.encode(b.AddActorPacket(runtime_id=3,entity_id=8,
            actor_type="minecraft:skeleton",pos=b.Vec3(x=10.,y=-60.,z=.5))))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")
        actors._on_packet(wire.protocol.encode(b.RemoveActorPacket(entity_id=8)))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"hit")
        actors._on_packet(wire.protocol.encode(b.RemoveActorPacket(entity_id=-4294967295)))
        self.assertIsNone(actors.observed_entity_geometry(2,blocks))

    def add_unknown_living(self,wire,actors,*,position,actor_type="minecraft:creeper",
                           size=(.6000000238418579,1.7999999523162842),scale=1.,
                           words=(844424934850560,-9223372036821221376),rid=3,entity_id=8):
        b=wire.protocol.binding
        data=[b.DataItemEntry(id=k,payload=b.DataItemFloatPayload(value=v))
              for k,v in ((38,scale),(53,size[0]),(54,size[1]))]
        data.extend(b.DataItemEntry(id=k,payload=b.DataItemInt64Payload(value=v))
                    for k,v in zip((0,92),words) if v is not None)
        attributes=[b.SyncedAttribute(name="minecraft:health",min_value=0.,current_value=20.,max_value=20.),
                    b.SyncedAttribute(name="minecraft:movement",min_value=0.,current_value=.2,max_value=1.)]
        actors._on_packet(wire.protocol.encode(b.AddActorPacket(runtime_id=rid,entity_id=entity_id,
            actor_type=actor_type,pos=b.Vec3(x=position[0],y=position[1],z=position[2]),
            velocity=b.Vec3(),attributes=attributes,data=b.SynchedActorData.CopyableDataList(data=data))))

    def test_unknown_living_local_envelope_never_selects_and_only_blocks_actual_ray(self):
        wire,actors,blocks=self.zombie()
        self.delta(wire,actors)
        self.add_unknown_living(wire,actors,position=(10.,-60.,.5))
        self.assertIsNone(actors.observed_entity_geometry(3,blocks))
        hit=actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5)
        self.assertEqual((hit.status,hit.entity.runtime_id),("hit",2))
        b=wire.protocol.binding
        actors._on_packet(wire.protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=3,new_position_x=8.,new_position_y=-60.2,is_on_ground=False))))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"hit")
        # Near unknown actor is never promoted to a target, even with the
        # complete raw fields: the shared ray must report uncertainty.
        self.add_unknown_living(wire,actors,position=(.5,-60.,1.1))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")
        actors._on_packet(wire.protocol.encode(b.RemoveActorPacket(entity_id=-4294967295)))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")

    def test_local_unknown_baby_uses_estimate_only_and_force_invalidates(self):
        wire,actors,blocks=self.zombie()
        self.delta(wire,actors)
        self.add_unknown_living(wire,actors,position=(4.,-60.,-.5),actor_type="minecraft:zombie",
            size=(.9800000190734863,1.9600000381469727),scale=.5,
            words=(844424934852608,4611686018460942336))
        g=actors.observed_entity_geometry(3,blocks)
        self.assertIsNotNone(g)
        self.assertIsNone(g.bounding_box)
        self.assertIsNone(g.feet_position)
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"hit")
        b=wire.protocol.binding
        actors._on_packet(wire.protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=3,force_move=True,new_position_x=4.1,new_position_z=-.5,is_on_ground=True))))
        actors._on_packet(wire.protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=3,new_position_x=4.2,new_position_z=-.5,is_on_ground=True))))
        self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")

    def test_local_unknown_invalid_metadata_pose_and_moving_age_remain_unbounded(self):
        for kwargs in (dict(scale=0.),dict(scale=16.),dict(words=(None,33554432)),
                       dict(actor_type="custom:unknown")):
            with self.subTest(kwargs=kwargs):
                wire,actors,blocks=self.zombie()
                self.delta(wire,actors)
                self.add_unknown_living(wire,actors,position=(10.,-60.,.5),**kwargs)
                self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")
        from unittest.mock import patch
        wire,actors,blocks=self.zombie()
        self.delta(wire,actors)
        with patch("endpilot.entities.monotonic",return_value=1.):
            self.add_unknown_living(wire,actors,position=(10.,-60.,.5))
            b=wire.protocol.binding
            actors._on_packet(wire.protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=3,new_position_x=9.9,is_on_ground=True))))
        with patch("endpilot.entities.monotonic",return_value=1.1):
            self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"hit")
        with patch("endpilot.entities.monotonic",return_value=4.):
            self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"unknown")

    def test_local_unknown_identity_absolute_and_pose_invalidation(self):
        for transition in ("new_identity","absolute","riding","motion","removed"):
            with self.subTest(transition=transition):
                wire,actors,blocks=self.zombie()
                self.delta(wire,actors)
                self.add_unknown_living(wire,actors,position=(10.,-60.,.5))
                self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,"hit")
                b=wire.protocol.binding
                if transition=="new_identity":
                    event=b.AddActorPacket(runtime_id=3,entity_id=9,actor_type="minecraft:creeper",
                        pos=b.Vec3(x=10.,y=-60.,z=.5))
                elif transition=="absolute":
                    event=b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(runtime_id=3,
                        pos=b.Vec3(x=10.,y=-60.,z=.5)))
                elif transition=="riding":
                    bit=int(b.ActorFlags.RIDING);words=(844424934850560,-9223372036821221376)
                    event=b.SetActorDataPacket(id=3,packed_items=b.SynchedActorData.CopyableDataList(data=[
                        b.DataItemEntry(id=0 if bit<64 else 92,payload=b.DataItemInt64Payload(
                            value=words[bit//64] | (1<<(bit%64))))]))
                elif transition=="motion":
                    event=b.SetActorMotionPacket(runtime_id=3,motion=b.Vec3(x=.1))
                else:
                    event=b.RemoveActorPacket(entity_id=8)
                actors._on_packet(wire.protocol.encode(event))
                expected="hit" if transition=="removed" else "unknown"
                self.assertEqual(actors.entity_at_cursor(self.ZOMBIE_POSE,blocks,6.5).status,expected)
