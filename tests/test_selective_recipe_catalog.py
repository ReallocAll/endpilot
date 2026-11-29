import asyncio
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot.protocol import RawPacket, read_batch, write_batch
from endpilot.recipes import Recipes
from endpilot.scoreboard import Scoreboard

from test_join import FakeTransport


class SelectiveRecipeCatalogTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, bot, before_spawn=(), after_spawn=(), *, player_id=17):
        protocol, b = bot.protocol, bot.protocol.binding
        transport = FakeTransport()
        settings = b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        start = b.StartGamePacket(runtime_id=player_id, entity_id=player_id, settings=b.LevelSettings(
            game_rules=b.GameRulesChangedPacketData(rules=[b.GameRule(name="doLimitedCrafting", value=True)]),
        ))
        spawn = b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN)
        transport.received.put_nowait(write_batch([protocol.encode(settings)]))
        transport.received.put_nowait(write_batch(
            packet if isinstance(packet, RawPacket) else protocol.encode(packet)
            for packet in (start, *before_spawn, spawn, *after_spawn)
        ))
        return transport

    async def join(self, bot, transport):
        await bot.join_transport(transport, server_address="127.0.0.1:19132", load_announced_terrain=False)

    def announcements(self, bot, recipe_id):
        protocol, b = bot.protocol, bot.protocol.binding
        return tuple(map(protocol.encode, (
            b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                recipe_id=recipe_id, net_id=4, tag="crafting_table",
                results=[b.SerializedNetworkItemInstanceDescriptor(id=5, stack_size=1)],
            )]),
            b.UnlockedRecipesPacket(packet_type=b.UnlockedRecipesPacket.PacketType.INITIALLY_UNLOCKED_RECIPES,
                                    unlocked_recipes=[recipe_id]),
        )))

    def watch_tail(self, bot, marker):
        reached, raw = asyncio.Event(), []

        def observe(packet):
            raw.append(packet)
            if packet == marker:
                reached.set()

        stop = bot.subscribe_spawns(lambda _phase: bot.packets.subscribe_raw(observe))
        self.addCleanup(stop)
        return reached, raw

    def test_load_builtin_handlers_accepts_only_bool_and_preserves_conflicts(self):
        for invalid in (0, 1, None, "false"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(TypeError, "load_builtin_handlers must be bool"):
                Bot(load_builtin_handlers=invalid)
        with self.assertRaisesRegex(ValueError, r"display_handlers\['titles'\] and builtin_handlers\['titles'\] overlap"):
            Bot(load_builtin_handlers=False, display_handlers={"titles": True}, builtin_handlers={"titles": None})
        with self.assertRaisesRegex(ValueError, r"scoreboard_factory and builtin_handlers\['scoreboard'\] overlap"):
            Bot(load_builtin_handlers=False, scoreboard_factory=None, builtin_handlers={"scoreboard": True})

    async def test_explicit_legacy_handlers_and_catalog_are_enabled_with_inventory_off(self):
        scoreboard_calls = []

        def scoreboard(packets, startup):
            scoreboard_calls.append(startup)
            return Scoreboard(packets, startup)

        bot = Bot(load_builtin_handlers=False, inventory_enabled=False, scoreboard_factory=scoreboard,
                  display_handlers={"titles": True}, builtin_handlers={"chat": True, "recipe_catalog": True})
        self.addAsyncCleanup(bot.close)
        startup = self.announcements(bot, "test:startup")
        await self.join(bot, self.transport(bot, startup))
        self.assertEqual([recipe.recipe_id for recipe in await bot.wait_for_recipes(timeout=1)], ["test:startup"])
        self.assertEqual(bot.get_recipe(4).recipe_id, "test:startup")
        self.assertEqual(bot.unlocked_recipe_ids, {"test:startup"})
        self.assertIsNone(bot.plan_recipe_delta(4))
        self.assertTrue(bot.limited_crafting)
        self.assertEqual(scoreboard_calls, [()])
        self.assertIsNotNone(bot.scoreboard)
        bot.subscribe_titles(self.fail)()
        bot.subscribe_chat(self.fail)()
        with self.assertRaisesRegex(RuntimeError, "world feedback is disabled"):
            await bot.wait_for_sound()
        with self.assertRaisesRegex(RuntimeError, "fishing is disabled"):
            _ = bot.fishing_hook
        with self.assertRaisesRegex(RuntimeError, "inventory is disabled"):
            await bot.craft_recipe_auto(4, 0)

    async def assert_catalog_disabled(self, bot, transport):
        previous = tuple(transport.sent)
        for query in (lambda: bot.recipes, lambda: bot.unlocked_recipe_ids, lambda: bot.get_recipe(4),
                      lambda: bot.recipes_all("item"), lambda: bot.recipes_for("item"),
                      lambda: bot.plan_recipe_delta(4)):
            with self.assertRaisesRegex(RuntimeError, "^recipe catalog is disabled$"):
                query()
        for action in (bot.wait_for_recipes(), bot.craft_recipe_auto(4, 0), bot.craft_recipe_grid(4, 0),
                       bot.craft_recipe_grid_to_cursor(4)):
            with self.assertRaisesRegex(RuntimeError, "^recipe catalog is disabled$"):
                await action
        self.assertEqual(tuple(transport.sent), previous)

    async def test_disabled_catalog_does_not_retain_startup_or_decode_live_announcements(self):
        modes = ({"load_builtin_handlers": False}, {"builtin_handlers": {"recipe_catalog": False}},
                 {"builtin_handlers": {"recipe_catalog": None}, "inventory_enabled": False})
        for options in modes:
            with self.subTest(options=options):
                bot = Bot(**options)
                self.addAsyncCleanup(bot.close)
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = bot.recipes
                initial = self.announcements(bot, "test:before")
                live = self.announcements(bot, "test:after")
                marker = bot.protocol.encode(bot.protocol.binding.SetTimePacket(time=60))
                reached, received = self.watch_tail(bot, marker)
                transport = self.transport(bot, initial, (*live, marker))
                seen_at_start = []
                start = bot._start_session

                def record_start(session, **kwargs):
                    seen_at_start.extend(session.crafting_data_packets)
                    start(session, **kwargs)

                with (patch.object(bot, "_start_session", side_effect=record_start),
                      patch.object(Recipes, "load") as load, patch.object(Recipes, "_load_unlocked") as unlock):
                    await self.join(bot, transport)
                    await asyncio.wait_for(reached.wait(), timeout=1)
                    self.assertEqual(seen_at_start, [])
                    self.assertEqual([raw for raw in received if raw.packet_id in {part.packet_id for part in live}],
                                     list(live))
                    load.assert_not_called()
                    unlock.assert_not_called()
                self.assertTrue(bot.limited_crafting)
                await self.assert_catalog_disabled(bot, transport)
                await bot.set_recipe_book_settings(True)
                latest, = read_batch(transport.sent[-1])
                self.assertTrue(bot.protocol.decode(latest).inventory_options.filtering)
                if not options.get("inventory_enabled", True):
                    self.assertIsNone(bot._recipes)
                await bot.close()

    async def test_factory_gets_ordered_startup_and_live_once_on_each_join(self):
        installed = []
        order = []

        class Listener:
            def __init__(self, packets, startup):
                self.startup = startup
                self.live = []
                self.packets = packets
                b = packets.protocol.binding

                def observe(raw):
                    if raw.packet_id in (b.CraftingDataPacket.ID, b.UnlockedRecipesPacket.ID):
                        self.live.append(raw)

                self.unsubscribe = packets.subscribe_raw(observe)
                installed.append(self)
                order.append("factory")

            def close(self):
                self.unsubscribe()
                order.append("close")

        bot = Bot(load_builtin_handlers=False, builtin_handlers={"recipe_catalog": Listener})
        self.addAsyncCleanup(bot.close)
        bot.subscribe_spawns(order.append)
        for player_id in (18, 19):
            initial = self.announcements(bot, f"test:start{player_id}")
            live = (initial[0], *self.announcements(bot, f"test:live{player_id}")[1:])
            marker = bot.protocol.encode(bot.protocol.binding.SetTimePacket(time=player_id))
            reached, received = self.watch_tail(bot, marker)
            transport = self.transport(bot, initial, (*live, marker), player_id=player_id)
            with patch.object(Recipes, "load") as sdk_load:
                await self.join(bot, transport)
                await asyncio.wait_for(reached.wait(), timeout=1)
                sdk_load.assert_not_called()
            self.assertEqual(installed[-1].startup, initial)
            self.assertIs(installed[-1].packets, bot.packets)
            self.assertEqual(installed[-1].live, list(live))
            self.assertEqual(received[:2], list(live))
            await self.assert_catalog_disabled(bot, transport)
            await bot.close()
            self.assertTrue(transport.closed)
        self.assertIsNot(installed[0].packets, installed[1].packets)
        self.assertEqual(len(installed[0].live), 2)
        self.assertEqual(order, ["factory", "initial", "close"] * 2)

    async def test_factory_failure_preserves_error_and_cancelled_handoff_closes_handler(self):
        primary = ValueError("catalog factory failed")
        spawns, installed, closed = [], [], []

        class Listener:
            def close(self):
                closed.append(self)

        def factory(_packets, _startup):
            if not installed:
                installed.append(None)
                raise primary
            listener = Listener()
            installed.append(listener)
            if len(installed) == 2:
                asyncio.current_task().cancel("catalog factory cancelled")
            return listener

        bot = Bot(builtin_handlers={"recipe_catalog": factory})
        self.addAsyncCleanup(bot.close)
        bot.subscribe_spawns(spawns.append)
        failed = self.transport(bot)
        with self.assertRaises(ValueError) as error:
            await self.join(bot, failed)
        self.assertIs(error.exception, primary)
        self.assertTrue(failed.closed)
        cancelled = self.transport(bot)
        with self.assertRaisesRegex(asyncio.CancelledError, "catalog factory cancelled"):
            await asyncio.create_task(self.join(bot, cancelled))
        self.assertTrue(cancelled.closed)
        self.assertEqual(spawns, [])
        self.assertEqual(closed, [installed[1]])
        await self.join(bot, self.transport(bot))
        self.assertEqual(spawns, ["initial"])
        await bot.close()
        self.assertEqual(closed, installed[1:])
