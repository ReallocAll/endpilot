"""Automatic join radius follows the selected protocol and preserves overrides."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from endpilot.login import JoinSession, _validate_join


class JoinChunkRadiusTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_protocol_sets_default_without_overriding_explicit_values(self):
        for protocol, supplied, expected in ((422, None, 4), (428, None, 4),
                                             (431, None, 8), (2259, None, 8),
                                             (422, 8, 8), (2259, 4, 4)):
            with self.subTest(protocol=protocol, supplied=supplied):
                session = object.__new__(JoinSession)
                session.packets = SimpleNamespace(protocol=SimpleNamespace(number=protocol))
                session._join = AsyncMock()
                packs = MagicMock()
                with patch('endpilot.login.ResourcePackExchange', return_value=packs):
                    await session.join(chunk_radius=supplied)
                self.assertEqual(session._join.await_args.kwargs['chunk_radius'], expected)
                packs.close.assert_called_once_with()

    async def test_join_validation_accepts_auto_and_rejects_invalid_overrides(self):
        _validate_join(None, None, 'en_US', 30, online=False)
        for invalid in (0, 97, True, 1.5):
            with self.subTest(radius=invalid), self.assertRaises(ValueError):
                _validate_join(None, invalid, 'en_US', 30, online=False)
