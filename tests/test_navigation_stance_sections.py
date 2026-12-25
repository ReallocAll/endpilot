"""Initial stance observation must progress across a published section boundary."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot.movement import Movement


class StanceSections(IsolatedAsyncioTestCase):
    async def test_remaining_head_section_and_no_repeat(self):
        for foot, head in (((0,4,0),(0,5,0)), ((-1,-1,-1),(-1,0,-1))):
            with self.subTest(foot=foot):
                seen={foot}
                async def observe(blocks, keys, current):
                    self.assertEqual(keys,{head})
                    seen.update(keys)
                    return True
                blocks=SimpleNamespace(dimension_id=0, _section_range=lambda _: (-4,20),
                                       _section_observed=seen.__contains__, _requestable_column=lambda _: object())
                owner=SimpleNamespace(_observe_navigation_terrain=AsyncMock(side_effect=observe))
                refreshed=set()
                self.assertTrue(await Movement._refresh_navigation_stance_terrain(owner,blocks,{foot,head},refreshed,lambda:True))
                self.assertEqual(refreshed,{head})
                # A later invalidation must not create an unbounded request loop.
                seen.remove(head)
                self.assertFalse(await Movement._refresh_navigation_stance_terrain(owner,blocks,{head},refreshed,lambda:True))
                owner._observe_navigation_terrain.assert_awaited_once()

    async def test_no_progress_refusal_or_unpublished_never_allow_stance(self):
        head=(0,5,0)
        for response in (True,False):
            blocks=SimpleNamespace(dimension_id=0,_section_range=lambda _: (-4,20),
                                   _section_observed=lambda _:False,_requestable_column=lambda _: object())
            owner=SimpleNamespace(_observe_navigation_terrain=AsyncMock(return_value=response))
            refreshed=set()
            self.assertFalse(await Movement._refresh_navigation_stance_terrain(owner,blocks,{head},refreshed,lambda:True))
            self.assertEqual(refreshed,set())
            blocks._requestable_column=lambda _:None
            self.assertFalse(await Movement._refresh_navigation_stance_terrain(owner,blocks,{head},refreshed,lambda:True))
            self.assertFalse(await Movement._refresh_navigation_stance_terrain(owner,blocks,{head},refreshed,lambda:False))
            owner._observe_navigation_terrain.assert_awaited_once()
