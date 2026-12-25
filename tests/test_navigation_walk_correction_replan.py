"""Correction recovery requires a fresh accepted report and a remaining budget."""
from unittest import TestCase
from endpilot.movement import PositionObservation, _fresh_walk_correction


class WalkCorrectionRecovery(TestCase):
    def setUp(self):
        self.position = (-131.54364, 72.62001, -38.2533)
        self.cell = (-132, 71, -39)
        self.observation = PositionObservation(self.position, "CorrectPlayerMovePrediction", 3)

    def check(self, observation, position, sequence=2, seen=(), **kwargs):
        return _fresh_walk_correction(observation, position, sequence, seen, self.cell,
                                      **({"remaining": 64, "expired": False, "stopped": False} | kwargs))

    def test_new_own_position_allows_reproof(self):
        self.assertTrue(self.check(self.observation, self.position))

    def test_no_proof_from_a_stale_or_unrelated_position(self):
        self.assertFalse(self.check(None, self.position))
        self.assertFalse(self.check(self.observation, self.position, sequence=3))
        self.assertFalse(self.check(PositionObservation(self.position, "MovePlayer", 3), self.position))
        self.assertFalse(self.check(self.observation, tuple(list(self.position))))

    def test_seen_cell_and_terminal_conditions_stop_reproof(self):
        self.assertFalse(self.check(self.observation, self.position, seen={self.cell}))
        self.assertFalse(self.check(self.observation, self.position, remaining=0))
        self.assertFalse(self.check(self.observation, self.position, expired=True))
        self.assertFalse(self.check(self.observation, self.position, stopped=True))
