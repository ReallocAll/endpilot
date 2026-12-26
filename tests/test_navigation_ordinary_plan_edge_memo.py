"""A read-only per-search memo must not outlive its actual terrain evidence."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import (_GoalState, _OrdinaryPlanEdgeMemo, _StandingGraph,
                                 FootGoal, NearXZGoal, NavigationRules)
import test_navigation_transition_suffix_2259 as terrain


RULES=NavigationRules(search_radius=8,max_digs=0,max_placements=0,allow_sprinting=False,
                      allow_parkour=False,allow_swimming=False,allow_open_doors=False)


class OrdinaryPlanEdgeMemo(IsolatedAsyncioTestCase):
    def fixture(self):
        owner,blocks=terrain.TransitionSuffix2259().fixture()
        graph=owner._navigation_graph(blocks,(0,63,0),RULES,ordinary_land=True)
        return owner,blocks,graph

    def test_revision_collector_and_uncertainty_are_not_cached_as_old_proof(self):
        _,blocks,graph=self.fixture()
        memo=_OrdinaryPlanEdgeMemo(graph)
        source,destination=(2,63,0),(3,63,0)
        head=(3,64,0,0)
        air=blocks._updates[head]
        unknown_key=(3,63,0,1)
        grass=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
        reads=blocks._new_navigation_terrain_reads()
        with patch.object(graph,"edge",wraps=graph.edge) as check:
            with blocks._track_navigation_terrain(reads):
                self.assertIs(memo.edge(source,destination),True)
                self.assertIs(memo.edge(source,destination),True)
                self.assertEqual(check.call_count,1)
                self.assertIn(head,reads.cells[reads.section(head)])
                # The revision change prevents reuse of the previous true result.
                blocks._updates[head]=grass;blocks._navigation_revision+=1
                self.assertIs(memo.edge(source,destination),False)
                self.assertIs(memo.edge(source,destination),False)
                self.assertEqual(check.call_count,2)
                blocks._updates[head]=air;blocks._navigation_revision+=1
                self.assertIs(memo.edge(source,destination),True)
                # Even the same current graph/revision must reread for a new collector.
                another=blocks._new_navigation_terrain_reads()
                with blocks._track_navigation_terrain(another):
                    self.assertIs(memo.edge(source,destination),True)
                    self.assertEqual(check.call_count,4)
                    self.assertIn(head,another.cells[another.section(head)])
                    with blocks._track_missing_sections():
                        self.assertIs(memo.edge(source,destination),True)
                        self.assertIs(memo.edge(source,destination),True)
                    self.assertEqual(check.call_count,6)
                    blocks._updates.pop(unknown_key);blocks._navigation_revision+=1
                    self.assertIsNone(memo.edge(source,destination))
                    self.assertIsNone(memo.edge(source,destination))
                    self.assertEqual(check.call_count,8)
                    for _ in range(2):
                        with blocks._track_missing_sections() as missing:
                            self.assertIsNone(memo.edge(source,destination))
                            self.assertIn((0,3,0),missing)
                    self.assertEqual(check.call_count,10)
            # No terrain collector means no memoized edge authority.
            self.assertIsNone(memo.edge(source,destination))
            self.assertIsNone(memo.edge(source,destination))
            self.assertEqual(check.call_count,12)

    def test_edit_permission_water_and_parkour_keep_existing_search_path(self):
        owner,blocks,_=self.fixture()
        for setting in ({"max_digs":1},{"max_placements":1},{"allow_open_doors":True},
                        {"allow_swimming":True},{"allow_parkour":True,"allow_sprinting":True},
                        {"open_passages":((1,64,0),)},{"pressure_passages":(((0,63,0),(1,63,0)),)}):
            with self.subTest(setting=setting):
                from dataclasses import replace
                rules=replace(RULES,**setting)
                graph=owner._navigation_graph(blocks,(0,63,0),rules,ordinary_land=True)
                reads=blocks._new_navigation_terrain_reads()
                with blocks._track_navigation_terrain(reads),patch("endpilot.navigation._OrdinaryPlanEdgeMemo") as memo:
                    graph.plan((0,63,0),_GoalState(FootGoal((0,63,0))),limit=50)
                    memo.assert_not_called()
        from endpilot.navigation import _EditState
        _,_,graph=self.fixture()
        edited=graph._with_edits(_EditState(dug=frozenset({(1,63,0)}),dig_count=1),None)
        with patch("endpilot.navigation._OrdinaryPlanEdgeMemo") as memo:
            edited.plan((0,63,0),_GoalState(FootGoal((0,63,0))),limit=50)
            memo.assert_not_called()

    async def test_real_primary_window_same_result_and_fewer_edge_calls(self):
        async def run(disabled):
            owner,blocks,_=self.fixture()
            plans=[];packets=[];edge_calls=[];initial_calls=[]
            original=_StandingGraph.edge
            def counted(graph,source,destination,**kwargs):
                edge_calls.append((source,destination))
                if source==(0,63,0):
                    initial_calls.append((source,destination))
                return original(graph,source,destination,**kwargs)
            async def send(packet,before_send=None):
                if before_send:before_send()
                packets.append(packet)
            def event(e):
                if e.kind=="plan" and e.adopted:
                    plans.append(e.plan)
                    owner._stop_requested=True
            from contextlib import nullcontext
            bypass=(patch.object(_OrdinaryPlanEdgeMemo,"edge",lambda m,a,b:m.graph.edge(a,b))
                    if disabled else nullcontext())
            with bypass,patch.object(_StandingGraph,"edge",counted),patch.object(owner,"_send_typed_input",side_effect=send):
                await owner.navigate(blocks,NearXZGoal((64,0),1),RULES,ticks=640,timeout=45,on_event=event)
            self.assertEqual(len(plans),1)
            self.assertFalse(packets)
            return plans[0],len(edge_calls),initial_calls
        baseline,old_count,old_initial=await run(True)
        candidate,new_count,new_initial=await run(False)
        self.assertEqual(candidate,baseline)
        self.assertEqual(candidate.expanded,505)
        self.assertEqual(new_initial,old_initial)
        self.assertLess(new_count,old_count*.65)
