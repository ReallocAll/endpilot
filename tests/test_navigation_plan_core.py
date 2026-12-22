"""Pure route behavior for a continuous private navigation action."""
from math import hypot
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from endpilot._navigation_action import _compile_owned_point, _near_height_scope, _route_window
from endpilot._navigation_motion import (
    DryFrame, NoDryMotion, _FlatClearance, _compile_flat_clearance, _forward_reentry_spans, compile_dry_motion,
    compile_dry_resume, forward_tail, opening_reverse,
)
from endpilot._navigation_plan import (
    DryRoute, NoDryRoute, PointSupport, _dry_route_candidates, _Search, plan_dry_region, plan_dry_route, point_support,
)
from endpilot._navigation_terrain import TerrainFit, drop_phases, dry_drop_contact, fit, rise_envelope, signed_section, standing_box
from endpilot._navigation_window import (
    _rolling_frontier_exit, _rolling_goalward_faces, _rolling_lower_goal_scope,
    _rolling_side_faces, _rolling_side_query, _select_rolling_face,
)
from endpilot.navigation import FootGoal, NearXZGoal, XZGoal

_AIR=3690217760


class NavigationPlanCore(TestCase):
    def test_rolling_lower_goal_scope_requires_known_air_in_only_one_column(self):
        start,goal = (1,104,64),XZGoal((-6,75))
        key = (-1,6,4)
        watched = frozenset((key,))
        upper = {(x,y,z):(_AIR,None) for x in range(-7,-4) for y in range(96,112)
                 for z in range(74,77)}
        query,owners = _rolling_lower_goal_scope(upper,start,goal,watched)
        self.assertEqual((query.keys,query.center,query.offsets,len(query.owners)),
                         (((-1,5,4),),(-1,5,4),((0,0,0),),144))
        self.assertEqual(owners,upper.keys())
        self.assertIsNone(_rolling_lower_goal_scope(upper,start,goal,watched|{(-1,5,4)}))
        changed=(-6,96,75)
        for row in (None,(3727763636,None),(_AIR,3727763636)):
            self.assertIsNone(_rolling_lower_goal_scope(upper|{changed:row},start,goal,watched))

    def test_numeric_forward_reentry_carries_across_definite_programs(self):
        def inputs(values):
            return tuple(DryFrame((0.,yaw),(0.,85.62,0.),(0.,0.,0.),effort) for yaw,effort in values)
        left=inputs(((0.,1.),(0.,.5),(0.,0.)))
        right=inputs(((90.,1.),)*4+((90.,.5),(90.,0.),(0.,1.)))
        self.assertEqual(_forward_reentry_spans(right,()),frozenset({0}))
        self.assertEqual(_forward_reentry_spans(right,forward_tail((),left)),frozenset({0}))
        self.assertEqual(_forward_reentry_spans(right[:3],forward_tail((),left)),frozenset({0}))
        coast=inputs(((90.,.5),)*8)
        self.assertFalse(_forward_reentry_spans(right[-1:],forward_tail((),left+coast)))

    def test_flat_resume_recompiles_a_short_press_without_extra_wait(self):
        cells=tuple((0,84,z) for z in range(2)) + ((1,84,1),)
        cells+=tuple((1,84,z) for z in range(2,8))
        terminal=DryFrame((0.,0.),(.46,85.62,.52),(0.,0.,0.),0.)
        nominal=compile_dry_resume(DryRoute(cells),terminal,max_frames=160)
        changed=compile_dry_resume(DryRoute(cells),terminal,max_frames=160,forward_history=())
        self.assertTrue(_forward_reentry_spans(nominal,()))
        self.assertFalse(_forward_reentry_spans(changed,()))
        self.assertNotEqual(nominal,changed)
        self.assertTrue(any(f.effort != g.effort for f,g in zip(nominal,changed)))
        self.assertTrue(all(not f.jump_edge and f.position[1]==85.62 for f in changed))
        self.assertEqual(changed[-1].delta,(0.,0.,0.))

    def test_rolling_signed_flank_predecessor_follows_preferred_faces(self):
        watched = frozenset(((0,4,0), (0,4,1), (-1,4,0)))
        goal = XZGoal((-6,43))
        start = (1,70,14)
        faces = _rolling_goalward_faces(start,goal,watched)
        self.assertEqual((faces[0][0],faces[0][3].keys),(2,((0,4,2),)))
        self.assertIn((2,1,1,((-1,4,1),)),
                      tuple((axis,step,group,query.keys) for axis,step,group,query in faces[1:]))
        for axis,step,_,query in faces:
            self.assertTrue(watched.isdisjoint(query.keys))
            self.assertEqual(step,1 if axis==2 else -1)
            for key in query.keys:
                self.assertIn((*key[:axis],key[axis]-step,*key[axis+1:]),watched)
        complete = watched | {(-1,4,1), (-1,4,2)}
        self.assertIsNone(_rolling_goalward_faces(start,goal,complete))

    def test_rolling_flank_halo_fallback_requires_net_progress_and_proved_roles(self):
        start,goal = (42,72,126),XZGoal((43,144))
        watched = frozenset(((1,4,7),(1,4,8),(2,4,7),(2,4,8)))
        extent = standing_box((40,72,124),(46,72,132))
        rows = {pos:(3727763636 if pos[1]==71 else _AIR,None) for pos in extent.owners}
        ordinary = _rolling_goalward_faces(start,goal,watched)
        side = _rolling_side_faces(start,goal,watched)
        self.assertEqual(tuple(q.keys for _,_,_,q in side),(((3,4,8),),))
        neutral = DryFrame((0.,0.),(42.5,73.62,126.5),(0.,0.,0.),0.)

        def select(published, *, admit=lambda *_:True):
            return _select_rolling_face(
                rows,start,goal,(32,112,47,143),watched,ordinary,side_faces=side,
                reverse=opening_reverse(neutral.look),descent_floor=71,can_request=published,
                compile_leg=lambda route:compile_dry_resume(route,neutral,max_frames=160),
                expired=lambda:False,side_admissible=admit,
            )

        with self.assertRaises(NoDryRoute):
            select(lambda q:q.keys!=((3,4,8),))
        with self.assertRaises(NoDryRoute):
            select(lambda _:True,admit=lambda *_:False)
        route,frames,(out,query),selected = select(lambda _:True)
        dest=route.cells[-1]
        distance=lambda p:abs(p[0]-43)+abs(p[2]-144)
        self.assertLess(distance(dest),distance(out))
        self.assertLess(distance(out),distance(start))
        self.assertEqual((query.center,query.offsets),((3,4,8),((0,0,0),)))
        self.assertEqual(frames[-1].delta,(0.,0.,0.))
        self.assertEqual(frames[-1].effort,0.)
        proof=standing_box(dest,out)
        self.assertTrue(proof.body|proof.support <= selected)
        self.assertTrue(proof.owners-query.owners <= selected)

        extended = standing_box((42,72,126),(46,72,142))
        rows.update({pos:(3727763636 if pos[1]==71 else _AIR,None)
                     for pos in extended.owners})
        _,_,(_,preferred),side_cut = select(lambda _:True)
        self.assertEqual(preferred.keys,((2,4,9),))
        self.assertIsNone(side_cut)

        exposed=(47,72,130)
        beyond,unsafe=_rolling_side_query(exposed,0,1,(3,4,8))
        roles=standing_box(exposed,beyond)
        known={pos:(3727763636 if pos in roles.support else _AIR,None)
               for pos in roles.owners-unsafe.owners}
        self.assertTrue(_rolling_frontier_exit(known,exposed,0,1,unsafe))
        self.assertFalse(_rolling_frontier_exit(known,exposed,0,1,unsafe,exterior_only=True))

    def test_rolling_flank_skips_unrelated_regressive_projection(self):
        from endpilot._navigation_plan import _signed_frontier_choices

        cold = (3,4,8)
        stance = (46,72,130)
        extent = standing_box((44,72,128),(47,72,132))
        fetched = set()

        class TrackedRows(dict):
            def get(self,pos,default=None):
                fetched.add(pos)
                return super().get(pos,default)

        rows = TrackedRows({pos:(3727763636 if pos[1]==71 else _AIR,None)
                            for pos in extent.owners if signed_section(pos)!=cold})

        def traverse(_search,_start,_ends,*,accept_frontier,**_):
            if accept_frontier(stance):
                yield DryRoute(((45,72,130),stance))

        with patch.object(_Search,"traverse",traverse):
            found=list(_signed_frontier_choices(
                rows,(42,72,126),(43,144),(32,112,47,143),(frozenset((cold,)),),
                excluded_heading=None,exterior_detours=frozenset((0,)),
            ))
        self.assertEqual(len(found),1)
        self.assertEqual(found[0][1],(0,))
        self.assertTrue(any(signed_section(p)==cold for p in fetched))
        self.assertFalse(any(p[2]==128 for p in fetched))  # unrelated away-from-goal edge

    def test_rejected_frontier_can_be_crossed_to_reach_a_later_candidate(self):
        cells = tuple((x,70,3) for x in range(3,7))
        rows = {pos:(_AIR,None) for pos in standing_box(cells[0],cells[-1]).owners}
        rows.update({(x,69,z):(3727763636,None) for x,_,z in cells})
        search = _Search(rows,(3,3,6,3),16)
        routes = search.traverse(
            cells[0],frozenset((cells[-1],)),excluded_heading=None,vertical=False,
            accept_frontier=lambda cell: cell in (cells[1],cells[3]),expand_frontiers=True,
        )
        self.assertEqual(next(routes).cells,cells[:2])
        self.assertEqual(next(routes).cells,cells)

    def test_flat_clearance_checks_a_lateral_pulse_through_its_entire_sweep(self):
        cells=((0,70,0),(1,70,0),(2,70,0),(3,70,0),(4,70,0),(4,70,1))
        route=DryRoute(cells)
        ready,look=(.5,71.62001037597656,.5),(0.,0.)
        owners=standing_box(cells[0],cells[-1]).owners
        floors=frozenset((x,y-1,z) for x,y,z in cells)

        def proof(leaf=None, missing_floor=False, missing_upper=False):
            rows={p:() for p in owners}
            for x,y,z in floors:
                rows[x,y,z]=((x,y,z,x+1,y+1,z+1),)
            if leaf is not None:
                x1,z1=leaf
                for y in (70,71):
                    rows[2,y,0]=((2.,y,0.,x1,y+1,z1),)
            if missing_upper:
                del rows[2,71,0]
            return _FlatClearance(floors-{(3,69,0)} if missing_floor else floors,tuple(rows.items()))

        def compile(proof, limit=36):
            return _compile_flat_clearance(route,ready,look,proof,max_frames=limit)

        ordinary=compile_dry_motion(route,ready,look,max_frames=36)
        self.assertEqual(compile(proof()),ordinary)
        narrow=proof((3.,.1825))
        shifted=compile(narrow)
        self.assertEqual((len(shifted),shifted[:4]),(36,ordinary[:4]))
        self.assertEqual((shifted[4].look,shifted[4].effort),(look,.5))
        self.assertAlmostEqual(shifted[11].position[2],.603409,places=6)
        self.assertGreater(shifted[25].delta[0],0.)
        self.assertEqual(shifted[-1].delta,(0.,0.,0.))
        self.assertLess(hypot(shifted[-1].position[0]-4.5,shifted[-1].position[2]-1.5),.04)
        # .223408688 would pass at the packed center alone, but not
        # at the ideal center before float32 rounding.
        for case,reject in (("across",proof((2.1825,1.))),("too narrow",proof((3.,.225))),
                            ("ideal sweep",proof((3.,.223408688))),
                            ("missing support",proof((3.,.1825),missing_floor=True)),
                            ("unknown upper owner",proof((3.,.1825),missing_upper=True))):
            with self.subTest(case=case),self.assertRaises(NoDryMotion):
                compile(reject)
        with self.assertRaises(NoDryMotion):
            compile(narrow,35)

    def test_stock_clearance_places_next_span_waypoint_during_turn(self):
        from endpilot._navigation_clearance import compile_signed_clearance

        start, target = (0,70,0), (4,5)
        end = (target[0],70,target[1])
        bounds = (0,0,4,5)
        opening = SimpleNamespace(ready=(.5,71.62001037597656,.5),look=(0.,0.))
        reverse = opening_reverse(opening.look)
        rows = {pos:(_AIR,None) for pos in standing_box(start,end).owners}
        rows.update({(x,69,0):(3727763636,None) for x in range(5)})
        rows.update({(4,69,z):(3727763636,None) for z in range(1,6)})

        def compile(lower, upper, secondary=None):
            current = rows | {(4,70,3):(lower,secondary),(4,71,3):(upper,None)}
            result = compile_signed_clearance(current,{},current,start,target,bounds,opening,reverse,160)
            return result[0] if result else None

        # These real p2225 spruce trapdoor states have opposite X-side
        # panels, then a Z-side panel across the second span.
        west = compile(3903516320,3903516320)
        east = compile(1715472515,1715472515)
        self.assertEqual((len(west),len(east)),(55,56))
        for tape in (west,east):
            self.assertEqual((tape[4].look,tape[4].effort),((0.,-90.),1.))
            turn = next(i for i,frame in enumerate(tape) if frame.look==(0.,0.) and frame.effort)
            self.assertGreater(turn,4)
            self.assertEqual({frame.look[1] for frame in tape[4:] if frame.effort},{-90.,0.})
            self.assertEqual(tape[-1].delta,(0.,0.,0.))
        self.assertLess(west[-1].position[0]-4.,.62)
        self.assertGreater(west[-1].position[0]-4.,.5625)
        self.assertGreater(east[-1].position[0]-4.,.38)
        self.assertLess(east[-1].position[0]-4.,.4375)
        self.assertIsNone(compile(1030746814,1030746814))
        self.assertIsNone(compile(3903516320,3903516320,1))
        rows[(4,69,4)]=(_AIR,None)
        self.assertIsNone(compile(3903516320,3903516320))

    def test_near_height_keeps_the_original_signed_section_scope(self):
        goal = NearXZGoal((5,9),1.25)
        for feet in (65,70):
            with self.subTest(feet=feet):
                opening = SimpleNamespace(ready=(5.5,feet+1.62,6.5))
                start, _, _, (query,) = _route_window(opening, goal)
                scope = _near_height_scope(start, goal, query)
                if feet == 65:
                    self.assertIsNone(scope)  # The extra lower floor lies in another section.
                else:
                    self.assertIsNotNone(scope)
                    needed, region, widened = scope[-3:]
                    self.assertEqual(widened.keys,query.keys)
                    self.assertEqual(widened.owners,query.owners | needed | region)

    def test_one_goal_routes_around_gaps_through_two_turns(self):
        start=(5,70,6)
        bounds=(5,6,7,12)
        end=(7,70,12)
        slots=standing_box(start,end).owners
        supported=({(5,69,z) for z in range(6,10)}|{(x,69,9) for x in range(5,8)}
                   |{(7,69,z) for z in range(9,13)})
        rows={p:(3727763636 if p in supported else _AIR,None) for p in slots}
        route=plan_dry_route(rows,start,(7,12),bounds)
        self.assertEqual(route.spans,((start,(5,70,9)),((5,70,9),(7,70,9)),((7,70,9),end)))
        frames=compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=76)
        headings=[f.look[1] for f in frames[4:] if f.effort]
        self.assertEqual([h for i,h in enumerate(headings) if not i or h!=headings[i-1]],[0.,-90.,0.])
        self.assertTrue(all(f.effort==0. for f in frames[:4]))
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=7)
        with self.assertRaisesRegex(NoDryMotion,"opening"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,17.),max_frames=76)
        with self.assertRaisesRegex(NoDryMotion,"frame budget"):
            compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=1000)

    def test_owned_point_can_compile_next_proved_goal_without_a_new_search(self):
        ready=(.5,71.62001037597656,.5)
        opening=SimpleNamespace(ready=ready,look=(0.,0.))
        goal=XZGoal((2,6))
        start,target,bounds,queries=_route_window(opening,goal)
        heights=((70,69,70,70,70,69,71),(70,70,70,71,70,71,70),(69,70,69,71,70,70,70))
        rows={p:(3727763636 if p[1]<(heights[p[0]][p[2]] if 0<=p[0]<3 and 0<=p[2]<7 else 68)
                 else _AIR,None) for q in queries for p in q.owners}
        reverse=opening_reverse(opening.look)
        route=plan_dry_route(rows,start,target,bounds,excluded_heading=reverse)
        # Finite coasting now finds a launch, but the whole first route still
        # exceeds the caller's 76-frame budget.
        self.assertEqual(len(compile_dry_motion(route,ready,opening.look,max_frames=160)),81)
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_motion(route,ready,opening.look,max_frames=76)
        route,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,reverse,76)
        self.assertEqual((route.cells[-1],len(frames)),((2,70,6),68))
        self.assertTrue(all(y==70 for _,y,_ in route.cells))

    def test_proved_flat_corner_skips_only_its_impossible_vertical_candidates(self):
        start=(0,70,0)
        straight=(0,1)
        end=(1,70,2)
        roles=standing_box(start,end)
        rows={p:(3727763636 if p in roles.support else _AIR,None) for p in roles.owners}
        # In the southward outer halo only; the eastward turn remains clear.
        halo=(-1,70,2)
        for replacement in (None,(_AIR,0x483b8b2a),(1646651022,None)):
            with self.subTest(replacement=replacement):
                sample=dict(rows)
                if replacement is None:
                    del sample[halo]
                else:
                    sample[halo]=replacement
                state=fit(standing_box(start,(0,70,1)),sample)
                self.assertIs(state,TerrainFit.UNKNOWN)
                self.assertFalse(any(edge[-1][::2]==straight for _,edge in self._dry_successors(start,end,sample)))
                self.assertIn(((1,0,0),((1,70,0),)),self._dry_successors(start,end,sample))
        self.assertIn(((0,0,1),((0,70,1),)),self._dry_successors(start,end,rows,flat=True))

    def _dry_successors(self,start,end,rows,*,flat=False):
        search=_Search(rows,(0,0,1,2),2048)
        with patch("endpilot._navigation_plan.rise_envelope",wraps=rise_envelope) as rise:
            result=tuple(search.successors((start,(0,0,1),True,False),frozenset((end,)),True,None))
        self.assertEqual(rise.call_count,0 if flat else 1)
        return result

    def test_exact_two_level_foot_uses_two_separate_proved_rises_inside_same_signed_read(self):
        opening=SimpleNamespace(ready=(.5,71.62001037597656,.5),look=(0.,0.))
        goal=FootGoal((0,72,6))
        start,target,bounds,queries=_route_window(opening,goal)
        _,_,_,one=_route_window(opening,FootGoal((0,71,6)))
        self.assertEqual([q.keys for q in queries],[q.keys for q in one])
        heights=(70,70,71,71,72,72,72)
        rows={p:(3727763636 if p[0]==0 and 0<=p[2]<len(heights) and p[1]<heights[p[2]] else _AIR,None)
              for q in queries for p in q.owners}
        reverse=opening_reverse(opening.look)
        route,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,reverse,76)
        self.assertEqual(route.cells[-1],goal.position)
        self.assertEqual([b[1]-a[1] for a,b in zip(route.cells,route.cells[1:])],[0,1,0,1,0,0])
        self.assertEqual([f.jump_edge for f in frames if f.jump_edge],[1,-1,1,-1])
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        del rows[0,74,4]  # Second jump's peak row, not the target's own stance.
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            _compile_owned_point(rows,start,target,bounds,opening,goal,reverse,76)
        boundary=SimpleNamespace(ready=(.5,77.62001037597656,.5))
        with self.assertRaisesRegex(ValueError,"unsupported_goal_height_scope"):
            _route_window(boundary,FootGoal((0,78,6)))

    def test_exact_two_level_foot_drop_proves_each_runway_and_rejects_new_section(self):
        opening=SimpleNamespace(ready=(.5,71.62001037597656,.5),look=(0.,0.))
        goal=FootGoal((0,68,7))
        start,target,bounds,queries=_route_window(opening,goal)
        _,_,_,one=_route_window(opening,FootGoal((0,69,7)))
        self.assertEqual([q.keys for q in queries],[q.keys for q in one])
        heights=(70,70,69,69,69,68,68,68)
        rows={p:(3727763636 if p[0]==0 and 0<=p[2]<len(heights) and p[1]<heights[p[2]] else _AIR,None)
              for q in queries for p in q.owners}
        route,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,opening_reverse(opening.look),76)
        self.assertEqual(route.cells[-1],goal.position)
        self.assertEqual([b[1]-a[1] for a,b in zip(route.cells,route.cells[1:])],[0,-1,0,0,-1,0,0])
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        boundary=SimpleNamespace(ready=(.5,67.62001037597656,.5))
        with self.assertRaisesRegex(ValueError,"unsupported_goal_height_scope"):
            _route_window(boundary,FootGoal((0,64,7)))

    def test_dry_quarter_turn_coasts_excess_carry_in_the_joint(self):
        for direction,yaw in ((1,0.),(-1,180.)):
            with self.subTest(direction=direction):
                z=13*direction
                route=DryRoute(tuple((0,70,i*direction) for i in range(14))+((1,70,z),(2,70,z)))
                frames=compile_dry_motion(route,(.5,71.62001037597656,.5),(0.,yaw),max_frames=100)
                turn=next(i for i,f in enumerate(frames) if f.effort and f.look==(0.,-90.))
                coast=frames[turn-1]
                self.assertGreater(abs(frames[turn-2].delta[2]),.0539)
                self.assertEqual((coast.look,coast.effort),((0.,yaw),0.))
                self.assertTrue(0.<abs(coast.delta[2])<=.0539)
                self.assertLessEqual(abs(coast.position[2]-z-.5),.12)
                self.assertGreater(abs(frames[turn].delta[2]),0.)
                self.assertLessEqual(hypot(frames[-1].position[0]-2.5,frames[-1].position[2]-z-.5),.12)
                self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))

    def test_lower_goal_allows_only_proved_dry_ground_cover(self):
        opening=SimpleNamespace(ready=(.5,71.62001037597656,.5),look=(0.,0.))
        goal=XZGoal((0,3))
        start,target,bounds,queries=_route_window(opening,goal)
        end=(0,69,3)
        floors={(0,69,0)}|{(0,68,z) for z in range(1,4)}
        rows={p:(3727763636 if p in floors else _AIR,None)
              for q in queries for p in q.owners}
        reverse=opening_reverse(opening.look)
        def pick(at):
            return _compile_owned_point(at,start,target,bounds,opening,goal,reverse,76)
        route,frames=pick(rows)
        self.assertEqual(route.cells[-1],end)
        grass, litter=2827903781,1541214755
        for cover in (grass,litter):
            for secondary in (None,_AIR):
                with self.subTest(cover=cover,secondary=secondary):
                    self.assertEqual(pick(rows|{end:(cover,secondary)}),(route,frames))
        for unproved in ((grass,1211861802),(litter,1211861802),(4175527249,None)):
            with self.subTest(row=unproved),self.assertRaises(NoDryRoute):
                pick(rows|{end:unproved})

    def test_unknown_support_is_not_used_to_drop(self):
        start=(0,85,0)
        rows={p:(3727763636 if p[1]==84 else _AIR,None)
              for p in standing_box(start,(1,85,2)).owners}
        rows.pop((1,84,2))
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_route(rows,start,(1,2),(0,0,1,2))
        opening=SimpleNamespace(ready=(.5,86.62001037597656,.5))
        _,target,bounds,queries=_route_window(opening,XZGoal((1,2)))
        stone={p:(3727763636 if p[::2]==target else _AIR,None) for q in queries for p in q.owners}
        with self.assertRaisesRegex(NoDryRoute,"goal_stance_blocked_in_window"):
            plan_dry_route(stone,start,target,bounds)
        with self.assertRaisesRegex(NoDryRoute,"goal_stance_blocked_in_window"):
            plan_dry_route(stone,start,target,bounds,goal_y=84)
        stone.pop((1,84,2))  # No proof for the pruned lower foot row.
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_route(stone,start,target,bounds,goal_y=84)
        stone[(1,84,2)]=(3727763636,None)
        stone.pop((2,88,3))  # Required halo of the upper candidate.
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_route(stone,start,target,bounds)

    def test_search_can_avoid_a_reverse_opening_without_discarding_the_goal(self):
        start,end=(5,70,6),(4,70,4)
        roles=standing_box(start,end)
        rows={p:(3727763636 if p in roles.support else _AIR,None) for p in roles.owners}
        look=(0.,0.)
        route=plan_dry_route(rows,start,end[::2],(4,4,5,6),excluded_heading=opening_reverse(look))
        self.assertEqual((route.cells[1],route.cells[-1]),((4,70,6),end))
        ready=(5.5,71.62001037597656,6.5)
        frames=compile_dry_motion(route,ready,look,max_frames=40)
        goal=FootGoal(end)
        self.assertEqual(_compile_owned_point(rows,start,end[::2],(4,4,5,6),
                                              SimpleNamespace(ready=ready,look=look),goal,
                                              opening_reverse(look),40),(route,frames))

    def test_owned_reverse_opening_requires_a_proved_flat_first_edge(self):
        opening=SimpleNamespace(ready=(5.5,71.62001037597656,6.5),look=(0.,0.))
        reverse=opening_reverse(opening.look)
        for drop in (False,True):
            with self.subTest(drop=drop):
                goal=FootGoal((5,69 if drop else 70,3))
                start,target,bounds,queries=_route_window(opening,goal)
                floors={(5,68 if drop and z<6 else 69,z) for z in range(3,7)}
                rows={p:(3727763636 if p in floors else _AIR,None) for q in queries for p in q.owners}
                route=plan_dry_route(rows,start,target,bounds,goal_y=goal.position[1])
                self.assertEqual(route.cells[1],(5,69 if drop else 70,5))
                if drop:
                    with self.assertRaises(NoDryRoute):
                        _compile_owned_point(rows,start,target,bounds,opening,goal,reverse,76)
                    with self.assertRaisesRegex(NoDryMotion,"opening turn"):
                        compile_dry_motion(route,opening.ready,opening.look,max_frames=76,allow_flat_reverse=True)
                else:
                    planned,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,reverse,76)
                    self.assertEqual(planned,route)
                    self.assertEqual(frames[:4],(DryFrame(opening.look,opening.ready,(0.,0.,0.),0.),)*4)
                    self.assertEqual((frames[4].look,frames[4].effort),((0.,180.),1.))
                    self.assertLess(frames[4].delta[2],0.)
                    with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
                        next(_dry_route_candidates(rows,start,target,bounds,max_work=4,excluded_heading=reverse,
                                                   goal_y=70,allow_flat_reverse=True))

    def test_one_rise_requires_lower_runup_and_upper_headroom_and_can_turn(self):
        start,lip,landing,end=(5,70,6),(5,70,7),(5,71,8),(6,71,8)
        bounds=(5,6,6,8)
        owners=standing_box(start,(6,70,8)).owners|standing_box((5,71,6),end).owners
        floors={(x,y-1,z) for x,y,z in (start,lip,landing,end)}
        rows={p:(3727763636 if p in floors else _AIR,None) for p in owners}
        route=plan_dry_route(rows,start,end[::2],bounds)
        self.assertEqual(route.cells,(start,lip,landing,end))
        self.assertEqual(plan_dry_route(rows,start,end[::2],bounds,goal_y=71),route)
        frames=compile_dry_motion(route,(5.5,71.62001037597656,6.5),(0.,0.),max_frames=76)
        edges=[(i,f.jump_edge) for i,f in enumerate(frames) if f.jump_edge]
        self.assertEqual([edge for _,edge in edges],[1,-1])
        self.assertEqual(edges[1][0],edges[0][0]+1)
        self.assertGreater(max(f.position[1] for f in frames),72.85)
        self.assertTrue(any(f.effort and f.look[1]==-90. for f in frames[edges[1][0]+1:]))
        self.assertAlmostEqual(frames[-1].position[1],72.62,places=4)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        with self.assertRaises(NoDryRoute):
            plan_dry_route(rows,lip,end[::2],(5,7,6,8),goal_y=71)
        roof=(5,73,7)  # Clear at walking height, blocked at jump peak.
        with self.assertRaises(NoDryRoute):
            plan_dry_route(rows|{roof:(3727763636,None)},start,end[::2],bounds,goal_y=71)
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_route({p:r for p,r in rows.items() if p!=roof},start,end[::2],bounds,goal_y=71)

    def test_rise_can_condition_a_longer_lower_approach(self):
        route=DryRoute(((0,70,0),(0,70,1),(0,70,2),(0,70,3),
                        (0,71,4),(0,71,5),(1,71,5)))
        frames=compile_dry_motion(route,(.5,71.62001037597656,.5),(0.,0.),max_frames=76)
        press,release=(i for i,frame in enumerate(frames) if frame.jump_edge)
        self.assertEqual((frames[press].jump_edge,frames[release].jump_edge,release-press),(1,-1,1))
        before=frames[press-1]
        self.assertTrue(.095<=3.5-before.position[2]<=.12)
        self.assertTrue(.010<=before.delta[2]<=.018)
        self.assertTrue(any(f.effort and f.look==(0.,-90.) for f in frames[release+1:]))
        self.assertAlmostEqual(frames[-1].position[1],72.62,places=4)
        self.assertLessEqual(hypot(frames[-1].position[0]-1.5,frames[-1].position[2]-5.5),.12)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))

    def test_mixed_route_never_borrows_unproved_third_drop_coast_cell(self):
        heights=(70,70,71,71,70,70,70)
        cells=tuple((0,y,z) for z,y in enumerate(heights))
        route=DryRoute(cells,proved_drop_runout=2)
        short=drop_phases(*cells[3:6])
        long=drop_phases(*cells[3:5],cells[6])
        flat=standing_box(*cells[5:])
        owners=frozenset.union(*(r.owners for r in (*short,*long,flat)))
        floors={(x,y-1,z) for x,y,z in cells}|{(0,72,6)}
        rows={p:(3727763636 if p in floors else _AIR,None) for p in owners}
        self.assertTrue(all(fit(r,rows) is TerrainFit.CLEAR for r in (*short,flat)))
        self.assertIs(fit(long[-1],rows),TerrainFit.BLOCKED)
        ready=(.5,71.62001037597656,.5)
        frames=compile_dry_motion(route,ready,(0.,0.),max_frames=76)
        self.assertEqual([f.jump_edge for f in frames if f.jump_edge],[1,-1])
        self.assertTrue(all(f.position[2]+.30<6 for f in frames if f.position[1]>71.6201))
        self.assertAlmostEqual(frames[-1].position[1],71.62,places=4)
        self.assertLessEqual(abs(frames[-1].position[2]-6.5),.12)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        contact=dry_drop_contact(short,rows)
        self.assertIsNotNone(contact)
        self.assertEqual(contact.clip_y((.5,4.5),70.1,-.3),(70,True))
        resolved=DryRoute(cells,proved_drop_runout=2,_drop_contact=(cells[3],contact))
        clipped=compile_dry_motion(resolved,ready,(0.,0.),max_frames=76)
        self.assertEqual(clipped,frames)
        self.assertEqual([c.signed_y_shortened for f in clipped
                          if (c:=f._drop_cursor) is not None and c.signed_y_shortened is not None],
                         [False,False,False,False,True])
        del rows[(0,69,4)]
        self.assertIsNone(dry_drop_contact(short,rows))
        with self.assertRaisesRegex(NoDryMotion,"drop runout is unproved"):
            compile_dry_motion(DryRoute(cells),ready,(0.,0.),max_frames=76)

    def test_xz_extra_head_rows_do_not_expand_request_but_exact_rise_can(self):
        opening=SimpleNamespace(ready=(5.5,62.62001037597656,6.5))
        _,_,_,(level,)=_route_window(opening,XZGoal((5,8)))
        _,_,_,(rise,)=_route_window(opening,FootGoal((5,62,8)))
        self.assertEqual(level.keys,((0,3,0),))
        self.assertNotIn((5,64,7),level.owners)
        self.assertEqual(rise.keys,((0,3,0),(0,4,0)))
        self.assertIn((5,64,7),rise.owners)

    def test_range_follows_request_scope_and_frame_budget_not_manhattan_limit(self):
        ready=(5.5,71.62001037597656,6.5)
        opening=SimpleNamespace(ready=ready)
        start,target,bounds,(query,)=_route_window(opening,XZGoal((20,6)))
        self.assertEqual(query.keys,((0,4,0),(1,4,0)))
        rows={p:(3727763636 if p[1]==69 else _AIR,None) for p in query.owners}
        route=plan_dry_route(rows,start,target,bounds)
        self.assertEqual((route.cells[0],route.cells[-1],len(route.cells)),((5,70,6),(20,70,6),16))
        self.assertTrue(compile_dry_motion(route,ready,(0.,-90.),max_frames=160))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_motion(route,ready,(0.,-90.),max_frames=25)
        _,_,_,(head,tail)=_route_window(opening,XZGoal((36,6)))
        self.assertEqual((head.keys,tail.keys),(((0,4,0),(1,4,0)),((2,4,0),)))
        self.assertTrue(head.owners.isdisjoint(tail.owners))
        _,_,_,(head,tail)=_route_window(opening,XZGoal((52,6)))
        self.assertEqual((head.keys,tail.keys),(((0,4,0),(1,4,0)),((2,4,0),(3,4,0))))
        self.assertTrue(head.owners.isdisjoint(tail.owners))
        with self.assertRaisesRegex(ValueError,"invalid original terrain scope"):
            _route_window(opening,XZGoal((68,6)))
        with self.assertRaisesRegex(ValueError,"outside_terrain_window"):
            _route_window(opening,XZGoal((5,6)))

    def test_resume_preserves_off_center_pose_and_uses_no_opening_frames(self):
        route=DryRoute(tuple((17,102,z) for z in range(49,45,-1)))
        position=(17.504837036132812,103.62000274658203,49.496795654296875)
        neutral=DryFrame((0.,-90.),position,(0.,0.,0.),0.)
        frames=compile_dry_resume(route,neutral,max_frames=20)
        self.assertEqual(len(frames),20)
        self.assertEqual((frames[0].look,frames[0].effort),((0.,180.),1.))
        self.assertTrue(all(f.position[:2]==position[:2] and not f.jump_edge for f in frames))
        self.assertAlmostEqual(frames[0].position[2],position[2]-.098,places=5)
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_resume(route,neutral,max_frames=19)
        with self.assertRaisesRegex(NoDryMotion,"terminal envelope"):
            wide=DryFrame(neutral.look,(17.6,*position[1:]),neutral.delta,0.)
            compile_dry_resume(route,wide,max_frames=20)
        with self.assertRaisesRegex(NoDryMotion,"neutral stance"):
            moving=DryFrame(neutral.look,position,(0.,0.,.01),0.)
            compile_dry_resume(route,moving,max_frames=20)

    def test_resume_one_elbow_keeps_the_existing_straight_prefix(self):
        spine=tuple((17,102,z) for z in range(49,45,-1))
        terminal=DryFrame((0.,-90.),(17.504837036132812,103.62000274658203,49.496795654296875),
                          (0.,0.,0.),0.)
        straight=compile_dry_resume(DryRoute(spine),terminal,max_frames=27)
        route=DryRoute(spine+((16,102,46),))
        result=compile_dry_resume(route,terminal,max_frames=27)
        self.assertEqual(result[:16],straight[:16])
        self.assertEqual((len(result),result[16].look,len(route.spans)),(27,(0.,90.),2))
        self.assertEqual((result[-1].delta,result[-1].effort),((0.,0.,0.),0.))
        self.assertTrue(all(f.position[1]==terminal.position[1] and not f.jump_edge for f in result))
        for cells in (spine+((16,101,46),), spine+((17,102,47),)):
            with self.subTest(cells=cells),self.assertRaises(NoDryMotion):
                compile_dry_resume(DryRoute(cells),terminal,max_frames=40)


    def test_resume_composes_multiple_right_angles_on_one_input_tape(self):
        cells = tuple((x,72,0) for x in range(9)) + tuple((8,72,z) for z in range(1,6))
        cells += tuple((x,72,5) for x in range(9,13)) + ((12,72,6),)
        terminal = DryFrame((0.,-90.),(.4972686767578125,73.62,.455963134765625),(0.,0.,0.),0.)
        route = DryRoute(cells)
        frames = compile_dry_resume(route,terminal,max_frames=95)
        turns = tuple(f.look[1] for i,f in enumerate(frames)
                      if not i or frames[i-1].look!=f.look)
        self.assertEqual(turns,(-90.,0.,-90.,0.))
        self.assertEqual((len(frames),frames[0].effort,frames[-1].effort,frames[-1].delta),
                         (95,1.,0.,(0.,0.,0.)))
        self.assertTrue(all(f.position[1]==terminal.position[1] and not f.jump_edge for f in frames))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_resume(route,terminal,max_frames=94)

    def test_resume_reuses_one_drop_after_a_level_approach(self):
        cells=((0,85,0),(1,85,0),(1,84,1),(1,84,2))
        route=DryRoute(cells,proved_drop_runout=2)
        terminal=DryFrame((0.,0.),(.5,86.62,.5),(0.,0.,0.),0.)
        frames=compile_dry_resume(route,terminal,max_frames=26)
        self.assertEqual(len(frames),26)
        self.assertEqual((frames[0].effort,frames[0].look,frames[0].position[1]),(1.,(0.,-90.),86.62))
        self.assertTrue(all(not frame.jump_edge for frame in frames))
        self.assertTrue(all(f.position[2]>.30+1+.04 for f in frames if f.position[1]<86.62))
        self.assertIsNone(frames[0]._drop_cursor)
        drops=[(f,f._drop_cursor) for f in frames if f._drop_cursor is not None]
        stages=[c.stage.value for _,c in drops]
        self.assertEqual([v for v in stages if v in ("departing","lower_clamp")],
                         ["departing","lower_clamp"])
        self.assertIn("falling",stages)
        self.assertEqual(stages[-1],"runout")
        self.assertTrue(any(c.horizontal.center(c.origin)!=f.position[::2] for f,c in drops))
        self.assertTrue(all((c.horizontal.carry[0],c.vertical_carry,c.horizontal.carry[1])==f.delta
                            for f,c in drops))
        self.assertEqual((frames[-1].position[1],frames[-1].delta),(85.62,(0.,0.,0.)))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_resume(route,terminal,max_frames=25)
        with self.assertRaisesRegex(NoDryMotion,"straight continuation"):
            compile_dry_resume(DryRoute(cells[:3],proved_drop_runout=2),terminal,max_frames=40)
        # Normal turns on both sides of the same signed drop and straight runout.
        composed=cells+((2,84,2),(3,84,2),(3,84,3))
        routed=DryRoute(composed,proved_drop_runout=2)
        following=compile_dry_resume(routed,terminal,max_frames=48)
        self.assertEqual(following[:len(frames)],frames)
        self.assertEqual((len(following),following[-1].effort,following[-1].delta),
                         (48,0.,(0.,0.,0.)))
        self.assertTrue(all(not f.jump_edge and f.position[1]==85.62 for f in following[len(frames):]))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            compile_dry_resume(routed,terminal,max_frames=47)
        with self.assertRaisesRegex(NoDryMotion,"drop runout is unproved"):
            compile_dry_resume(DryRoute(composed),terminal,max_frames=80)
        with self.assertRaisesRegex(NoDryMotion,"turn needs a right angle"):
            compile_dry_resume(DryRoute(cells+(cells[-2],),proved_drop_runout=2),terminal,max_frames=80)
        with self.assertRaisesRegex(NoDryMotion,"one proved unit drop"):
            higher=(1,86,1),(1,86,2)
            compile_dry_resume(DryRoute((*cells[:2],*higher)),terminal,max_frames=40)

    def test_one_near_search_can_stop_inside_a_disk_with_a_blocked_center(self):
        opening=SimpleNamespace(ready=(.5,84.62001037597656,.5))
        goal=NearXZGoal((-1,2),1.25)
        start,targets,bounds,(query,)=_route_window(opening,goal)
        center=(-1,83,2)
        rows={p:(3727763636 if p[1]==82 or p==center else _AIR,None) for p in query.owners}
        route=plan_dry_region(rows,start,targets,bounds)
        self.assertIn(center,targets)
        self.assertEqual(route.cells,((0,83,0),(0,83,1),(0,83,2)))
        frames=compile_dry_motion(route,opening.ready,(0.,0.),max_frames=88)
        x,_,z=frames[-1].position
        self.assertLessEqual(hypot(x+.5,z-2.5),goal.radius)
        self.assertEqual((goal.position,goal.radius),((-1,2),1.25))
        with self.assertRaisesRegex(ValueError,"unobserved_at_opening"):
            _route_window(SimpleNamespace(ready=(.5,opening.ready[1],2.5)),goal)
        with self.assertRaisesRegex(ValueError,"invalid standing-height box"):
            _route_window(opening,NearXZGoal((10**100,0),1e99))

    def test_fresh_planar_search_uses_the_exact_dry_top_at_integer_height(self):
        opening=SimpleNamespace(ready=(.5,84.62001037597656,.5))
        start, targets, bounds, (query,)=_route_window(opening,NearXZGoal((0,2),.20))
        full, top, bottom, wet=3727763636,2459293329,4063546444,1211861802
        rows={p:(full if p[1]==82 else _AIR,None) for p in query.owners}
        floor=(0,82,1)
        dry=rows|{floor:(top,None)}
        route=plan_dry_region(dry,start,targets,bounds)
        self.assertEqual(route.cells,(start,(0,83,1),(0,83,2)))
        for flat_only in (False,True):
            with self.assertRaises(NoDryRoute):
                plan_dry_route(dry,start,(0,2),bounds,goal_y=83,flat_only=flat_only)
        for bad in ((bottom,None),(top,wet),(0,None),(854981140,None)):
            with self.subTest(floor=bad),self.assertRaises(NoDryRoute):
                plan_dry_region(rows|{floor:bad},start,targets,bounds)

    def test_near_region_can_depart_in_reverse_on_a_proved_level_lane(self):
        opening=SimpleNamespace(ready=(.5,84.62001037597656,.5))
        start,targets,bounds,(query,)=_route_window(opening,NearXZGoal((0,-3),.5))
        rows={p:(3727763636 if p[1]==82 else _AIR,None) for p in query.owners}
        reverse=(0,0,-1)
        with self.assertRaisesRegex(NoDryRoute,"ordinary_plan_unavailable"):
            plan_dry_region(rows,start,targets,bounds,excluded_heading=reverse)
        route=plan_dry_region(rows,start,targets,bounds,excluded_heading=reverse,
                              allow_flat_reverse=True)
        self.assertEqual(route.cells,tuple((0,83,z) for z in range(0,-4,-1)))
        frames=compile_dry_motion(route,opening.ready,(0.,0.),max_frames=40,allow_flat_reverse=True)
        self.assertLessEqual(abs(frames[-1].position[2]+2.5),.12)
        del rows[0,82,-1]
        with self.assertRaisesRegex(NoDryRoute,"geometry_unproven"):
            plan_dry_region(rows,start,targets,bounds,excluded_heading=reverse,allow_flat_reverse=True)


    def test_exact_level_foot_uses_planar_route_only_for_a_proved_endpoint(self):
        opening=SimpleNamespace(ready=(.5,84.62001037597656,.5),look=(0.,0.))
        goal=FootGoal((1,83,2))
        start,_,bounds,(query,)=_route_window(opening,goal)
        full,top,bottom,wet=3727763636,2459293329,4063546444,1211861802
        rows={p:(full if p[1]==82 else _AIR,None) for p in query.owners}
        source,terminal=(0,82,0),(1,82,2)
        dry=rows|{source:(top,None),terminal:(top,None)}
        ordinary,slab=PointSupport.ORDINARY,PointSupport.SAME_PLANE_TOP_SLAB
        reverse=opening_reverse(opening.look)
        self.assertIs(point_support(rows,start,(1,2),83),ordinary)
        self.assertIs(point_support(dry,start,(1,2),83),slab)
        self.assertIs(point_support(dry,start,(1,2),82),ordinary)
        self.assertIs(point_support(dry,start,(1,2),None),slab)
        self.assertIs(point_support(rows|{terminal:(top,None)},start,(1,2),None),ordinary)
        expected=plan_dry_region(dry,start,frozenset((goal.position,)),bounds,excluded_heading=reverse)
        for selected in (goal,XZGoal((1,2))):
            route,frames=_compile_owned_point(dry,start,(1,2),bounds,opening,selected,reverse,40,support=slab)
            self.assertEqual(route,expected)
            self.assertEqual(frames,compile_dry_motion(expected,opening.ready,opening.look,max_frames=40))
        reverse_only=opening_reverse((0.,180.))
        reverse_goal=XZGoal((0,2))
        with self.assertRaisesRegex(NoDryRoute,"ordinary_plan_unavailable"):
            _compile_owned_point(dry,start,(0,2),(0,0,0,2),opening,reverse_goal,reverse_only,40,support=slab)
        for disallowed in ((bottom,None),(top,wet),(_AIR,None)):
            with self.subTest(disallowed=disallowed):
                self.assertIs(point_support(dry|{terminal:disallowed},start,(1,2),83),ordinary)
                self.assertIs(point_support(dry|{source:disallowed},start,(1,2),None),ordinary)
