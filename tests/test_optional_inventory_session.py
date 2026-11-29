import asyncio
import unittest
from unittest.mock import patch

from endpilot import Bot, TextPacketType
from endpilot.inventory import Inventory
from endpilot.protocol import read_batch, write_batch

from test_join import _spawn_transport


class OptionalInventorySessionTests(unittest.IsolatedAsyncioTestCase):
    def test_inventory_option_requires_a_bool(self):
        with self.assertRaisesRegex(TypeError, "inventory_enabled must be bool"):
            Bot(inventory_enabled=None)

    async def test_default_and_disabled_rejoin_with_existing_plugin(self):
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        callback_errors = []
        loop.set_exception_handler(lambda _loop, context: callback_errors.append(context))
        self.addCleanup(loop.set_exception_handler, previous_handler)

        for enabled in (True, False):
            with self.subTest(inventory_enabled=enabled):
                bot = Bot("InventoryObserver", **({} if enabled else {"inventory_enabled": False}))
                self.addAsyncCleanup(bot.close)
                installs, spawns, chat, raw_packets, inventory_instances = [], [], [], [], []
                b = bot.protocol.binding

                class RecordingInventory(Inventory):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.observations = []
                        inventory_instances.append(self)

                    def _on_packet(self, raw):
                        self.observations.append(raw)
                        super()._on_packet(raw)

                def plugin(plugin_bot):
                    installs.append(plugin_bot)

                    def spawn(phase):
                        spawns.append((phase, plugin_bot.player_id))
                        plugin_bot.subscribe_chat(chat.append)
                        plugin_bot.packets.subscribe_raw(raw_packets.append)

                    plugin_bot.subscribe_spawns(spawn)

                def use_flag(runtime_id, active):
                    return b.SetActorDataPacket(id=runtime_id, packed_items=b.SynchedActorData.CopyableDataList(data=[
                        b.DataItemEntry(
                            id=0, payload=b.DataItemInt64Payload(value=(1 << int(b.ActorFlags.USINGITEM)) if active else 0),
                        ),
                    ]))

                def hook(runtime_id, owner):
                    return b.AddActorPacket(
                        runtime_id=runtime_id, entity_id=-runtime_id, actor_type="minecraft:fishing_hook",
                        data=b.SynchedActorData.CopyableDataList(data=[
                            b.DataItemEntry(id=int(b.ActorDataIDs.OWNER), payload=b.DataItemInt64Payload(value=owner)),
                        ]),
                    )

                bot.load_plugin(plugin)
                bot.load_plugin(plugin)
                with patch("endpilot.bot.Inventory", RecordingInventory):
                    for player_id in (23, 27):
                        content = b.InventoryContentPacket(inventory_id=0, slots=[
                            b.SerializedNetworkItemStackDescriptor(id=5, stack_size=1),
                        ])
                        crafting = b.InventoryContentPacket(inventory_id=124, slots=[
                            b.SerializedNetworkItemStackDescriptor(),
                        ] * 41)
                        startup_flags = (use_flag(player_id, True),) if player_id == 23 else ()
                        transport = _spawn_transport(bot.protocol, player_id, content, crafting, *startup_flags)
                        await bot.join_transport(transport, server_address="127.0.0.1:19132",
                                                 load_announced_terrain=False)
                        try:
                            self.assertEqual(bot.game_mode, b.GameType.SURVIVAL)
                            if enabled:
                                inventory = inventory_instances[-1]
                                self.assertIs(bot._inventory, inventory)
                                self.assertTrue(any(raw.packet_id == content.ID for raw in inventory.observations))
                                self.assertEqual(bot.inventory_count(5), 1)
                            else:
                                self.assertIsNone(bot._inventory)
                                self.assertIsNone(bot._containers)
                                self.assertIsNone(bot._item_use.inventory)
                                self.assertIsNone(bot._trading)
                                self.assertEqual(inventory_instances, [])
                                self.assertEqual(bot._recipes._grid_slots, {})
                                sends = len(transport.sent)
                                with self.assertRaisesRegex(RuntimeError, "inventory is disabled"):
                                    bot.inventory_count(5)
                                for action in (
                                    bot.select_hotbar(0), bot.open_inventory_screen(), bot.refresh_personal_inventory(),
                                    bot.click_window_slot(0), bot.craft_recipe_auto("missing", 0),
                                    bot.swap_cursor_with_inventory(0), bot.craft_recipe_grid_to_cursor("missing"),
                                    bot.use_item_on((0, 0, 0)), bot.attack_entity(99), bot.open_trade(99),
                                    bot.edit_book(0, []), bot.consume(), bot.place_block((0, 0, 0), face=1),
                                    bot.cast_rod(), bot.reel_rod(), bot.cancel_fishing(), bot.fish(),
                                ):
                                    with self.assertRaisesRegex(RuntimeError, "inventory is disabled"):
                                        await action
                                self.assertEqual(len(transport.sent), sends)

                            modes = []
                            bot.subscribe_game_mode(modes.append)
                            self.assertIs(bot.using_item, True if player_id == 23 else None)
                            self.assertIsNone(bot.fishing_hook)

                            async def deliver(*updates):
                                marker = b.SetTimePacket(time=420)
                                async with asyncio.TaskGroup() as pending:
                                    barrier = pending.create_task(bot.packets.wait_for_packet(marker.ID, timeout=3))
                                    await asyncio.sleep(0)
                                    transport.received.put_nowait(write_batch(
                                        bot.protocol.encode(packet) for packet in (*updates, marker)
                                    ))
                                    await barrier

                            text = b.packets[9]
                            message = f"hello {player_id}"
                            packets = [content, crafting, b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE),
                                       b.UnlockedRecipesPacket(
                                           packet_type=b.UnlockedRecipesPacket.PacketType.INITIALLY_UNLOCKED_RECIPES,
                                           unlocked_recipes=["minecraft:stick"],
                                       ),
                                       b.AddActorPacket(entity_id=200, runtime_id=99, actor_type="minecraft:cow"),
                                       b.MovePlayerPacket(player_id=player_id,
                                                          pos=b.Vec3(x=1.5, y=65.62, z=2.5), on_ground=True),
                                       text(body=text.AuthorAndMessage(type=TextPacketType.CHAT,
                                                                       author="Peer", message=message))]
                            await deliver(*packets)
                            self.assertEqual(modes, [b.GameType.CREATIVE])
                            self.assertEqual(bot.game_mode, b.GameType.CREATIVE)
                            self.assertEqual(bot.unlocked_recipe_ids, frozenset({"minecraft:stick"}))
                            self.assertEqual([actor.runtime_id for actor in bot.observed_entities], [99])
                            self.assertEqual(chat[-1].message, message)
                            self.assertIn(bot.protocol.encode(content), raw_packets)
                            self.assertIn(bot.protocol.encode(crafting), raw_packets)
                            if not enabled:
                                self.assertEqual(bot._recipes._grid_slots, {})
                                sends = len(transport.sent)
                                with self.assertRaisesRegex(RuntimeError, "inventory is disabled"):
                                    await bot.finish_mining((0, 0, 0))
                                self.assertEqual(len(transport.sent), sends)
                            options_before = len(transport.sent)
                            await bot.set_recipe_book_settings(True)
                            options, = [bot.protocol.decode(raw) for batch in transport.sent[options_before:]
                                        for raw in read_batch(batch) if raw.packet_id == b.SetPlayerInventoryOptionsPacket.ID]
                            self.assertTrue(options.inventory_options.filtering)
                            await deliver(use_flag(player_id, False), use_flag(player_id + 1, True),
                                          hook(101, player_id), hook(102, player_id + 1))
                            self.assertIs(bot.using_item, False)
                            self.assertEqual(bot.fishing_hook.runtime_id, 101)
                            async with asyncio.TaskGroup() as pending:
                                cooldown = pending.create_task(bot.wait_for_item_cooldown(category="fixture", timeout=3))
                                bite = pending.create_task(bot.wait_for_fishing_bite(timeout=3))
                                await asyncio.sleep(0)
                                await deliver(b.PlayerStartItemCooldownPacket(item_category="other", duration_ticks=1),
                                              b.ActorEventPacket(runtime_id=102, event_id=b.ActorEvent.FISHHOOK_HOOKTIME))
                                self.assertFalse(cooldown.done())
                                self.assertFalse(bite.done())
                                await deliver(b.PlayerStartItemCooldownPacket(item_category="fixture", duration_ticks=20),
                                              b.ActorEventPacket(runtime_id=101, event_id=b.ActorEvent.FISHHOOK_HOOKTIME))
                            self.assertEqual((cooldown.result().category, cooldown.result().duration_ticks), ("fixture", 20))
                            self.assertEqual(bite.result().runtime_id, 101)
                            before_input = len(transport.sent)
                            await bot.set_sneaking(True)
                            self.assertGreater(len(transport.sent), before_input)
                            before_chat = len(transport.sent)
                            await bot.send_chat(message)
                            sent = [bot.protocol.decode(raw) for batch in transport.sent[before_chat:]
                                    for raw in read_batch(batch) if raw.packet_id == text.ID]
                            self.assertEqual([packet.body.message for packet in sent], [message])
                        finally:
                            await bot.close()
                self.assertEqual(len(inventory_instances), 2 if enabled else 0)
                self.assertEqual(installs, [bot])
                self.assertEqual(spawns, [("initial", 23), ("initial", 27)])
                self.assertEqual([entry.message for entry in chat], ["hello 23", "hello 27"])
        self.assertEqual(callback_errors, [])
