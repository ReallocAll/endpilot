"""Offline application intent example contracts (not device/protocol tests)."""

import unittest
from unittest.mock import AsyncMock

from examples.pointer_walk import ForwardGesture, submit_event


class PointerWalkExample(unittest.IsolatedAsyncioTestCase):
    async def test_completed_gestures_use_normal_bounded_walk(self):
        bot = AsyncMock()
        bot.walk_forward.return_value = 20
        gesture = ForwardGesture()
        events = [
            ("pointerdown", 1),
            ("pointermove", 1, "forward"),
            ("pointerdown", 1),  # duplicate down does not erase intent
            ("pointermove", 1, "forward"),
            ("pointerdown", 2),
            ("pointermove", 2, "forward"),
            ("pointerup", 2),
            ("pointerup", 1),
            ("lostpointercapture", 1),
            ("pointermove", 1, "forward"),
            ("pointerup", 1),
            # Pointer identifiers may legitimately be reused.
            ("pointerdown", 1),
            ("pointermove", 1, "forward"),
            ("pointerup", 1),
        ]
        results = [await submit_event(bot, gesture, *event) for event in events]
        self.assertEqual(results, [None] * 7 + [20] + [None] * 5 + [20])
        self.assertEqual(bot.walk_forward.await_count, 2)
        self.assertEqual([call.args for call in bot.walk_forward.await_args_list],
                         [(20,), (20,)])

    async def test_abandoned_or_empty_gestures_submit_nothing(self):
        bot = AsyncMock()
        gesture = ForwardGesture()
        for terminal in ("pointercancel", "lostpointercapture"):
            events = [
                ("pointerdown", 1),
                ("pointermove", 1, "forward"),
                (terminal, 1),
                ("pointerup", 1),
                ("pointermove", 1, "forward"),
            ]
            for event in events:
                self.assertIsNone(await submit_event(bot, gesture, *event))
        for event in (
            ("pointermove", 3, "forward"),
            ("pointerup", 3),
            ("pointerdown", 4),
            ("pointerup", 4),
            ("pointerdown", 5),
            ("pointermove", 5, "forward"),
            ("pointermove", 5, None),  # gesture leaves the recognized region
            ("pointerup", 5),
        ):
            self.assertIsNone(await submit_event(bot, gesture, *event))
        bot.walk_forward.assert_not_awaited()
