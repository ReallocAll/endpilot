"""Feasible-first is a candidate graph, never a replacement for legal-edge proof."""
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from endpilot.block_raycast import _UNIT_BOX, _block_interaction_probe
from endpilot.navigation import AllGoal, BlockInteractionGoal, FootGoal, NearXZGoal, NavigationRules, _GoalState, _StandingGraph


class Fixture(_StandingGraph):
    def __init__(self, columns, edges, chains=(), *, preferred=True, vertical=False):
        self.verified = []
        self.chain_calls = []
        self.edges = dict(edges)
        self.columns = dict(columns)
        self.chains = dict(chains)
        def generate(blocks, source, in_bounds, expired, adaptive, destination):
            self.chain_calls.append(source)
            return {cell:SimpleNamespace(second_drive_limit=1)
                    for cell in self.chains.get(source, ()) if in_bounds(cell)}
        blocks = SimpleNamespace(_protocol=2225, dimension_id=0, _navigation_revision=0,
                                 _flat_stance=lambda p, **kw:self.columns.get(p))
        super().__init__(blocks,(0,0,0),NavigationRules(search_radius=6,vertical_radius=2,
            max_digs=0,max_placements=0,allow_swimming=False,prefer_feasible_ordinary=preferred),
            allow_vertical=vertical,allow_parkour=True,parkour_chains=generate)
    def tread_kind(self,cell):
        return None
    def uses_tread(self,a,b):
        return False
    def walk_stance(self,cell):
        return self.columns.get(cell)
    def check_goal(self,goal,cell,**kwargs):
        return goal.check(cell, **kwargs)
    def edge(self,a,b,**kwargs):
        self.verified.append((a,b))
        return self.edges.get((a,b),False)
    def solve(self,x,z,limit=1000,**kw):
        return self.plan((0,0,0),_GoalState(NearXZGoal((x,z),0)),limit=limit,**kw)


def column(x,z=0,y=0):
    return x,y,z


def test_path_edges(nodes):
    return {(a,b):True for a,b in zip(nodes,nodes[1:])}


