"""JOIN authority is an original READY, not position inferred from StartGame."""
from types import SimpleNamespace
from unittest import TestCase
from uuid import UUID

from endpilot._navigation_opening import OpeningCapture
from endpilot.protocol import Protocol


class NavigationOpeningCore(TestCase):
    def test_original_ready_and_definite_initialization_are_both_required(self):
        p=Protocol(2225)
        b=p.binding
        packets=SimpleNamespace(protocol=p)
        identity=UUID(int=9)
        capture=OpeningCapture(packets)
        game=b.StartGamePacket(runtime_id=17,entity_id=18,block_network_ids_are_hashes=True)
        capture.original(p.encode(game))
        capture.start_game(game,identity,verified_stock=True)
        ready=b.RespawnPacket(runtime_id=17,state=b.PlayerRespawnState.READY_TO_SPAWN,
                              pos=b.Vec3(x=.5,y=65.62001037597656,z=.5))
        capture.original(p.encode(ready))
        self.assertIsNone(capture.finish())
        capture.original(p.encode(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN)))
        capture.initialized()
        witness=capture.finish()
        self.assertIs(witness.packets,packets)
        self.assertEqual((witness.player_uuid,witness.ready,witness.ready_order,witness.initialized_order),
                         (identity,(.5,65.62001037597656,.5),2,3))

    def test_original_own_pose_change_cannot_be_used_as_ready(self):
        p=Protocol(2225)
        b=p.binding
        capture=OpeningCapture(SimpleNamespace(protocol=p))
        game=b.StartGamePacket(runtime_id=17,entity_id=18,block_network_ids_are_hashes=True)
        capture.original(p.encode(game))
        capture.start_game(game,UUID(int=9),verified_stock=True)
        capture.original(p.encode(b.MovePlayerPacket(player_id=17)))
        capture.original(p.encode(b.RespawnPacket(runtime_id=17,
                                                  state=b.PlayerRespawnState.READY_TO_SPAWN)))
        capture.original(p.encode(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN)))
        capture.initialized()
        self.assertIsNone(capture.finish())

    def test_other_packet_after_ready_cannot_replace_original_spawn(self):
        p=Protocol(2225)
        b=p.binding
        capture=OpeningCapture(SimpleNamespace(protocol=p))
        game=b.StartGamePacket(runtime_id=17,entity_id=18,block_network_ids_are_hashes=True)
        capture.original(p.encode(game))
        capture.start_game(game,UUID(int=9),verified_stock=True)
        capture.original(p.encode(b.RespawnPacket(runtime_id=17,
                                                  state=b.PlayerRespawnState.READY_TO_SPAWN)))
        capture.original(p.encode(b.SetTimePacket(time=8)))
        capture.initialized()
        self.assertIsNone(capture.finish())


class NavigationGroundControls(TestCase):
    def setUp(self):
        self.p = Protocol(2225)
        self.b = self.p.binding
        self.capture = OpeningCapture(SimpleNamespace(protocol=self.p))
        game = self.b.StartGamePacket(runtime_id=17, entity_id=18, block_network_ids_are_hashes=True)
        self.capture.original(self.p.encode(game))
        self.capture.start_game(game, UUID(int=9), verified_stock=True)
        self.collision = sum(1 << int(f) for f in (self.b.ActorFlags.HAS_COLLISION, self.b.ActorFlags.HAS_GRAVITY))

    def stock_controls(self):
        b = self.b
        ab = b.AbilitiesIndex
        mask = sum(1 << int(flag) for flag in (ab.FLYING, ab.NO_CLIP, ab.WALK_SPEED))
        abilities = b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
            target_player=18, layers=[b.SerializedAbilitiesData.SerializedLayer(
                abilities_set=mask, ability_values=0, walk_speed=.1)]))
        ordinary = self.metadata(0, self.collision)
        extra = self.metadata(92, 0)
        awake = b.DataItemEntry(id=26, payload=b.DataItemBytePayload(value=0))
        size = b.DataItemEntry(id=130, payload=b.DataItemVec3Payload(value=b.Vec3(x=.6, y=1.8)))
        posture = b.SetActorDataPacket(id=17, packed_items=b.SynchedActorData.CopyableDataList(
            data=[ordinary, awake, extra, size]))
        for packet in (abilities, posture):
            self.capture.original(self.p.encode(packet))
        return self.capture.controls

    def speed(self, *, own=True, modified=False, conflict=False):
        b = self.b
        attrs = [b.AttributeData(name="minecraft:movement", current_value=.1,
                                 default_value=.1, max_value=.5, default_max_value=.5)] * 6
        if modified:
            attrs[0].modifiers = [b.AttributeModifier(amount=.02)]
        if conflict:
            attrs[-1] = b.AttributeData(name="minecraft:movement", current_value=.09,
                                        default_value=.1, max_value=.5, default_max_value=.5)
        return b.UpdateAttributesPacket(runtime_id=17 if own else 19, attribute_data=attrs)

    def metadata(self, key, value):
        return self.b.DataItemEntry(id=key, payload=self.b.DataItemInt64Payload(value=value))

    def test_tick_zero_equivalent_speed_announcements_and_partial_posture(self):
        b = self.b
        profile = self.stock_controls()
        self.assertFalse(profile.current())  # Declared walk speed is not the #29 movement attribute.
        profile.observe(self.p.encode(self.speed(own=False)), 17, 18)
        self.assertFalse(profile.current())
        self.capture.original(self.p.encode(self.speed()))
        self.assertTrue(profile.current())
        partial = b.SetActorDataPacket(id=17, tick=6, packed_items=b.SynchedActorData.CopyableDataList(
            data=[self.metadata(0, self.collision | 1 << int(b.ActorFlags.MOVING))]))
        profile.observe(self.p.encode(partial), 17, 18)
        self.assertTrue(profile.current())
        partial.packed_items = b.SynchedActorData.CopyableDataList(
            data=[self.metadata(0, self.collision | 1 << int(b.ActorFlags.SWIMMING))])
        profile.observe(self.p.encode(partial), 17, 18)
        profile.observe(self.p.encode(self.speed()), 17, 18)
        self.assertFalse(profile.current())  # A later good value cannot resume that opening.

    def test_own_modifiers_conflicts_and_effects_revoke_without_reset(self):
        for fault in ("modified", "conflict", "effect"):
            with self.subTest(fault=fault):
                self.setUp()
                profile = self.stock_controls()
                profile.observe(self.p.encode(self.speed()), 17, 18)
                self.assertTrue(profile.current())
                b = self.b
                packet = (b.MobEffectPacket(runtime_id=17, event_id=b.MobEffectPacket.Event.ADD,
                                            effect_id=1, effect_duration_ticks=20) if fault == "effect"
                          else self.speed(**{fault: True}))
                profile.observe(self.p.encode(packet), 17, 18)
                profile.observe(self.p.encode(self.speed()), 17, 18)
                self.assertFalse(profile.current())
