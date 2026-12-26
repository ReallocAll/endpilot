"""The first normal one-cell descent can start at a verified stationary spawn."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot.block_data import _lookup_state_ids
from endpilot.blocks import Blocks
from endpilot.movement import Movement, PositionObservation
from endpilot.protocol import Protocol
from endpilot.simulation import PlayerSimulationState, _ordinary_launch_pose, _ordinary_step_edge


def runtime(name, **properties):
    return _lookup_state_ids("minecraft:" + name, properties)[1]


AIR = runtime("air")
FLOOR = runtime("grass_block")
PLANT = runtime("short_grass")
WATER = runtime("water", liquid_depth=0)
SOURCE = (3, 64, 3)
LANDING = (4, 63, 3)


class InitialDescentContact(TestCase):
    def fixture(self, *, x=3.5, feet_y=64., ground=None):
        packets = SimpleNamespace(protocol=Protocol(2225))
        owner = Movement(packets, 17, _gap_jump_allowed=lambda: True)
        blocks = Blocks(packets, owner, None, hashed_runtime_ids=True,
                        player_game_type="SURVIVAL")
        pose = (x, feet_y + 1.62, 3.5)
        owner.position = owner._input_position = pose
        owner._position_observation = PositionObservation(pose, "MovePlayer", 2)
        owner._position_sequence = 2
        owner._observed_feet_ride_epoch = 0  # accepted ordinary local-player report, no vehicle
        owner._ray_pose_current = True
        owner._observed_ground = ground
        for bx in range(0, 8):
            for bz in range(0, 8):
                for y in range(60, 68):
                    top = 63 if bx <= 3 else 62
                    blocks._updates[bx, y, bz, 0] = FLOOR if y <= top else AIR
                    blocks._updates[bx, y, bz, 1] = AIR
        blocks._updates[*SOURCE, 0] = PLANT
        return owner, blocks

    def test_stable_own_pose_can_start_normal_drop_without_flat_history(self):
        owner, blocks = self.fixture()
        self.assertIsNone(owner._navigation_ordinary_start(blocks))
        self.assertTrue(owner._settled_unreported_descent_origin(blocks, SOURCE))
        eye = owner._input_position
        feet = eye[0], eye[1] - 1.62, eye[2]
        launch = _ordinary_launch_pose(blocks, SOURCE, lambda: (feet, (0., 0.)))
        self.assertIsInstance(launch, PlayerSimulationState)
        edge = _ordinary_step_edge(blocks, LANDING, "drop", launch, axial_source=SOURCE)
        self.assertTrue(edge.frames)
        self.assertIsNone(owner._observed_ground)

    def test_unknown_wet_blocked_or_missing_support_is_not_evidence(self):
        for fault in ("floor", "aux", "wet", "blocked"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture()
                if fault == "floor":
                    blocks._updates[3, 63, 3, 0] = AIR
                elif fault == "aux":
                    del blocks._updates[*SOURCE, 1]
                elif fault == "wet":
                    blocks._updates[*SOURCE, 1] = WATER
                else:
                    blocks._updates[3, 65, 3, 0] = FLOOR
                self.assertFalse(owner._settled_unreported_descent_origin(blocks, SOURCE))

    def test_unsettled_false_or_changed_own_pose_never_authorize(self):
        for fault in ("false_ground", "offcenter", "floating", "moving", "teleport",
                      "external", "cancel", "changed", "release"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture(
                    x=3.8 if fault == "offcenter" else 3.5,
                    feet_y=64.1 if fault == "floating" else 64.,
                    ground=False if fault == "false_ground" else None)
                if fault == "moving":
                    owner._velocity = (.1, 0., 0.)
                elif fault == "teleport":
                    owner._teleport_pending = 2
                elif fault == "external":
                    owner._external_motion_position_sequence = 2
                elif fault == "cancel":
                    owner._stop_requested = True
                elif fault == "changed":
                    owner.position = (3.6, 65.62, 3.5)
                elif fault == "release":
                    owner._unconfirmed_ground_release_tick = 2
                self.assertFalse(owner._settled_unreported_descent_origin(blocks, SOURCE))

    def test_fixed_mining_reuses_supported_unreported_origin(self):
        owner, blocks = self.fixture()
        for source in ("MovePlayer", "Respawn"):
            owner._position_observation = PositionObservation(owner.position, source, owner._position_sequence)
            self.assertIsNotNone(owner._fixed_mining_stance(blocks, survival=True))
            self.assertIsNone(owner.state.on_ground)
            self.assertIsNone(owner.state.predicted_support_contact)

    def test_fixed_mining_denies_unproved_or_nonordinary_origin(self):
        for fault in ("floor", "missing_floor", "aux", "wet", "blocked", "false_ground",
                      "offcenter", "floating", "moving", "teleport", "external",
                      "cancel", "changed", "release", "no_anchor", "other_source",
                      "different_sequence", "different_observed_eye"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture(
                    x=3.8 if fault == "offcenter" else 3.5,
                    feet_y=64.1 if fault == "floating" else 64.,
                    ground=False if fault == "false_ground" else None)
                if fault == "floor":
                    blocks._updates[3, 63, 3, 0] = AIR
                elif fault == "missing_floor":
                    del blocks._updates[3, 63, 3, 0]
                elif fault == "aux":
                    del blocks._updates[*SOURCE, 1]
                elif fault == "wet":
                    blocks._updates[*SOURCE, 1] = WATER
                elif fault == "blocked":
                    blocks._updates[3, 65, 3, 0] = FLOOR
                elif fault == "moving":
                    owner._velocity = (.1, 0., 0.)
                elif fault == "teleport":
                    owner._teleport_pending = 2
                elif fault == "external":
                    owner._external_motion_position_sequence = 2
                elif fault == "cancel":
                    owner._stop_requested = True
                elif fault == "changed":
                    owner.position = (3.6, 65.62, 3.5)
                elif fault == "release":
                    owner._unconfirmed_ground_release_tick = 2
                elif fault == "no_anchor":
                    owner._position_observation = None
                elif fault == "other_source":
                    owner._position_observation = PositionObservation(owner.position, "ChangeDimension", 2)
                elif fault == "different_sequence":
                    owner._position_observation = PositionObservation(owner.position, "Respawn", 1)
                elif fault == "different_observed_eye":
                    owner._position_observation = PositionObservation((3.6, 65.62, 3.5), "Respawn", 2)
                self.assertIsNone(owner._fixed_mining_stance(blocks, survival=True))
                self.assertIsNone(owner.state.predicted_support_contact)
