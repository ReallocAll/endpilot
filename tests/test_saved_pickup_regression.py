"""005 saved post-close geometry; a typed route model, not live pickup evidence.

The 729 saved states (WAL 2cc95415...371c24, block manifest f916f055...524cf38)
are projected as observed native Blocks for a conditional test. No Take,
inventory increment, or server acceptance is synthesized by movement.
"""
import asyncio
import math
from functools import partial
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from native_ground import put_block, forget_block
from endpilot import FootGoal, NavigationRules
from endpilot._drop_attempt import collect_observed_drop
from endpilot.block_data import _registry_2259
from endpilot.blocks import Blocks
from endpilot.entities import Entities
from endpilot._navigation_attempt import NavigationBudget
from endpilot.movement import Movement
from endpilot.protocol import Protocol

START=(-52.5,64.,-73.5040704123727)
STAND=(-51,64,-74)
ANCHOR=(-50.85115432739258,64.125,-72.91641998291016)
RUNTIME=9
ENTITY=-4294967287
# Saved snapshot, x increasing within each row, then z, then y.
ROWS=(
 'AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','CAAAAAAAB','CAAAAAAAB','CAAAAAAAB','AAAAAAAAB','AAAAAAAAB',
 'AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB','AAAAAAAAB',
 'ADDDDDDDE','ADDDDDDDE','ADDDDDDDE','ADDDDDDDE','ADDDADDDE','ADDDDDDDE','ADDDDDDDE','AADADDDDE','AAAAADDDE',
 'AFFFGGGGH','DFFFGGGGH','DFFFFFGGH','DFFFFFFGH','DFFFFFFGH','DFFFFFFGH','DFFIJFGGH','DDKLMFFGH','DDDDDFFFH',
 'LFFFFFFFN','FFFFFFFFN','FFFFFFFFN','FFFFOFFFN','FFFOLOFFN','PFFFOFFFN','FFFIFFFFN','FFKLMFFFN','GFFQFFFFN',
 'LFFFFFFFN','FFFFFFFFN','OFFOOPFFN','OFOOOOPFN','OOPOLOOFN','OPOOOOPFN','OOFOPOFFN','PFOLOFFFN','FFFOFFFFN',
 'LPOOFFFFN','OOOOFFFFN','OOOPFFFFN','OOOFOFFFN','FFFOLOFFN','OFPOPFFFN','FOOOOPFFN','FOOLOOFFN','FOPOOOFFN',
 'LPPGFFFFN','OOOGFFFFN','OOGOOOFFN','PGOPPPPFN','PPOOLPOFN','OOOOOPOFN','OPGOPOFFN','PGOLOFFFN','FFFOFFFFN',
 'LPFFFFFFN','PFFFFFFFN','FFFGGGFFN','GFGGPGGFN','GGGPLPGFN','PGGGPGGFN','GGFFGGFFN','GFFPFFFFN','FFFFFFFFN',
)
PALETTE=(
 ('dirt',{}),('dirt',{}),('stone',{}),('grass_block',{}),('grass_block',{}),('air',{}),
 ('snow_layer',{'covered_bit':0,'height':0}),('snow_layer',{'covered_bit':0,'height':0}),
 ('vine',{'vine_direction_bits':1}),('fern',{}),('vine',{'vine_direction_bits':8}),
 ('spruce_log',{'pillar_axis':'y'}),('vine',{'vine_direction_bits':2}),('air',{}),
 ('spruce_leaves',{'persistent_bit':0,'update_bit':1}),
 ('spruce_leaves',{'persistent_bit':0,'update_bit':0}),('vine',{'vine_direction_bits':4}),
)


