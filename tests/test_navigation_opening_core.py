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