class FeasibleOrdinaryTests(TestCase):
    def test_obstacle_replans_only_verified_edges(self):
        a,b,c,d,e=column(0),column(1),column(2),column(0,1),column(1,1)
        f=column(2,1)
        path=[a,d,e,f,c]
        edges=test_path_edges(path)|{(a,b):True,(b,c):False}
        graph=Fixture({p:True for p in [a,b,c,d,e,f]}.items(),edges.items())
        answer=graph.solve(2,0)
        self.assertEqual((answer.status,answer.nodes),("found",tuple(path)))
        self.assertIn((b,c),graph.verified)
        self.assertTrue(all(pair in graph.verified for pair in zip(path,path[1:])))
        self.assertEqual(graph.chain_calls,[])

    def test_unknown_and_advanced_fallback(self):
        a,b,c=column(0),column(1),column(2)
        graph=Fixture([(a,True),(b,None),(c,True)],[],[(a,[c])])
        answer=graph.solve(2,0)
        self.assertEqual((answer.status,answer.nodes),("found",(a,c)))
        self.assertIn(a,graph.chain_calls)
        graph=Fixture([(a,True),(b,True),(c,True)],[((a,b),None),((b,c),True)])
        self.assertEqual(graph.solve(2,0).status,"unknown")

    def test_ordinary_height_change_requires_full_edge(self):
        a,b,c=column(0),column(1,y=1),column(2,y=1)
        graph=Fixture([(p,True) for p in (a,b,c)],test_path_edges([a,b,c]).items(),vertical=True)
        answer=graph.solve(2,0)
        self.assertEqual((answer.status,answer.nodes),("found",(a,b,c)))
        self.assertIn((a,b),graph.verified)
        self.assertFalse(graph.chain_calls)

    def test_budget_and_default_policy(self):
        a,b=column(0),column(1)
        graph=Fixture([(a,True),(b,True)],[((a,b),True)])
        self.assertEqual(graph.solve(1,0,limit=1).status,"budget")
        self.assertEqual(graph.solve(1,0,expired=lambda:True).status,"budget")
        self.assertFalse(NavigationRules().prefer_feasible_ordinary)
        graph=Fixture([(a,True),(b,True)],[((a,b),True)],preferred=False)
        self.assertEqual(graph.solve(1,0).status,"found")
        self.assertIn(a,graph.chain_calls)

    def test_exact_foot_proposal_requires_height_and_verified_edges(self):
        a,b,c,d=column(0),column(1),column(2),column(2,y=1)
        e=column(1,y=1)
        path=[a,e,d]
        graph=Fixture([(p,True) for p in (a,b,c,d,e)],
                      (test_path_edges(path)|{(a,b):True,(b,c):True}).items(),vertical=True)
        answer=graph.plan(a,_GoalState(FootGoal(d)),limit=100)
        self.assertEqual((answer.status,answer.nodes),("found",tuple(path)))
        self.assertFalse(graph.chain_calls)
        self.assertTrue(all(edge in graph.verified for edge in zip(path,path[1:])))
        graph=Fixture([(p,True) for p in (a,b,c)],test_path_edges([a,b,c]).items(),vertical=True)
        self.assertNotEqual(graph.plan(a,_GoalState(FootGoal(d)),limit=100).status,"found")

    def test_exact_composite_requires_original_interaction_ray(self):
        a,b,c=column(0),column(1),column(2)
        target=column(4)
        foot=FootGoal(c)
        for mode in ("clear","screened","unknown","out_of_range"):
            with self.subTest(mode=mode):
                interaction=BlockInteractionGoal(target,max_distance=1 if mode=="out_of_range" else 4.5)
                def outline(cell):
                    if cell==target:
                        return (None,False) if mode=="unknown" else (_UNIT_BOX,False)
                    if mode=="screened" and cell[0]==3:
                        return _UNIT_BOX,False
                    return (),False
                probe=_block_interaction_probe(target,dimension_id=0,max_distance=interaction.max_distance,
                                               outline_at=outline)
                goal=_GoalState(AllGoal((foot,interaction)),children=(
                    _GoalState(foot),_GoalState(interaction,interaction_probe=probe)))
                graph=Fixture([(p,True) for p in (a,b,c)],test_path_edges([a,b,c]).items())
                answer=graph.plan(a,goal,limit=100)
                if mode=="clear":
                    self.assertEqual((answer.status,answer.nodes),("found",(a,b,c)))
                    self.assertFalse(graph.chain_calls)
                else:
                    self.assertNotEqual(answer.status,"found")
                    self.assertTrue(graph.chain_calls)

    def test_exact_feasible_budget_fallback_and_default(self):
        a,b,c=column(0),column(1),column(2)
        goal=_GoalState(FootGoal(c))
        for preferred in (True,False):
            graph=Fixture([(a,True),(b,None),(c,True)],[],[(a,[c])],preferred=preferred)
            answer=graph.plan(a,goal,limit=100)
            self.assertEqual((answer.status,answer.nodes),("found",(a,c)))
            self.assertTrue(graph.chain_calls)
        graph=Fixture([(a,True),(b,True),(c,True)],test_path_edges([a,b,c]).items(),preferred=False)
        self.assertEqual(graph.plan(a,goal,limit=100).status,"found")
        self.assertTrue(graph.chain_calls)
        graph=Fixture([(a,True),(b,True),(c,True)],test_path_edges([a,b,c]).items())
        answer=graph.plan(a,goal,limit=1)
        self.assertEqual((answer.status,answer.expanded),("budget",1))
        graph=Fixture([(a,True),(b,True),(c,True)],[((a,b),False),((b,c),True)])
        self.assertNotEqual(graph.plan(a,goal,limit=100).status,"found")
        self.assertIn((a,b),graph.verified)
