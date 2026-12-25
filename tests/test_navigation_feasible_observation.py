"""Feasible-first may observe a proved prefix's published unresolved boundary."""
from contextlib import contextmanager
from unittest import TestCase

from test_navigation_feasible_ordinary import Fixture, column


class ObservedFixture(Fixture):
    missing_key = (0, -1, 0)
    def __init__(self, *, blocked=False, published=True, preferred=True):
        self.a,self.b,self.c = column(0),column(1),column(2,y=-1)
        super().__init__([(self.a,True),(self.b,True),(self.c,None)],
            [((self.a,self.b),not blocked),((self.b,self.c),None)],
            preferred=preferred,vertical=True)
        self.missing = None
        self.published = published
        self.observed = False
        self.blocks._flat_stance = self.flat
        self.blocks._track_missing_sections = self.collect
        self.blocks._section_range = lambda _: (-4,20)
        self.blocks._section_observed = lambda key: self.observed
        self.blocks._requestable_column = lambda pos: object() if self.published else None
    @contextmanager
    def collect(self):
        old = self.missing
        self.missing = set()
        try:
            yield self.missing
        finally:
            self.missing = old
    def flat(self, p, **kw):
        if self.missing is not None and p == self.c and not self.observed:
            self.missing.add(self.missing_key)
        return self.columns.get(p)
    def edge(self, a, b, **kw):
        if self.missing is not None and (a,b) == (self.b,self.c) and not self.observed:
            self.missing.add(self.missing_key)
        return super().edge(a,b,**kw)
    def _window_clips_edge(self,*args,**kwargs):
        return False
    def plan_with(self, cb, **options):
        return self.solve(2,0,window_origins={(0,0,0)},accept_terrain=cb,**options)


class FeasibleObservationTests(TestCase):
    def test_unknown_then_normal_refresh_can_find_complete_route(self):
        graph = ObservedFixture()
        requests = []
        def accept(frontier):
            requests.append(frontier)
            self.assertEqual(graph.chain_calls,[])
            return True
        result = graph.plan_with(accept)
        self.assertEqual(result.status,"unknown")
        self.assertFalse(result.nodes)
        self.assertEqual(len(requests),1)
        self.assertEqual(requests[0].nodes,(graph.a,graph.b))
        self.assertEqual(requests[0].sections,frozenset({graph.missing_key}))
        self.assertIn((graph.a,graph.b),graph.verified)
        graph.observed = True
        graph.columns[graph.c] = True
        graph.edges[(graph.b,graph.c)] = True
        solved = graph.plan_with(accept)
        self.assertEqual((solved.status,solved.nodes),("found",(graph.a,graph.b,graph.c)))
        self.assertEqual(len(requests),1)

    def test_unpublished_or_blocked_prefix_does_not_preempt_full_search(self):
        for opts in ({"published":False},{"blocked":True},{"preferred":False}):
            with self.subTest(opts=opts):
                graph = ObservedFixture(**opts)
                def accept(frontier):
                    # The old complete planner may propose an unknown;
                    # the cheap path must not preempt it here.
                    self.assertTrue(graph.chain_calls)
                    return False
                self.assertNotEqual(graph.plan_with(accept).status,"found")

    def test_complete_observed_route_wins_over_nearby_unknown(self):
        graph = ObservedFixture()
        d, e = column(1,1), column(2,1)
        graph.columns.update({d:True,e:True})
        graph.edges.update({(graph.b,d):True,(d,e):True,(e,column(2)):True})
        graph.columns[column(2)] = True
        calls = []
        result = graph.plan_with(lambda f:calls.append(f) or True)
        self.assertEqual(result.status,"found")
        self.assertFalse(calls)
        self.assertFalse(graph.chain_calls)

    def test_rejected_request_no_progress_and_budget(self):
        graph = ObservedFixture()
        requests = []
        result = graph.plan_with(lambda f: requests.append(f) or False)
        self.assertNotEqual(result.status,"found")
        self.assertTrue(requests)
        self.assertTrue(graph.chain_calls)
        graph = ObservedFixture()
        calls = []
        result = graph.plan_with(lambda f:calls.append(f) or True, limit=1)
        self.assertEqual(result.status,"budget")
        self.assertFalse(calls)
        result = graph.plan_with(lambda f:calls.append(f) or True, expired=lambda:True)
        self.assertEqual(result.status,"budget")
        self.assertFalse(calls)
