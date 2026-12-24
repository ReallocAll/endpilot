"""An already proved ordinary single-rise continuation may finish in its first read."""
import asyncio
from hashlib import sha256
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_frontier import initial_frontier, finish_near_frontier
from endpilot._navigation_plan import DryWorkBudget
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply
import test_navigation_dry_contract as stock

READY=(4.5,70.62001037597656,16.5)
GOAL=NearXZGoal((6,31),2)
STONE=_lookup_state_ids("minecraft:stone",{})[1]
TARGET_BODY=(6,70,30)
OPENING_KEYS=((0,4,0),(0,4,1))
NEXT_KEYS=((0,4,2),)
# Exact public input bodies recorded on the original main, excluding the new
# single-rise positive. Each fallback must retain both its result and tape.
EMPTY="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
OLD_READ="59ff1bdf574012a5847c75c9a5992bccb85523cef7f6d25d10f0f64a5cbd0387"
FIRST_READ="fa98eb139ecba9a2d9e9322702c2df6035fc53af414015e22ecf61755a295b46"


def _floor(z, mode):
    if mode=="ordinary":
        return 68
    if mode=="drop":
        return 68-(z>=23)
    if mode=="rise2":
        return 68+(z>=23)+(z>=27)
    if mode=="drop2":
        return 68-(z>=23)-(z>=27)
    return 68+(z>=(25 if mode=="motion" else 23))


class InitialHeightOwned(IsolatedAsyncioTestCase):
    async def test_first_observed_single_rise_finishes_without_next_read(self):
        cases={
            "rise": (103,1,"effect_unobserved","193860defcb1f73a2efd9ab71002548ba786f3d9618f01c309c9a9d9823a3bc6"),
            "no-next": (0,1,"frontier_geometry_unproven",EMPTY),
            "ordinary": (86,1,"effect_unobserved","7c95bd702ba9a0fb3b09d777d737368f710a7067fc5e1da3ddb324008f525e12"),
            "drop": (107,2,"effect_unobserved","110243cae24d8c788267dee3ce1e66afe3eb72c9368de0c8ec0ae8ac2562cb98"),
            "rise2": (132,2,"effect_unobserved","10ee4296d9ac87277e4e96768b756da4b121afa3c17aac1cff2970e1d9562067"),
            "drop2": (117,2,"effect_unobserved","157ff304c177d88a06c5b3f61854cb377bdfed6ba829e5f5c91e291daf871bbe"),
            "missing": (119,2,"effect_unobserved","13439034d87014eb81775da2cbb41d9e9f7494bb69d9ad2abf9d4c5c4fd3dd04"),
            "dirty": (119,2,"effect_unobserved","13439034d87014eb81775da2cbb41d9e9f7494bb69d9ad2abf9d4c5c4fd3dd04"),
            "budget": (92,2,"input_budget","496225edf6b6cda78d2f2586ca90114a5c15911d7dcaa6944e7929c738895154"),
            "blocked": (98,2,"frontier_geometry_unproven","9da24f3f482f122f49be966c8689a4f55c042d7c4aa795340d4bce5d956f8380"),
            "support_air": (98,2,"frontier_geometry_unproven","9da24f3f482f122f49be966c8689a4f55c042d7c4aa795340d4bce5d956f8380"),
            "motion": (0,1,"frontier_candidate_budget",EMPTY),
            "changed": (1,1,"terrain_cell_changed",None),
        }
        for mode,(count,read_count,reason,tape) in cases.items():
            with self.subTest(mode=mode):
                columns=((0,0),(0,1)) if mode=="no-next" else ((0,0),(0,1),(0,2))
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,
                    dynamic_goal=GOAL.position,near_goal=GOAL,opening_ready=READY,
                    dynamic_columns=columns,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                cut=initial_frontier(READY,(0.,0.),GOAL)
                self.assertEqual((cut.query.keys,len(cut.query.owners),len(cut.query.opening_fringe)),(OPENING_KEYS,1088,136))
                self.assertFalse(cut.higher_owners or cut.near_finish_owners)
                clock=_VirtualInputClock()
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                reads=[]
                model=None
                async def send(packet):
                    nonlocal model
                    if type(packet) is b.SubChunkRequestPacket:
                        q=driver._query
                        reads.append(q)
                        self.assertEqual(q.keys,OPENING_KEYS if len(reads)==1 else NEXT_KEYS)
                        self.assertEqual(len(q.owners),1088 if len(reads)==1 else 896)
                        solids={pos for pos in q.owners if pos[1]<=_floor(pos[2],mode)}
                        if mode=="blocked":
                            solids|={pos for pos in q.owners if pos[1]==70 and GOAL._contains_column(pos[::2])}
                        if mode=="support_air":
                            solids-={pos for pos in q.owners if pos[1]==69 and GOAL._contains_column(pos[::2])}
                        response=_terrain_reply(p,SimpleNamespace(query=q),solids,
                            actor=TARGET_BODY if mode=="missing" and len(reads)==1 else None)
                        if mode in ("rise","changed"):
                            view={pos:row for pos,row in q.decode(p,p.encode(response)).items()
                                  if pos not in q.opening_fringe}
                            model=finish_near_frontier(view,GOAL,cut.start,READY,(0.,0.),
                                terminal=None,forward_history=(),budget=DryWorkBudget(),max_frames=160,goal_height=70)
                            self.assertEqual((len(model.frames),len(model.dependencies),model.route.cells[-1]),(103,237,(6,70,30)))
                            self.assertTrue(model.dependencies <= view.keys())
                            self.assertFalse(model.dependencies & q.opening_fringe)
                        if mode=="dirty" and len(reads)==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=70,z=30),runtime_id=STONE))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and mode in ("rise","changed"):
                        self.assertEqual(len(reads),1)
                        self.assertTrue(model.dependencies<=driver._registered_owners&driver._watched_owners)
                        if mode=="changed" and packet.client_tick==1:
                            observed.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=6,y=70,z=30),runtime_id=STONE))
                            await observed.wait()
                wire.on_send=send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(GOAL,ticks=96 if mode=="budget" else 160,timeout=20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                requests=[q for q in wire.sent if type(q) is b.SubChunkRequestPacket]
                self.assertEqual((result.status,result.reason,result.frames,result.stand_position),
                                 ("unknown",reason,count,None))
                self.assertEqual((len(inputs),len(reads)),(count,read_count))
                self.assertEqual(sha256(b"".join(p.encode(q).body for q in requests)).hexdigest(),
                                 FIRST_READ if read_count==1 else OLD_READ)
                if tape is not None:
                    self.assertEqual(sha256(b"".join(p.encode(q).body for q in inputs)).hexdigest(),tape)
                if mode=="rise":
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(model.frames,1)])
