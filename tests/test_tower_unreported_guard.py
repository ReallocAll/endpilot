"""Tower admission must not invent a server ground report."""
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

from endpilot._route_edits import EditAttempt


class TowerGroundGuard(TestCase):
    def fixture(self, ground, witness):
        blocks = NS(terrain=NS(flat_stance=Mock(return_value=True)))
        actor = NS(input_position=(.5, 67.62, .5), _stop_requested=False,
                   _can_send_input=True, _stationary_mining_pose=Mock(return_value=object()),
                   _foot_cell=Mock(return_value=(0, 66, 0)),
                   _at_standing_height=Mock(return_value=True),
                   _standard_ground_motion=Mock(return_value=True),
                   _navigation_ascent_boost=Mock(return_value=0),
                   _ordinary_prediction_pose=Mock(return_value=object()),
                   _supported_stationary_input=Mock(return_value=witness))
        owner = NS(actor=actor, world=NS(blocks=blocks),
                   reports=NS(observed_ground=ground, teleport_pending=None),
                   motion=NS(velocity=(0., 0., 0.), pending_landing=None,
                             fall_velocity=None, jump_was_pressed=False),
                   surfaces=NS(at_center=Mock(return_value=True), horizontal_speed=Mock(return_value=0.)),
                   goal_spec=NS(follow_wake=None), dimension_is_current=Mock(return_value=True),
                   expired=Mock(return_value=False))
        attempt=EditAttempt(owner)
        attempt.origin_task=NS(cancelling=lambda:0)
        attempt.initial_cancellations=0
        attempt.tower_launch=None
        attempt.tower=(0,67,0)
        attempt.edit=NS(stance=(0,66,0))
        attempt.tower_column_clear=Mock(return_value=True)
        return attempt, actor

    def test_unknown_ground_needs_current_navigation_owned_support(self):
        attempt, actor = self.fixture(None, object())
        self.assertTrue(attempt.valid_stance())
        actor._supported_stationary_input.assert_called_once_with(attempt.owner.world.blocks, owner="navigation")
        actor._supported_stationary_input.return_value = None
        self.assertFalse(attempt.valid_stance())

    def test_explicit_airborne_is_never_rescued_by_support(self):
        attempt, actor = self.fixture(False, object())
        self.assertFalse(attempt.valid_stance())
        actor._supported_stationary_input.assert_not_called()

    def test_reported_ground_still_requires_rest_and_clear_column(self):
        attempt, actor = self.fixture(True, None)
        self.assertTrue(attempt.valid_stance())
        actor._supported_stationary_input.assert_not_called()
        attempt.owner.motion.velocity=(.01,0.,0.)
        self.assertFalse(attempt.valid_stance())
        attempt.owner.motion.velocity=(0.,0.,0.)
        attempt.tower_column_clear.return_value=False
        self.assertFalse(attempt.valid_stance())

    def test_unresolved_actor_blocks_every_tower_height(self):
        blocks = object()
        actor = NS(_navigation_placement_boxes=Mock(return_value=()))
        attempt = EditAttempt(NS(world=NS(blocks=blocks), actor=actor))
        attempt.edit = NS(stance=(0, 64, 0), position=(0, 64, 0))
        with patch("endpilot._route_edits._tower_column", return_value=True):
            self.assertTrue(attempt.tower_column_clear())
            for y in range(64, 68):
                actor._navigation_placement_boxes.return_value = (((0, y, 0), (1, y + 1, 1)),)
                self.assertFalse(attempt.tower_column_clear())
            actor._navigation_placement_boxes.assert_called_with(blocks, unresolved_near=(0, 64, 0))
