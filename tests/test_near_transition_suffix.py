"""A settled transition may retain an ordinary suffix to a still-current near goal."""
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import EntityNearGoal, NearGoal
from endpilot.movement import Movement
from endpilot._route_arrival import retain_ordinary_transition_arrival


class Active(list):
    def __init__(self, goal):
        super().__init__([(0, 65, 0), (1, 65, 0)])
        self.suffix = NS(plan=NS(goal=goal, status="found"), endpoint=(1, 65, 0))

    def remaining_suffix(self, landing):
        return self.suffix


class NearTransitionSuffix(IsolatedAsyncioTestCase):
    def owner(self, goal, *, target=None, current=None, matched=True, edge=True,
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

    async def retain(self, owner, *, landed=True, changed=None):
        stamp = NS(changed_reason=lambda _: changed)
        with patch("endpilot._route_arrival.transition_completion_stamp", return_value=stamp), \
             patch("endpilot._route_arrival.ordinary_transition_arrival_proven", return_value=landed), \
             patch("endpilot._route_arrival.anchor_transition_suffix") as anchor:
            result = await retain_ordinary_transition_arrival(owner, (0, 66, 0), (0, 65, 0), completion_stamp=stamp)
        self.assertEqual(anchor.called, result)
        return result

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

    async def test_entity_requires_same_bound_actor_and_current_match(self):
        goal = EntityNearGoal(41, 1., expected_actor_type="minecraft:pig")
        actor = object()
        self.assertTrue(await self.retain(self.owner(goal, target=actor, current=actor)))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=object())))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=None)))
        self.assertFalse(await self.retain(self.owner(goal, target=actor, current=actor, matched=False)))
        self.assertFalse(await self.retain(self.owner(goal, target=None, current=actor)))
