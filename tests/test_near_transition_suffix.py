"""A settled transition may retain an ordinary suffix to a still-current goal."""
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import (AllGoal, BlockFaceGoal, BlockFaceMatch, BlockInteractionGoal,
                      BlockInteractionMatch, EntityNearGoal, FootGoal, NearGoal, YGoal)
from endpilot.movement import Movement
from endpilot._navigation_goals import _GoalState
from endpilot.navigation import NavigationEdit, NavigationPlan, NavigationRules
from endpilot._route_execution import ActiveRoute, RouteCandidate
from endpilot._route_search import RouteSearch
from endpilot._route_arrival import retain_ordinary_transition_arrival


class Active(list):
    def __init__(self, goal):
        super().__init__([(0, 65, 0), (1, 65, 0)])
        self.suffix = NS(plan=NS(goal=goal, status="found"), endpoint=(1, 65, 0))

    def remaining_suffix(self, landing):
        return self.suffix


class NearTransitionSuffix(IsolatedAsyncioTestCase):
    @staticmethod
    def owner(goal, *, target=None, current=None, matched=True, edge=True,
              point=(1., 65., 0.), partial=False, advances=True):
        route = Active(goal)
        if partial:
            route.suffix.plan.status = "partial"
        actors = NS(_navigation_target=lambda *a, **k: None if current is None else (current, point))
        actor = NS(_entities=NS(actors=actors), _idle_motion=NS(contact_at=lambda *a: None))
        world = NS(window_origins=None, rules=NS(max_digs=0, max_placements=0),
                   blocks=object(), graph=NS(check_goal=lambda *a: (matched, None)))
        cursor = NS(goal=goal, route=route, preferred_goal=None, terrain_prefix=False,
                    action=None, handoffs=(), passage_pause=False)
        leases = NS(passage_hold=False, opened_passages=(), pressure_passages=(), unrestored_passage=None)
        def resolve(goal):
            if isinstance(goal, (FootGoal, YGoal)):
                return _GoalState(goal)
            if isinstance(goal, EntityNearGoal):
                return NS(point=Movement._navigation_entity_feet(actor, goal, {goal: target}))
            return NS(point=point)

        owner = NS(world=world, actor=actor, cursor=cursor, leases=leases, bound_target=target,
                   edits=NS(edit_submitted=False), goal_spec=NS(pickup=None, follow_wake=None),
                   launch=NS(parkour_ground_cells=()), travel=NS(ladder_deck=None, water_footing=None),
                   planner=NS(resolve_search_goal=resolve),
                   partial_advances=lambda *a: advances,
                   edges=NS(walks=lambda *a, **k: edge), flat_watch=NS(update=lambda _: None))
        return owner

    async def retain(self, owner, *, landed=True, changed=None, source=(0, 66, 0)):
        stamp = NS(changed_reason=lambda _: changed)
        with patch("endpilot._route_arrival.transition_completion_stamp", return_value=stamp), \
             patch("endpilot._route_arrival.ordinary_transition_arrival_proven", return_value=landed), \
             patch("endpilot._route_arrival.anchor_transition_suffix") as anchor:
            result = await retain_ordinary_transition_arrival(owner, source, (0, 65, 0), completion_stamp=stamp)
        self.assertEqual(anchor.called, result)
        return result

    async def test_uphill_approach_retains_only_a_current_route_to_the_edit(self):
        source, landing, stance, target = (0,64,0), (0,65,0), (1,65,0), (2,65,0)
        for mode in ("current", "height", "lost_ray", "tower", "wrong_height", "terrain", "stock", "placement", "submitted", "at_edit",
                     "partial", "edge", "other_source", "lost_pose"):
            with self.subTest(mode=mode):
                goal = YGoal(66) if mode == "wrong_height" else YGoal(65) if mode == "height" else FootGoal(target)
                owner = self.owner(goal, edge=mode!="edge")
                owner.actor._stationary_mining_pose = lambda: None if mode == "lost_ray" else object()
                at_edit = mode in ("at_edit", "height", "lost_ray", "tower", "wrong_height")
                position = landing if mode == "tower" else (1 if at_edit else 2, 64, 0)
                edit = NavigationEdit("place", landing if at_edit else stance, position, "minecraft:dirt")
                rules = NavigationRules(max_placements=1, support_block="minecraft:dirt")
                plan = NavigationPlan(goal, rules, 0, source, "partial" if mode=="partial" else "found",
                                      (source, landing, stance, target), edits=(edit,))
                proof = NS(current=mode != "terrain"), "stock", NS(current=lambda: mode != "placement")
                active = ActiveRoute(RouteCandidate(plan, stamp=proof), 1, ())
                active.consume_through(source)
                owner.cursor.route = active
                owner.cursor.action = edit
                owner.world.rules = rules
                owner.edits.edit_submitted = mode=="submitted"
                owner.planner.search_rules = lambda: rules
                owner.planner.edit_resources = lambda r, request: "changed" if mode == "stock" else "stock"
                owner.planner.edit_observations = lambda g, resources, *, owns_sneak: resources
                owner.planner.edit_proof_current = RouteSearch.edit_proof_current.__get__(owner.planner)
                result = await self.retain(owner, source=(1,64,0) if mode=="other_source" else source,
                                           changed="position_changed" if mode=="lost_pose" else None)
                self.assertEqual(result, mode in ("current", "at_edit", "height"))
                self.assertIs(active.action, edit)
                self.assertNotIn(target, active)

    async def test_near_requires_fresh_goal_match_and_proved_landing_and_edge(self):
        goal = NearGoal((1.5, 65., .5), 1.)
        self.assertTrue(await self.retain(self.owner(goal)))
        self.assertFalse(await self.retain(self.owner(goal, matched=False)))
        self.assertFalse(await self.retain(self.owner(goal, point=None)))
        self.assertTrue(await self.retain(self.owner(goal, partial=True)))
        self.assertFalse(await self.retain(self.owner(goal, partial=True, advances=False)))
        self.assertFalse(await self.retain(self.owner(goal, edge=False)))
        self.assertFalse(await self.retain(self.owner(goal), landed=False))
        self.assertFalse(await self.retain(self.owner(goal), changed="position_changed"))

    async def test_terminal_foot_retains_only_current_settled_unedited_arrival(self):
        source, landing = (0, 64, 0), (0, 65, 0)
        goal = FootGoal(landing)
        for mode in ("current", "lost_pose", "terrain", "edits", "permission", "submitted", "different_goal"):
            with self.subTest(mode=mode):
                owner = self.owner(goal, edge=False)
                owner.edits.edit_submitted = mode == "submitted"
                rules = NavigationRules(max_digs=int(mode in ("permission", "edits", "submitted")), max_placements=0)
                edits = (NavigationEdit("dig", source, landing, "minecraft:dirt"),) if mode == "edits" else ()
                plan_goal = FootGoal((1, 65, 0)) if mode == "different_goal" else goal
                plan = NavigationPlan(plan_goal, rules, 0, source, "found", (source, landing), edits=edits)
                active = ActiveRoute(RouteCandidate(plan), 1, ())
                active.consume_through(source)
                owner.cursor.route = active
                owner.world.rules = rules
                self.assertEqual(
                    await self.retain(owner, landed=mode != "lost_pose", source=source,
                                      changed="terrain_changed" if mode == "terrain" else None),
                    mode in ("current", "permission"),
                )

    async def test_entity_requires_same_bound_actor_and_current_match(self):
        goal = EntityNearGoal(41, 1., expected_actor_type="minecraft:pig")
        actor = object()
        self.assertTrue(await self.retain(self.owner(goal, target=actor, current=actor)))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=object())))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=None)))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=actor, matched=False)))
        self.assertFalse(await self.retain(self.owner(goal, target=None, current=actor)))


