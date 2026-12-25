"""Synthetic recorded-view frontier only; no live transport or server."""
from endpilot import NearXZGoal
from endpilot.block_data import _lookup_state_ids
from endpilot._navigation_owned_session import DryPublication
from endpilot.protocol import Protocol
from endpilot._navigation_motion import forward_tail
from endpilot._navigation_plan import DryWorkBudget,NoDryRoute
from endpilot._navigation_sections import SectionQuery
from unittest import TestCase
from endpilot._navigation_frontier import _next_query, propose_frontier, initial_frontier, finish_near_frontier
from endpilot._navigation_terrain import RegisteredHalo, signed_section, standing_box
air=_lookup_state_ids('minecraft:air',{})[1];stone=_lookup_state_ids('minecraft:stone',{})[1]
owners=frozenset((x,y,z) for x in range(1,15) for z in range(1,16) for y in range(66,73))
q=SectionQuery(owners)
p=Protocol(2225);b=p.binding
def publication(columns):
 pub=DryPublication(p)
 pub.observe(p.encode(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=0,y=67,z=0),radius=80)))
 for x,z in columns:
  pub.observe(p.encode(b.LevelChunkPacket(pos=b.ChunkPos(x=x,z=z),client_request_sub_chunk_limit=10)))
 return pub
pub=publication([(0,z) for z in range(4)])
def terrain(tops):return {pos:(stone if pos[1]<tops.get((pos[0],pos[2]),67) else air,None) for pos in owners}


