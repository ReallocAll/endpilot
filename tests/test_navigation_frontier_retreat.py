"""Normal owned reader with artificial signed replies only; neither real 006 nor a native run."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_navigation_dry_contract as stock


class FrontierRetreatContracts(IsolatedAsyncioTestCase):
    async def _case(self, published, forward_search_spent=False):
        first_wall = frozenset((x,y,z) for x in range(-2,8) for y in range(64,70) for z in range(-5,-1))
        slopes = frozenset((x,y,z) for x in range(0,16) for y in range(64,70) for z in range(-32,-21))
        no_new_route = frozenset((x,y,z) for x in range(-16,0) for y in range(64,70) for z in range(-32,-16))
        columns={(-1,0),(0,0),(-1,-1),(0,-1),(0,-2)}
        if published:
            columns.add((-1,-2))
        bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(
            self,dynamic_goal=(13,-32),dynamic_columns=sorted(columns),
            opening_ready=(.5,65.62001037597656,.5))
        p,b=bot.protocol,bot.protocol.binding
        driver=bot._owned_dry_session
        reader,owner=bot.packets._reader_task,bot.packets._input_owner
        clock=stock._VirtualInputClock()
        read_calls=[]
        retreat_calls=[]
        scope_checks=[]
        from endpilot import _navigation_owned_session as product
        original=product.propose_frontier
        scope=product.has_local_retreat_scope

        def check_scope(*args,**kwargs):
            scope_checks.append(len(driver._reads))
            return scope(*args,**kwargs)

        def observe(*args, **kwargs):
            if kwargs.get("retreat"):
                retreat_calls.append(kwargs["budget"])
            from endpilot._navigation_plan import NoDryRoute
            try:
                return original(*args,**kwargs)
            except NoDryRoute as failure:
                # Fault injection removes the proof that the forward search
                # left its attempt budget untouched. It grants nothing.
                if forward_search_spent and len(driver._reads)==2 and not kwargs.get("resume_drop"):
                    failure.no_signed_candidate=False
                raise

        async def emitted(packet):
            self.assertIs(bot.packets._reader_task,reader)
            self.assertIs(bot.packets._input_owner,owner)
            if type(packet) is b.SubChunkRequestPacket:
                q=driver._query
                self.assertTrue(all(set(old.keys).isdisjoint(q.keys) for old,_ in read_calls))
                self.assertTrue(q.owners<=driver._registered_owners)
                read_calls.append((q,driver._definite_frames))
                self.assertLessEqual(len(read_calls),3)
                wall=(first_wall,slopes,no_new_route)[len(read_calls)-1]
                wire.emit(stock.dry_reply(p,SimpleNamespace(query=q,start=(0,64,0)),extra_obstacles=wall))

        wire.on_send=emitted
        with (patch.object(bot._session,"clock",clock),
              patch.object(product,"perf_counter_ns",new=clock.now),
              patch.object(product,"sleep",new=clock.sleep),
              patch.object(product,"propose_frontier",new=observe),
              patch.object(product,"has_local_retreat_scope",new=check_scope)):
            result=await bot.navigate(goal,ticks=400,timeout=30)
        self.assertEqual(result.reason,"frontier_geometry_unproven")
        self.assertEqual(result.status,"unknown")
        self.assertIsNone(result.stand_position)
        self.assertEqual(sum(r.header==144 for r in wire.sent_raw),result.frames)
        explored=published and not forward_search_spent
        self.assertEqual([c[0].keys for c in read_calls[1:]],
                         [((0,3,-2),(0,4,-2))] +
                         ([((-1,3,-2),(-1,4,-2))] if explored else []))
        self.assertEqual(scope_checks,[] if forward_search_spent else [2])
        self.assertEqual(len(retreat_calls),int(explored))
        if explored:
            self.assertGreater(read_calls[2][1],read_calls[1][1])  # exploration advanced a neutral cut
            self.assertEqual(read_calls[2][1],result.frames)  # no AUTH after the bad third artificial receipt
        else:
            self.assertEqual(read_calls[1][1],result.frames)
        return result.frames

    async def test_single_exploration_stops_on_artificial_blocked_third_reply(self):
        more=await self._case(True)
        less=await self._case(False)
        self.assertGreater(more,less)
        self.assertEqual(less,await self._case(True,forward_search_spent=True))
