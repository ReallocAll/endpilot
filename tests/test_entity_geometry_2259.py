"""Stock 2259 zombie spawn fields; dynamic position references remain unknown."""
from unittest import TestCase

from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks, BlockObservation
from endpilot.entities import Entities
from endpilot.protocol import Protocol

# Exact current reported zombie fields and AddActor reference from a
# disposable 1.26.71.1 fixture. The grounded rotation-only delta in the
# tests below is synthetic decoder-contract coverage, not a measured move.
FEET = (.5, -60., 2.200000047683716)
WIDTH = .6000000238418579
HEIGHT = 1.899999976158142
FLAGS = (844459294588928, 4611686018460942336)
EYE = (.5, -58.4, .5)
POSE = (EYE, (0., 0.))


class Wire:
    def __init__(self, protocol):
        self.protocol = Protocol(protocol)

    def subscribe_raw(self, callback):
        return lambda: None

    def _reader_end_result(self):
        return False, None


class Geometry2259(TestCase):
    def fixture(self, protocol=2259, *, verified=True, actor_type="minecraft:zombie",
                missing_flags=False):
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
            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=FLAGS[0])),
            b.DataItemEntry(id=38, payload=b.DataItemFloatPayload(value=1.)),
            b.DataItemEntry(id=53, payload=b.DataItemFloatPayload(value=WIDTH)),
            b.DataItemEntry(id=54, payload=b.DataItemFloatPayload(value=HEIGHT)),
        ]
        if not missing_flags:
            data.append(b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=FLAGS[1])))
        spawn = b.AddActorPacket(runtime_id=2, entity_id=-4294967295,
                                 actor_type=actor_type, pos=b.Vec3(x=FEET[0], y=FEET[1], z=FEET[2]),
                                 velocity=b.Vec3(y=-9.999999747378752e-6),
                                 data=b.SynchedActorData.CopyableDataList(data=data))
        actors._on_packet(wire.protocol.encode(spawn))
        return wire, actors, blocks

    def delta(self, wire, actors, **overrides):
        b = wire.protocol.binding
        values = {"runtime_id":2, "is_on_ground":True, "rot_y":1}
        packet = b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(**(values | overrides)))
        actors._on_packet(wire.protocol.encode(packet))

    def test_reported_spawn_fields_then_known_grounded_rotation(self):
        for protocol in (2225, 2259):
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

    def test_position_force_and_airborne_changes_invalidate_2259(self):
        for changed in ({"new_position_z": 2.25}, {"new_position_z": FEET[2]},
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
            if layer == 0 and position == (0, -59, 1):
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
