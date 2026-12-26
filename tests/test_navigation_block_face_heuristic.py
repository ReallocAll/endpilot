"""Exact horizontal face set; model geometry, never live world observations."""
from types import SimpleNamespace
from unittest import TestCase
from endpilot.navigation import BlockFaceGoal, NavigationRules, NavigationCosts, _GoalState, _StandingGraph, _block_face_cells, _HORIZONTAL_FACES

class FlatGraph(_StandingGraph):
    def __init__(self,start,rules,blocked=()):
        super().__init__(SimpleNamespace(dimension_id=0,_protocol=2225),start,rules,allow_vertical=False)
        self.blocked=set(blocked)
    def tread_kind(self,cell):return None
    def walk_stance(self,cell):return cell[1]==0 and cell not in self.blocked
    def edge(self,source,destination,*,bounded=True,**kwargs):
        return (not bounded or self.in_bounds(destination)) and self.walk_stance(destination)
    def _traversal_only_stance(self,cell,eye):return False

RULES=NavigationRules(search_radius=12,vertical_radius=2,max_digs=0,max_placements=0,allow_swimming=False)
START=(0,0,0)
class BlockFaceHeuristic(TestCase):
    def test_all_four_faces_not_single_preferred_face(self):
        target=(9,0,0);goal=_GoalState(BlockFaceGoal(target),block_exists=True)
        self.assertEqual(set(tuple(a-b for a,b in zip(p,target)) for p in _block_face_cells(target)),set(_HORIZONTAL_FACES))
        # The nominal nearest face and the target itself are blocked. A
        # different adjacent face must remain selectable, with optimum cost.
        graph=FlatGraph(START,RULES,blocked={target,(8,0,0)})
        plan=graph.plan(START,goal,limit=70)
        self.assertEqual((plan.status,plan.cost),('found',10))
        self.assertIn(plan.nodes[-1],((9,0,1),(9,0,-1)))
        self.assertTrue(plan.matches)
    def test_face_in_window_even_when_clicked_block_is_outside(self):
        target=(13,0,0);goal=_GoalState(BlockFaceGoal(target),block_exists=True)
        plan=FlatGraph(START,RULES).plan(START,goal,limit=400)
        self.assertEqual((plan.status,plan.cost,plan.nodes[-1]),('found',12,(12,0,0)))
    def test_face_window_outside_preserves_checked_partial(self):
        target=(20,0,0);goal=_GoalState(BlockFaceGoal(target),block_exists=True)
        plan=FlatGraph(START,RULES).plan(START,goal,limit=1400,window_origins=frozenset({START}))
        self.assertEqual((plan.status,plan.cost,plan.nodes[-1]),('partial',12,(12,0,0)))
        self.assertFalse(plan.matches)
    def test_unknown_and_nonexistent_faces_never_become_reached(self):
        target=(3,0,0);g=BlockFaceGoal(target)
        for exists,expected in ((None,'unknown'),(False,'unreachable')):
            with self.subTest(exists=exists):
                plan=FlatGraph(START,RULES).plan(START,_GoalState(g,block_exists=exists),limit=1400)
                self.assertEqual((plan.status,plan.nodes,plan.matches),(expected,(),()))
        self.assertEqual(_GoalState(g,block_exists=True).check((2,1,0)),(False,()))
        self.assertEqual(_GoalState(g,block_exists=True).check((2,0,0),eye=(2.5,1.62,.5),edge_pose=True),(False,()))
        self.assertEqual(_GoalState(g,block_exists=True).check((2,0,0),traversal_only=lambda *_:True),(False,()))
    def test_bounded_budget_and_cancellation_unchanged(self):
        goal=_GoalState(BlockFaceGoal((7,0,0)),block_exists=True)
        self.assertEqual(FlatGraph(START,RULES).plan(START,goal,limit=0).status,'budget')
        self.assertEqual(FlatGraph(START,RULES).plan(START,goal,limit=999,expired=lambda:True).status,'budget')

    def test_window_admission_uses_all_face_cells_including_boundary_and_height(self):
        from unittest.mock import patch
        for target,expected in (((14,0,0),False),((13,0,0),True),((12,0,12),True),((1,3,1),False)):
            with self.subTest(target=target):
                graph=FlatGraph(START,RULES)
                with patch.object(graph,'_supports_to_place',return_value=()) as support:
                    graph.plan(START,_GoalState(BlockFaceGoal(target),block_exists=True),limit=0)
                    self.assertEqual(support.called,expected)

    def test_outside_face_does_not_admit_local_edits_but_keeps_partial(self):
        from unittest.mock import patch
        rules=NavigationRules(search_radius=4,vertical_radius=2,max_digs=1,max_placements=0,allow_swimming=False)
        graph=FlatGraph(START,rules)
        goal=_GoalState(BlockFaceGoal((8,0,0)),block_exists=True)
        with patch.object(graph,'_edit_step') as edit:
            plan=graph.plan(START,goal,limit=500,window_origins=frozenset({START}),can_dig=lambda _:True)
            self.assertEqual((plan.status,plan.nodes[-1]),('partial',(4,0,0)))
            edit.assert_not_called()