class FaceInteractionTransitionSuffix(IsolatedAsyncioTestCase):
    async def try_retain(self, goal, *, match_change=None, release_change=None, edge=True):
        position=(2,65,0)
        matches=(BlockFaceMatch(position,4),BlockInteractionMatch(position,4,(0.,.5,.5)))
        owner=NearTransitionSuffix.owner(goal, edge=edge)
        route=owner.cursor.route
        if isinstance(goal.goals[0], BlockInteractionGoal):
            matches = tuple(reversed(matches))
        route.suffix.plan.matches=matches
        route.suffix.plan.endpoint=route.suffix.endpoint
        route.suffix.matches=lambda active: active is route
        block=NS(is_air=False,runtime_id=1)
        terrain_current=True
        settled=release_change is None

        def observed_block(cell):
            self.assertEqual(cell,position)
            return block

        owner.world.blocks=NS(observed_block=observed_block)
        owner.world.graph.check_goal=lambda *a:(True,matches if match_change is None else match_change)
        owner.actor._stop_requested=False
        owner.expired=lambda:False
        owner.motion=NS(unconfirmed_ground_release_tick=None)
        owner.controls=NS(release_input=True)
        owner.surfaces=NS(horizontal_speed=lambda:0.)
        owner.budget=NS(remaining=10)
        owner.planner.edit_resources=None
        stamp=NS(changed_reason=lambda _:None,same_report_and_terrain=lambda _:terrain_current)

        async def release(*_a,**kwargs):
            nonlocal block,terrain_current,settled
            self.assertTrue(kwargs["guard"]())
            if release_change=="target":
                block=NS(is_air=False,runtime_id=2)
            else:
                terrain_current=False
            settled=True
            return True

        with (patch("endpilot._route_arrival.transition_completion_stamp",return_value=stamp),
              patch("endpilot._route_arrival.ordinary_transition_arrival_proven",
                    side_effect=lambda *_a,**kw:settled or kw.get("settling",False)),
              patch("endpilot._route_arrival.can_release_input",return_value=True),
              patch("endpilot._route_arrival.release_route_input",AsyncMock(side_effect=release)),
              patch("endpilot._route_arrival.anchor_transition_suffix") as anchor):
            result=await retain_ordinary_transition_arrival(owner,(0,66,0),(0,65,0),completion_stamp=stamp)
        self.assertEqual(anchor.called,result)
        return result

    async def test_same_block_conjunction_retains_only_an_unchanged_proved_suffix(self):
        position=(2,65,0)
        face=BlockFaceGoal(position)
        click=BlockInteractionGoal(position)
        for goal in (AllGoal((face,click)),AllGoal((click,face))):
            with self.subTest(goal=goal):
                self.assertTrue(await self.try_retain(goal))
        goal=AllGoal((face,click))
        for changed_click in (BlockInteractionMatch(position,5,(0.,.5,.5)),
                              BlockInteractionMatch(position,4,(0.,.6,.5))):
            with self.subTest(changed_click=changed_click):
                self.assertFalse(await self.try_retain(goal,match_change=(BlockFaceMatch(position,4),changed_click)))
        self.assertFalse(await self.try_retain(goal,match_change=()))
        self.assertFalse(await self.try_retain(goal,match_change=(BlockFaceMatch(position,5),
            BlockInteractionMatch(position,4,(0.,.5,.5)))))
        self.assertFalse(await self.try_retain(goal,release_change="target"))
        self.assertFalse(await self.try_retain(goal,release_change="terrain"))
        self.assertFalse(await self.try_retain(goal,edge=False))

    async def test_different_block_and_extra_predicates_do_not_enter_the_suffix_path(self):
        click=BlockInteractionGoal((2,65,0))
        face=BlockFaceGoal(click.position)
        self.assertFalse(await self.try_retain(AllGoal((BlockFaceGoal((3,65,0)),click))))
        self.assertFalse(await self.try_retain(AllGoal((face,click,FootGoal((1,65,0))))))
