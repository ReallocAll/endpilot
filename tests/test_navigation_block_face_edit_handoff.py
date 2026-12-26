"""A legal exit edit remains available through the existing across-window proof."""
from types import SimpleNamespace
from unittest import TestCase
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks,BlockObservation
from endpilot.navigation import BlockFaceGoal,NavigationRules,_StandingGraph,_GoalState
from endpilot.protocol import Protocol

START=(0,64,0)
DIRT=(1,64,0)
TARGET=(5,64,0)

class BlockFaceEditHandoff(TestCase):
    def fixture(self):
        blocks=object.__new__(Blocks)
        blocks._protocol=2259;blocks.packets=SimpleNamespace(protocol=Protocol(2259))
        blocks._custom_blocks=False;blocks.hashed_runtime_ids=True;blocks._verified_vanilla_palette_protocol=2259
        blocks._closed=False;blocks._player_game_type='SURVIVAL';blocks._game_mode=None
        blocks.dimension_id=0;blocks._navigation_revision=0;blocks._updates={};blocks._sub_chunks={}
        stone=_hashes_for_name('minecraft:stone',protocol=2259)[0]
        dirt=_hashes_for_name('minecraft:dirt',protocol=2259)[0]
        def observed(pos,layer=0):
            if layer==1:return BlockObservation(pos,None,layer,True)
            x,y,z=pos
            if pos==DIRT:return BlockObservation(pos,dirt,layer,False)
            if y<=63 or (64<=y<=67 and (z or x<0 or x>6 or pos==TARGET)):
                return BlockObservation(pos,stone,layer,False)
            return BlockObservation(pos,None,layer,True)
        blocks.observed_block=observed
        return blocks

    def test_local_face_outside_window_preserves_explicit_exit_edit_proof(self):
        blocks=self.fixture()
        rules=NavigationRules(search_radius=2,vertical_radius=0,max_digs=1,max_placements=0,
            dig_blocks=('minecraft:dirt',),protected_digs=((0,63,0),),allow_swimming=False,allow_parkour=False)
        goal=_GoalState(BlockFaceGoal(TARGET),block_exists=True)
        options=dict(limit=300,can_dig=lambda pos:pos==DIRT,window_origins=frozenset({START}))
        # A blocked start cannot produce an executable local partial, even
        # with the dig authorized. The live driver then explicitly asks for
        # an across-window edit proof if no ordinary route was found.
        local=_StandingGraph(blocks,START,rules,allow_vertical=False).plan(START,goal,**options)
        self.assertEqual((local.status,local.nodes,local.edits),('unreachable',(),()))
        handoffs=[]
        plan=_StandingGraph(blocks,START,rules,allow_vertical=False).plan(START,goal,handoffs=handoffs,**options)
        self.assertEqual((plan.status,plan.nodes),('found',tuple((x,64,0) for x in range(5))))
        edit,=plan.edits
        self.assertEqual((edit.kind,edit.stance,edit.position,edit.block_name),('dig',START,DIRT,'minecraft:dirt'))
        handoff,=handoffs
        self.assertEqual((handoff.stance,handoff.next_cell,handoff.before_edit,handoff.prefix_cost),((2,64,0),(3,64,0),False,10))
        self.assertFalse(blocks.observed_block(DIRT).is_air) # planning, not execution