class DynamicFrontierContracts(TestCase):
    def test_partial_next_cut_locks_backing_outside_occupied_stance(self):
        stance = (15,67,14)
        outward = (0,0,1)
        far = (15,67,30)
        oldkeys = {(0,4,0),(1,4,0),(0,4,1)}
        area = standing_box(stance,far)
        known = frozenset(p for p in area.owners if signed_section(p) in oldkeys)
        halo, base = (14,66,16), (14,65,16)
        self.assertIn(halo,known)
        self.assertNotIn(halo,standing_box(stance,stance).owners)
        gravel = _lookup_state_ids("minecraft:gravel",{})[1]
        sandstone = 2754680827
        rows = {p:(stone if p[1] == 66 else air,None) for p in known}
        rows.update({halo:(gravel,None),base:(sandstone,None)})
        registered = frozenset(rows)
        self.assertIsNone(_next_query(stance,outward,rows,oldkeys,registered,lambda q:True))
        context = RegisteredHalo.from_owners(registered)
        query, deps = _next_query(stance,outward,rows,oldkeys,registered,lambda q:True,backing=context)
        self.assertEqual(query.keys,((1,4,1),))
        self.assertTrue({halo,base} <= deps)
        self.assertNotIn(base,standing_box(stance,(15,67,15)).owners)
        stone_query, stone_deps = _next_query(stance,outward,rows | {base:(stone,None)},oldkeys,
                                             registered,lambda q:True,backing=context)
        self.assertEqual((stone_query, stone_deps), (query, deps))
        for view, scope in (({p:v for p,v in rows.items() if p != base}, registered),
                            (rows, registered-{base}),
                            (rows | {base:(2186211206,None)},registered)):
            with self.subTest(scope=scope == registered):
                self.assertIsNone(_next_query(stance,outward,view,oldkeys,scope,lambda q:True,
                                              backing=RegisteredHalo.from_owners(scope)))

    def test_cold_descent_stops_on_proved_lip_and_requires_the_runway(self):
        start = (7,67,3)
        registered = frozenset((x,y,z) for x in range(4,11)
                               for y in range(64,73) for z in range(2,16))
        original = SectionQuery(registered)
        rows = {pos:(stone if pos[1] < (67 if pos[2] < 8 else 66 if pos[2] < 15 else 65)
                     else air,None) for pos in registered}
        kw = dict(reads=(original,), allows=pub.allows, goal_xz=NearXZGoal((8,25),2),
                  start=start, ready=(7.5,68.62,3.5), look=(0.,0.),
                  visited=frozenset(), remaining_frames=160, remaining_ns=10_000_000_000)
        p = propose_frontier(rows,budget=DryWorkBudget(),**kw)
        x,y,z = p.route.cells[-1]
        self.assertEqual((y,z),(66,14))
        self.assertEqual(p.outward,(0,0,1))
        self.assertEqual(p.next_query.keys,((0,4,1),))
        self.assertEqual(p.frames[-1].delta,(0.,0.,0.))
        self.assertLess(max(frame.position[2] for frame in p.frames),15)
        self.assertTrue(p.next_required)
        self.assertIn((x,64,16),p.next_required)
        self.assertTrue(p.next_required <= p.next_query.owners)
        self.assertTrue(p.dependencies <= rows.keys())
        self.assertFalse(p.dependencies & p.next_query.owners)
        self.assertIn((x,64,15),p.dependencies)

        # Neither a missing first landing nor an unannounced cold reply
        # substitutes for the two separately proved movement/read scopes.
        for bad,allows in (
            ({pos:row for pos,row in rows.items() if pos[2]!=15 or pos[1]!=64},pub.allows),
            (rows,publication([(0,0)]).allows),
        ):
            with self.assertRaises(NoDryRoute):
                propose_frontier(bad,budget=DryWorkBudget(),**(kw|dict(allows=allows)))

        # A valid ordinary same-height continuation keeps priority.
        level = {pos:(stone if pos[1]<67 else air,None) for pos in registered}
        p = propose_frontier(level,budget=DryWorkBudget(),**kw)
        self.assertEqual(p.route.cells[-1][1:],(67,14))
        self.assertFalse(p.next_required)

    def test_adjacent_regional_elbow_keeps_first_cut_and_observes_lateral_finish(self):
        for sign in (1,-1):
            with self.subTest(sign=sign):
                coord=lambda n:n if sign==1 else -n-1
                start=(coord(0),71,coord(0))
                ready=(start[0]+.5,72.62,start[2]+.5)
                look=(0.,0. if sign==1 else 180.)
                goal=NearXZGoal((coord(12),coord(16)),2)
                cut=initial_frontier(ready,look,goal)
                self.assertTrue(cut.turn_owners)
                self.assertLessEqual(len(cut.query.owners),4096-2*896)
                first=SectionQuery(cut.query.owners-cut.turn_owners,
                                   cut.query.opening_fringe-cut.turn_owners)
                self.assertEqual(first.keys,cut.query.keys)
                def stock(owners):
                    return {p:(stone if p[1]<71 else air,None) for p in owners}
                outcomes=[]
                for query in (first,cut.query):
                    # The additional elbow owners are inactive in the first
                    # movement view; only the ordinary registered view plans it.
                    rows=stock(first.owners-cut.higher_owners)
                    budget=DryWorkBudget()
                    kw=dict(visited=frozenset(),budget=budget,
                            remaining_frames=240,remaining_ns=25_000_000_000,
                            higher_rows=stock(first.owners),
                            optional_backing=query.owners-rows.keys())
                    proposal=propose_frontier(rows,(query,),lambda q:True,goal,start,ready,look,**kw)
                    self.assertTrue(set(query.keys).isdisjoint(proposal.next_query.keys))
                    self.assertTrue(proposal.dependencies <= rows.keys())
                    combined=stock(query.owners | proposal.next_query.owners)
                    local=finish_near_frontier(combined,goal,proposal.route.cells[-1],ready,look,
                                               terminal=proposal.frames[-1],
                                               forward_history=forward_tail((),proposal.frames),
                                               budget=budget,max_frames=160)
                    outcomes.append((proposal,local))
                old,old_finish=outcomes[0]
                new,new_finish=outcomes[1]
                self.assertEqual((old.route,old.frames),(new.route,new.frames))
                self.assertEqual(old.next_query.keys,new.next_query.keys)
                self.assertIsNone(old_finish)
                self.assertIsNotNone(new_finish)
                self.assertTrue(goal._contains_column(new_finish.route.cells[-1][::2]))
                self.assertTrue(new_finish.dependencies <= cut.query.owners|new.next_query.owners)
                # A new key that was never announced remains unavailable.
                with self.assertRaises(NoDryRoute):
                    propose_frontier(stock(first.owners-cut.higher_owners),(cut.query,),
                                     lambda q:q.keys==first.keys,goal,start,ready,look,
                                     visited=frozenset(),budget=DryWorkBudget(),
                                     remaining_frames=240,remaining_ns=25_000_000_000,
                                     higher_rows=stock(first.owners),
                                     optional_backing=cut.higher_owners|cut.turn_owners)
                # Missing old owners cannot be manufactured from the cold read.
                self.assertFalse(old.next_query.owners & cut.turn_owners)
                # Leave room for a further normal stripe; optional lateral
                # expansion disappears rather than spending its reserve.
                padding = sorted({(16*x+a,16*y+h,16*z+c) for x,y,z in first.keys
                                  for a in range(16) for h in range(16) for c in range(16)}
                                 - cut.query.owners)
                registered = cut.query.owners | frozenset(padding[:2500-len(cut.query.owners)])
                bounded,_ = _next_query(new.route.cells[-1],new.outward,
                                        stock(first.owners-cut.higher_owners),
                                        set(first.keys),registered,lambda q:True,turn=(goal,71))
                self.assertEqual(bounded.owners,old.next_query.owners)

    def test_opening_stance_unproven_reports_observed_owner(self):
        start = (7, 67, 10)
        kw = dict(reads=(q,), allows=pub.allows, goal_xz=(7,52), start=start,
                  ready=(7.5,68.62001037597656,10.5), look=(0.,0.), visited=frozenset(),
                  remaining_frames=400, remaining_ns=30_000_000_000)
        support, body, halo = (7,66,10), start, (6,67,10)
        for role, pos in (("support", support), ("body", body), ("halo", halo)):
            with self.subTest(role=role):
                rows = terrain({})
                rows[pos] = (air, stone)  # Non-dry secondary observation.
                with self.assertRaises(NoDryRoute) as refusal:
                    propose_frontier(rows, budget=DryWorkBudget(), **kw)
                self.assertEqual(str(refusal.exception), "frontier_geometry_unproven")
                failure = refusal.exception.plan_failure
                self.assertEqual((failure.stage, failure.phase, failure.cause, failure.role, failure.position),
                                 (0, "opening_stance", "stance_unproven", role, pos))

        for cause, role, expected, row in (
            ("missing_observation", "support", None, None),
            ("stance_blocked", "support", support, (air, None)),
        ):
            with self.subTest(cause=cause):
                rows = terrain({})
                if row is None:
                    del rows[support]
                else:
                    rows[support] = row
                with self.assertRaises(NoDryRoute) as refusal:
                    propose_frontier(rows, budget=DryWorkBudget(), **kw)
                failure = refusal.exception.plan_failure
                self.assertEqual((failure.cause, failure.role, failure.position), (cause, role, expected))

    def test_distinct_signed_frontier_proposals_and_refusals(self):
        for xlim,expect in ((range(1,9),1),(range(7,15),-1)):
         rows=terrain({(x,z):70 for x in xlim for z in (13,14)})
         prop=propose_frontier(rows,(q,),pub.allows,(7,35),(7,67,3),(7.5,68.62001037597656,3.5),(0.,0.),visited=frozenset(),budget=DryWorkBudget(),remaining_frames=160,remaining_ns=10_000_000_000)
         assert (prop.route.cells[-1][0]-7)*expect>0 and prop.route.cells[-1][1:]==(67,14)
         assert prop.dependencies<=rows.keys() and prop.next_query.keys==((0,4,1),)
         assert not prop.next_query.owners & rows.keys()
         print('lateral',prop.route.cells[-1],len(prop.frames),len(prop.next_query.owners))
        rows=terrain({(x,z):68 for x in range(1,15) for z in range(12,16)})
        kw=dict(reads=(q,),allows=pub.allows,goal_xz=(7,52),start=(7,67,10),ready=(7.5,68.62001037597656,10.5),look=(0.,0.),visited=frozenset(),remaining_frames=400,remaining_ns=30_000_000_000)
        budget=DryWorkBudget();prop=propose_frontier(rows,budget=budget,**kw)
        assert prop.route.cells[-1]==(7,68,14) and len(prop.frames)==44
        assert all(pos in rows for pos in prop.dependencies)
        print('rise',len(prop.frames),len(prop.next_query.owners),budget.remaining)
        # The second cut is supplied as distinct synthetic observation only after
        # the pure first proposal; no unobserved owner is assumed by first compile.
        rows2=rows|{pos:(stone if pos[1]<68 else air,None) for pos in prop.next_query.owners}
        prop2=propose_frontier(rows2,(q,prop.next_query),pub.allows,(7,52),prop.route.cells[-1],None,None,visited=frozenset((prop.route.cells[0],)),budget=budget,remaining_frames=400-len(prop.frames),remaining_ns=27_000_000_000,terminal=prop.frames[-1],forward_history=forward_tail((),prop.frames))
        assert prop2.route.cells[-1]==(7,68,30) and prop2.next_query.keys==((0,4,2),)
        assert all(pos[1]==68 for pos in prop2.route.cells)
        assert not prop2.next_query.owners & rows2.keys()
        print('second',len(prop2.frames),len(prop2.next_query.owners),budget.remaining)
        for name,over,rs in [('visited',dict(visited=frozenset(rows)),rows),
                             ('no_publication',dict(allows=publication([(0,0)]).allows),rows),
                             ('work',dict(budget=DryWorkBudget(0)),rows),
                             ('frame',dict(remaining_frames=4),rows),
                             ('time',dict(remaining_ns=100_000_000),rows),
                             ('stage',dict(stage_cap=1),rows),
                             ('no_progress',dict(goal_xz=(7,10)),rows),
                             ('old_unknown',dict(),{k:v for k,v in rows.items() if k[2]!=15}),
                             ('overlap',dict(reads=(q,q)),rows),
                             ('foreign_row',dict(),rows|{(1,67,16):(air,None)})]:
         d=kw|dict(budget=DryWorkBudget())|over
         try: propose_frontier(rs,**d)
         except NoDryRoute as e: print(name,'refused',e)
         else: raise AssertionError(name)
        more=frozenset((x,y,z) for x in range(16) for y in range(64,80) for z in range(16))-owners
        full=SectionQuery(frozenset(set(owners)|set(sorted(more)[:4096-len(owners)])))
        try:propose_frontier(rows,budget=DryWorkBudget(),**(kw|dict(reads=(full,))))
        except NoDryRoute as e:print('owner cap refused',e)
        else:raise AssertionError('owner cap')
        # Rotate and translate into negative signed coordinates, use outward -X.
        base=terrain({(x,z):70 for x in range(1,9) for z in (13,14)})
        def rotate(p):x,y,z=p;return -1-z,y,x-32
        rrows={rotate(k):v for k,v in base.items()};rq=SectionQuery(frozenset(rrows))
        rpub=publication([(x,z) for x in range(-3,0) for z in range(-3,0)])
        start=rotate((7,67,3));goal=rotate((7,67,35));ready=(start[0]+.5,start[1]+1.62001037597656,start[2]+.5)
        rp=propose_frontier(rrows,(rq,),rpub.allows,goal[::2],start,ready,(0.,90.),visited=frozenset(),budget=DryWorkBudget(),remaining_frames=160,remaining_ns=10_000_000_000)
        assert rp.next_query.keys==((-2,4,-2),) and rp.outward==(-1,0,0)
        print('negative rotated',rp.route.cells[-1],len(rp.frames),rp.next_query.keys)

        # The existing continuation compiler remains level-only. A new strip that
        # requires a further rise must not re-run opening neutrals or pretend resume.
        raised=rows|{pos:(stone if pos[1]<69 else air,None) for pos in prop.next_query.owners}
        try:
         propose_frontier(raised,(q,prop.next_query),pub.allows,(7,52),prop.route.cells[-1],None,None,
                          visited=frozenset((prop.route.cells[0],)),budget=DryWorkBudget(),
                          remaining_frames=400-len(prop.frames),remaining_ns=27_000_000_000,
                          terminal=prop.frames[-1],forward_history=forward_tail((),prop.frames))
        except NoDryRoute as e: print('vertical resume remains refused',e)
        else: raise AssertionError('unproved vertical resume')