class CanopyPickupStanceContracts(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259); b=p.binding
        wire=NS(protocol=p,subscribe_raw=lambda _:lambda:None,
                subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        m=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        blocks=Blocks(wire,m,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                      _verified_vanilla_palette_protocol=2259)
        entities=Entities(wire,own_runtime_id=1);m._entities=entities
        _,registry=_registry_2259()
        lookup={(n,tuple(sorted(props.items()))):rid for rid,(n,props,_) in registry.items()}
        air=lookup[("minecraft:air",())]
        for i,row in enumerate(ROWS):
            y,z=61+i//9,-77+i%9
            for x,letter in enumerate(row,-56):
                name,props=PALETTE[ord(letter)-65]
                put_block(blocks, (x,y,z,0), lookup[("minecraft:"+name,tuple(sorted(props.items())))])
                put_block(blocks, (x,y,z,1), air)
        eye=(START[0],START[1]+1.62,START[2])
        m._positions.observe(eye, "Respawn")
        m._positions.set_origin(eye)
        m._ray_pose_current=True
        m._observed_feet_ride_epoch=0
        m._actor_flag_words={0:0,92:0}
        m._predicted_jump_blocks=blocks
        m._reports.observed_ground=True
        m._motion.velocity=(0.,0.,0.)
        m._tick=48
        entities._on_packet(p.encode(b.AddItemActorPacket(id=ENTITY,runtime_id=RUNTIME,
            item=b.SerializedNetworkItemStackDescriptor(id=-569,stack_size=1),
            pos=b.Vec3(x=ANCHOR[0],y=ANCHOR[1],z=ANCHOR[2]))))
        entities._on_packet(p.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME,new_position_x=ANCHOR[0],new_position_y=ANCHOR[1],
            new_position_z=ANCHOR[2],is_on_ground=True))))
        bound=entities._bind_drop(entities.get(RUNTIME))
        self.assertIsNotNone(bound)
        self.assertEqual(bound.item.entity_id,ENTITY)
        return m,blocks,bound


    async def trial(self, *, exact=False, fault=None):
        m,blocks,bound=self.fixture()
        self.assertEqual(m._entities.actors.item_footing(bound.live_item),(ANCHOR,True))
        end=(-50.5,64.,-73.5)
        self.assertAlmostEqual(math.dist(end,ANCHOR),.692459,places=5)
        path=(START,(-52.5,64.,-74.5),(-51.5,64.,-74.5),(-50.5,64.,-74.5),end)
        for a,b in zip(path,path[1:]):
            self.assertIs(blocks.terrain.flight_clearance(a,b),True)
        self.assertIs(blocks.terrain.flight_clearance(end,end),True)
        self.assertIs(blocks.terrain.flat_stance(STAND,allow_vegetation=True),True)
        rules=NavigationRules(max_digs=0,max_placements=0,allow_sprinting=False,
                              allow_swimming=False,allow_parkour=False,max_expansions=520)
        packets,plans=[],[]
        if fault=="unknown":
            forget_block(blocks, (STAND[0],STAND[1]+1,STAND[2],0))
        elif fault=="solid":
            put_block(blocks, (STAND[0],STAND[1]+1,STAND[2],0), blocks.observed_block((STAND[0], STAND[1]-1, STAND[2])).runtime_id)
        p=m.packets.protocol
        async def send(q,before_send=None):
            if before_send:before_send()
            packets.append(p.decode(p.encode(q)))
        with patch.object(m,"_send_typed_input",side_effect=send):
            if exact:
                result=await m._navigate_goal(blocks,FootGoal(STAND),rules,
                    NavigationBudget.start(120, 15), on_plan=plans.append)
            else:
                routes=[]
                # Keep the saved search ceiling on the native pickup path too.
                with patch("endpilot._movement_entity_approach.NavigationRules",
                           partial(NavigationRules,max_expansions=rules.max_expansions)):
                    await m._approach_drop(blocks,m._entities,bound.item,
                        lambda selected: bound.live_item if selected==RUNTIME else None,
                        ticks=120,deadline=asyncio.get_running_loop().time()+15,
                        on_route_result=lambda route,endpoint: routes.append(route))
                result,=routes
                self.assertLessEqual(result.expanded,rules.max_expansions)
                self.assertIsNone(bound.take)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertLessEqual(result.budget_ticks_charged,120)
        self.assertIsNotNone(m._entities.get(RUNTIME))
        self.assertEqual(m._entities.get(RUNTIME).entity_id,ENTITY)
        return result,m,packets


    async def test_saved_canopy_stand_is_real_native_route_without_pickup_claim(self):
        r,m,packets=await self.trial(exact=True)
        self.assertEqual((r.status,r.stand_position),("reached",STAND))
        self.assertGreater(r.frames,0)
        self.assertEqual(m.state.velocity,(0.,0.,0.))
        self.assertEqual((packets[-1].move.x,packets[-1].move.y),(0.,0.))
        r,m,packets=await self.trial()
        self.assertEqual((r.status,r.stand_position),("reached",STAND))
        self.assertGreater(r.frames,0)
        self.assertEqual(m.state.velocity,(0.,0.,0.))
        self.assertEqual((packets[-1].move.x,packets[-1].move.y),(0.,0.))


    async def test_no_pickup_route_to_an_unknown_or_colliding_stance(self):
        for fault in ("unknown","solid"):
            with self.subTest(fault=fault):
                r,m,packets=await self.trial(fault=fault)
                self.assertNotEqual(r.status,"reached")
                self.assertIsNone(r.stand_position)
                self.assertFalse(any(max(abs(q.move.x),abs(q.move.y))>.001 for q in packets))


    async def test_near_static_canopy_does_not_authorize_terminal_pursuit_or_fake_take(self):
        m,blocks,bound=self.fixture()
        feet=(-50.5,64.,-73.5)
        eye=(feet[0],feet[1]+1.62,feet[2])
        m._positions.observe(eye, "Respawn")
        m._positions.set_origin(eye)
        p=m.packets.protocol
        packets=[]
        async def send(q,before_send=None):
            if before_send:before_send()
            packets.append(p.decode(p.encode(q)))
        e=m._entities
        # Real native wait_for_item_pickup still requires a packet match.
        # A silent peer delivers none, rather than simulating proximity Take.
        async def silent_wait(*args,timeout,**kwargs):
            await asyncio.sleep(timeout)
            raise TimeoutError
        m.packets.wait_for_packet=silent_wait
        with patch.object(m,"_send_typed_input",side_effect=send):
            with self.assertRaises(TimeoutError) as caught:
                await collect_observed_drop(e,m,RUNTIME,1,ticks=20,timeout=.6,blocks=blocks)
        self.assertIsNone(caught.exception.pickup_progress.take)
        routes=caught.exception.pickup_progress.pickup_routes
        self.assertTrue(routes)
        self.assertEqual(routes[0].result.status,"reached")
        self.assertIsNotNone(e.get(RUNTIME))
        self.assertFalse(any(max(abs(q.move.x),abs(q.move.y))>.001 for q in packets))