# Deliberately synthetic, complete 2259 terrain; no server claims. Real
# palette/ordinary collision graph with rise, scattered vegetation and trunks.
from unittest import IsolatedAsyncioTestCase
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.movement import Movement,PositionObservation
from endpilot.protocol import Protocol

def natural_model():
    protocol=Protocol(2259)
    wire=SimpleNamespace(protocol=protocol,subscribe_raw=lambda _:lambda:None,subscribe_reader_end=lambda _:lambda:None,
                         _reader_end_result=lambda:(False,None))
    owner=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
    blocks=Blocks(wire,owner,None,hashed_runtime_ids=True,player_game_type='SURVIVAL',_verified_vanilla_palette_protocol=2259)
    owner._input_position=owner.position=(.5,67.62,.5)
    owner._position_observation=PositionObservation(owner.position,'Respawn',1)
    owner._position_sequence=1;owner._ray_pose_current=True;owner._observed_feet_ride_epoch=0
    owner._observed_ground=True;owner._actor_flag_words={0:0,92:0};owner._swimming=False
    owner._navigation_air_supply=lambda:300
    air,dirt,grass,short,wood,leaf=(_hashes_for_name('minecraft:'+name,protocol=2259)[0] for name in
                                  ('air','dirt','grass_block','short_grass','jungle_log','jungle_leaves'))
    for x in range(-15,16):
        for z in range(-15,16):
            top=65+int(x>=4 and -3<=z<=7)
            for y in range(60,75):
                value=dirt if y<top else grass if y==top else air
                if y==top+1 and (x*17+z*13)%11==0 and (x,z)!=(0,0):value=short
                if (x,z) in ((3,0),(5,2),(9,2)) and top<y<=top+3:value=wood
                if (x-5)**2+(z-2)**2<=2 and y==top+4:value=leaf
                blocks._updates[x,y,z,0]=value;blocks._updates[x,y,z,1]=air
    owner._predicted_jump_blocks=blocks
    return owner,blocks

class NaturalFaceHeuristic(IsolatedAsyncioTestCase):
    async def test_natural_model_same_cost_and_face_within_bounded_expansions(self):
        owner,blocks=natural_model()
        rules=NavigationRules.all_actions(search_radius=12,vertical_radius=6,max_digs=2,max_placements=2,
            max_expansions=160,dig_blocks=('minecraft:dirt','minecraft:grass_block','minecraft:coarse_dirt'))
        graph=owner._navigation_graph(blocks,(0,66,0),rules)
        self.assertTrue(graph.allow_water and graph.allow_ladder and graph.allow_door)
        goal=BlockFaceGoal((9,67,2))
        plan=await owner.plan_navigation_async(blocks,goal,rules,timeout=9.)
        self.assertEqual((plan.status,plan.cost,plan.nodes[-1]),('found',10,(8,67,2)))
        self.assertLessEqual(plan.expanded,150)
        self.assertFalse(plan.edits)
