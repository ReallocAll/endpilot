"""An opt-in parked pickup may end its approach only on the current search proof."""
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

from endpilot._route_execution import _FollowSearchEvidence
from endpilot._route_follow import park_outside


class PickupPark(IsolatedAsyncioTestCase):
    async def test_only_current_no_input_pickup_ends_the_park(self):
        cell, position, target = (0, 78, 0), (.5, 79.62, .5), (2.5, 78.125, .75)
        for mode in ("eligible", "changed_terrain", "airborne", "changed_actor", "follow",
                     "input", "default", "stopped", "shifted", "range_limited"):
            with self.subTest(mode=mode):
                on_parked = Mock()
                plan = NS(start=cell, status="range_limited" if mode=="range_limited" else "unknown")
                search = _FollowSearchEvidence(
                    plan, NS(point=target), NS(current=mode != "changed_terrain"),
                    approach=None, source_position=position, equivalent_window=None,
                )
                pickup = NS(on_parked=None if mode=="default" else on_parked,
                            live=lambda: object(), supported=lambda _: (target, mode!="airborne"),
                            anchor=lambda: None if mode=="changed_actor" else target)
                actor = NS(input_position=(.6,79.62,.5) if mode=="shifted" else position, _ray_pose_current=True,
                           _foot_cell=lambda _: cell, _positions=NS(sequence=1))
                owner = NS(actor=actor, goal_spec=NS(pickup=None if mode=="follow" else pickup),
                           controls=NS(release_input=False), surfaces=NS(horizontal_speed=lambda: 0.),
                           budget=NS(input_frames_handed_off=mode=="input", expanded=20, remaining=200),
                           world=NS(rules=NS(max_expansions=2048)), cursor=NS(retire=Mock(), aimed_cell=None),
                           tracking=NS(follow_wait=None,parked=False), invalidate=Mock(),
                           interrupted=lambda: "stopped" if mode=="stopped" else None,
                           outcome=lambda status, **kwargs: (status, kwargs["reason"]))
                result = await park_outside(owner,search,cell)
                if mode=="eligible":
                    self.assertEqual(result, ("unknown","pickup_parked"))
                    on_parked.assert_called_once_with()
                    self.assertFalse(owner.tracking.parked)
                else:
                    on_parked.assert_not_called()
                    if mode in ("stopped", "shifted"):
                        self.assertFalse(owner.tracking.parked)
                    else:
                        self.assertIsNone(result)
                        self.assertIs(owner.tracking.follow_wait.search,search)
