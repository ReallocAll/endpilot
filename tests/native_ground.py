"""Controlled cached planar terrain and typed movement writer.

The model is not a BDS collision or gameplay acceptance test. Every test
asserts a public receipt, bounded action or actual encoded packet property.
"""
from types import SimpleNamespace
from endpilot import NavigationRules
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.movement import Movement
from endpilot.protocol import Protocol

RULES=NavigationRules(search_radius=8,vertical_radius=0,max_digs=0,max_placements=0,
                     allow_sprinting=False,allow_swimming=False,allow_parkour=False)

def put_block(blocks, cell, runtime_id):
    x, y, z, layer = cell
    change = SimpleNamespace(pos=SimpleNamespace(x=x, y=y, z=z), runtime_id=runtime_id)
    blocks._apply_update(change, layer)


def forget_block(blocks, cell):
    x, y, z, _ = cell
    del blocks._columns[x >> 4, z >> 4].updates[y >> 4][cell]


class RegionNativeModel:
    def fixture(self, protocol=2259):
        p=Protocol(protocol)
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
                             subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        actor=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        blocks=Blocks(wire,actor,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                      _verified_vanilla_palette_protocol=protocol)
        actor._positions.observe((.5, 67.62, .5), "Respawn")
        actor._positions.set_origin(actor.position)
        actor._ray_pose_current=True;actor._observed_feet_ride_epoch=0
        actor._reports.observed_ground=True;actor._actor_flag_words={0:0,92:0};actor._swimming=False
        actor._predicted_jump_blocks=blocks
        air,=_hashes_for_name("minecraft:air",protocol=protocol)
        stone,=_hashes_for_name("minecraft:stone",protocol=protocol)
        for x in range(-8,12):
            for z in range(-8,9):
                for y in range(64,71):
                    put_block(blocks, (x,y,z,0), stone if y<=65 else air)
                    put_block(blocks, (x,y,z,1), air)
        return actor,blocks
