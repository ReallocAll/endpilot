import asyncio
from collections import Counter
from dataclasses import FrozenInstanceError, replace
import hashlib
from io import BytesIO
import json
import re
from struct import pack_into
import unittest
from unittest.mock import patch
from uuid import UUID
from zipfile import ZipFile

from endpilot import (
    Bot, BuiltinResourcePack, LoginRefused, ResourcePackAcceptance, ResourcePackCancelled, ResourcePackDecision,
    ResourcePackError, TextPacketType,
)
from endpilot import resource_packs
from endpilot.protocol import read_batch
from endpilot.transport._nethernet_http import _NetherNetUnavailable

from test_boss_bars import BatchTransport


_FIRST = UUID("57470537-6208-4b41-83f5-5c2bf2b559ab")
_SECOND = UUID("13370e9e-90dc-4b16-84b4-7c112cc36581")
_THIRD = UUID("36d8a980-36f5-44b5-8848-67a79505cca6")
_BUILTIN = UUID("0fba4063-dba1-4281-9b89-ff9390653530")
_OTHER_BUILTIN = UUID("d34cfa4b-2ad1-453d-a0db-668b429a3ea0")
_MARKER = "texts/en_US.lang"
_SUBPACKS = [
    {"folder_name": "blue", "name": "Blue Variant", "memory_tier": 6, "memory_performance_tier": 1},
    {"folder_name": "green", "name": "Green Variant", "memory_tier": 12, "memory_performance_tier": 2},
]


class PackTransport(BatchTransport):
    def __init__(self, protocol):
        super().__init__(protocol)
        self.outgoing = asyncio.Queue()
        self.network_settings_sent = False

    async def send(self, data):
        if not self.network_settings_sent:
            self.network_settings_sent = True
            return
        for raw in read_batch(data[1:]):
            if raw.packet_id in (8, 84, 340):
                self.outgoing.put_nowait(self.protocol.decode(raw))


def archive_bytes(pack_id, value, comment=b"", *, manifest_fields=None, files=None):
    manifest = {
        "format_version": 2,
        "header": {"uuid": str(pack_id), "version": [1, 0, 0]},
        "modules": [{"type": "resources"}],
    }
    if manifest_fields is not None:
        manifest.update(manifest_fields)
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.comment = comment
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr(_MARKER, value)
        if files is not None:
            for name, payload in files.items():
                archive.writestr(name, payload)
    return data.getvalue()


class ResourcePackArchiveTests(unittest.TestCase):
    def setUp(self):
        self.details = resource_packs.ResourcePackDetails(_FIRST, "1.0.0", 0, "", False, False, False)

    def test_acceptance_requires_a_positive_integer_budget(self):
        for value in (0, -1, True, False, 1.0, "1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "positive integer"):
                ResourcePackAcceptance(max_total_archive_bytes=value)
        decision = ResourcePackAcceptance(max_total_archive_bytes=1)
        self.assertEqual(decision.max_total_archive_bytes, 1)
        with self.assertRaises(FrozenInstanceError):
            decision.max_total_archive_bytes = 2

    def test_ordinary_archive_at_the_entry_limit_with_comment(self):
        data = archive_bytes(_FIRST, b"fixture", comment=b"fixture archive")
        files, size, count = resource_packs._load_archive(BytesIO(data), self.details, 4096, 2)
        self.assertEqual(count, 2)
        self.assertEqual(size, sum(map(len, files.values())))
        self.assertEqual(files[_MARKER], b"fixture")

    def test_entry_limit_applies_before_opening_zipfile(self):
        data = archive_bytes(_FIRST, b"fixture")
        with patch.object(resource_packs, "ZipFile") as open_archive:
            with self.assertRaisesRegex(ResourcePackError, "ZIP entry limit"):
                resource_packs._load_archive(BytesIO(data), self.details, 4096, 1)
            open_archive.assert_not_called()

    def test_declared_count_matches_the_small_archive_directory_before_opening_zipfile(self):
        data = bytearray(archive_bytes(_FIRST, b"fixture"))
        footer = data.rindex(b"PK\x05\x06")
        for declared in (1, 3):
            with self.subTest(declared=declared):
                pack_into("<HH", data, footer + 8, declared, declared)
                with patch.object(resource_packs, "ZipFile") as open_archive:
                    with self.assertRaisesRegex(ResourcePackError, "does not match its declared entries"):
                        resource_packs._load_archive(BytesIO(data), self.details, 4096, 3)
                    open_archive.assert_not_called()

    def test_invalid_subpack_declarations_are_rejected(self):
        expected = replace(self.details, subpack_name="blue")
        for declarations in (None, {}, ["blue"], [{}], [_SUBPACKS[0], _SUBPACKS[0]],
                             [_SUBPACKS[0], {"folder_name": "../green"}],
                             [_SUBPACKS[0], {"folder_name": "green\\nested"}],
                             [_SUBPACKS[0], {"folder_name": "green\x00"}]):
            with self.subTest(declarations=declarations):
                data = archive_bytes(_FIRST, b"base", manifest_fields={"subpacks": declarations},
                                     files={f"subpacks/blue/{_MARKER}": b"blue"})
                with self.assertRaisesRegex(ResourcePackError, "subpack declarations|subpack folder name"):
                    resource_packs._load_archive(BytesIO(data), expected, 4096, 20)

    def test_subpack_choice_requires_a_manifest_folder_and_archive_directory(self):
        data = archive_bytes(_FIRST, b"base", manifest_fields={"subpacks": _SUBPACKS},
                             files={f"subpacks/green/{_MARKER}": b"green", "subpacks/blue": b"file"})
        for selected, message in (("", "did not select"), ("red", "missing from the manifest"),
                                  ("blue", "directory is missing")):
            with self.subTest(selected=selected):
                with self.assertRaisesRegex(ResourcePackError, message):
                    resource_packs._load_archive(BytesIO(data), replace(self.details, subpack_name=selected),
                                                 4096, 20)

    def test_unselected_members_remain_subject_to_all_archive_checks(self):
        fields = {"subpacks": _SUBPACKS}
        selected = {f"subpacks/blue/{_MARKER}": b"blue"}
        expected = replace(self.details, subpack_name="blue")
        data = archive_bytes(_FIRST, b"base", manifest_fields=fields,
                             files={**selected, "subpacks/green/../outside.txt": b"unsafe"})
        with self.assertRaisesRegex(ResourcePackError, "unsupported archive path"):
            resource_packs._load_archive(BytesIO(data), expected, 4096, 20)
        data = archive_bytes(_FIRST, b"base", manifest_fields=fields,
                             files={**selected, "subpacks/green/large.txt": b"a" * 4096})
        with self.assertRaisesRegex(ResourcePackError, "in-memory index limit"):
            resource_packs._load_archive(BytesIO(data), expected, 4096, 20)
        with self.assertRaisesRegex(ResourcePackError, "ZIP entry limit"):
            resource_packs._load_archive(BytesIO(data), expected, 8192, 3)


class ResourcePackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.make_connection()

    def make_connection(self, *, protocol=2225, chat_languages=None):
        self.bot = Bot("PackFixture", protocol=protocol, chat_languages=chat_languages)
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        self.transport = self.make_transport(self.bot)

    def make_transport(self, bot):
        transport = PackTransport(bot.protocol)
        b = bot.protocol.binding
        transport.deliver(b.NetworkSettingsPacket(
            compression_algorithm=b.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
        ), compressed_connection=False)
        return transport

    async def join(self, on_offer=None):
        with patch("endpilot.transport.nethernet.connect", return_value=self.transport):
            await self.bot.join_nethernet("http://127.0.0.1:19132", timeout=2, on_resource_packs=on_offer)

    async def outgoing(self):
        async with asyncio.timeout(1):
            return await self.transport.outgoing.get()

    def info(self, pack_ids, *, required=False, key="", subpacks=None, addon=False, scripts=False):
        b = self.b
        subpacks = {} if subpacks is None else subpacks
        packs = [
            b.PackInfoData(pack_id_version=b.PackIdVersion(id=pack_id, version=b.SemVersion(version="1.0.0")),
                           pack_size=50, content_key=key, subpack_name=subpacks.get(pack_id, ""),
                           is_addon_pack=addon, has_scripts=scripts)
            for pack_id in pack_ids
        ]
        return b.ResourcePacksInfoPacket(resource_pack_required=required, has_addon_packs=addon, resource_packs=packs)

    def stack(self, *pack_ids, subpacks=None, versions=None, required=False):
        subpacks = {} if subpacks is None else subpacks
        versions = {} if versions is None else versions
        return self.b.ResourcePackStackPacket(texture_pack_required=required, texture_pack_ids_and_versions=[
            self.b.PackInstanceId(pack_id=str(pack_id), version=versions.get(pack_id, "1.0.0"),
                                  subpack_name=subpacks.get(pack_id, ""))
            for pack_id in pack_ids
        ])

    def metadata(self, pack_id, data, chunk_size, *, hash_data=None, premium=False, pack_type=None):
        return self.b.ResourcePackDataInfoPacket(
            resource_name=f"{pack_id}_1.0.0", file_size=len(data), chunk_size=chunk_size,
            nb_chunks=(len(data) + chunk_size - 1) // chunk_size,
            pack_type=self.b.PackType.RESOURCES if pack_type is None else pack_type,
            file_hash=hashlib.sha256(data if hash_data is None else hash_data).digest(), is_premium=premium,
        )

    def chunk(self, pack_id, index, offset, data):
        return self.b.ResourcePackChunkDataPacket(
            resource_name=f"{pack_id}_1.0.0", chunk_id=index, byte_offset=offset, data=data,
        )

    def start_game(self):
        self.transport.deliver(self.b.StartGamePacket(runtime_id=11, entity_id=45),
                               self.b.PlayStatusPacket(status=3))

    async def test_stack_loads_from_sequential_data_with_pipelined_descriptors(self):
        b = self.b
        decisions = []

        async def accept(offer):
            decisions.append(offer)
            return ResourcePackDecision.ACCEPT

        pending = asyncio.create_task(self.join(accept))
        self.transport.deliver(self.info((_FIRST, _SECOND), required=True))
        downloading = (await self.outgoing()).response
        self.assertEqual(downloading.downloading_packs, [f"{_FIRST}_1.0.0", f"{_SECOND}_1.0.0"])
        self.assertTrue(decisions[0].required)
        self.assertEqual([(item.pack_id, item.version, item.size) for item in decisions[0].packs],
                         [(_FIRST, "1.0.0", 50), (_SECOND, "1.0.0", 50)])
        first_title = "First resource pack"
        first = archive_bytes(_FIRST, b"first", manifest_fields={
            "header": {"name": first_title, "uuid": str(_FIRST), "version": [1, 0, 0]},
        })
        second = archive_bytes(_SECOND, b"second")
        split = len(first) - 15
        self.transport.deliver(self.metadata(_FIRST, first, split), self.metadata(_SECOND, second, len(second)))
        for pack_id, index, offset, data in (
            (_FIRST, 0, 0, first[:split]), (_FIRST, 1, split, first[split:]), (_SECOND, 0, 0, second),
        ):
            request = await self.outgoing()
            self.assertEqual((request.resource_name, request.chunk), (f"{pack_id}_1.0.0", index))
            self.transport.deliver(self.chunk(pack_id, index, offset, data))
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackClientResponsePacket.DownloadingFinished)
        self.assertIsNone(self.bot.resource_pack_index)

        # Stack order, rather than download order, decides the selected file.
        self.transport.deliver(self.stack(str(_SECOND).upper(), _FIRST.hex))
        self.assertIsInstance((await self.outgoing()).response,
                              b.ResourcePackClientResponsePacket.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertEqual(index.read(_MARKER), b"first")
        header = json.loads(index.read("manifest.json"))["header"]
        self.assertEqual((header["name"], UUID(header["uuid"])), (first_title, _FIRST))
        self.assertEqual([(pack.pack_id, pack.size, pack.sha256) for pack in index.packs], [
            (_SECOND, len(second), hashlib.sha256(second).hexdigest()),
            (_FIRST, len(first), hashlib.sha256(first).hexdigest()),
        ])
        self.assertEqual([pack.subpack_name for pack in index.packs], ["", ""])
        with self.assertRaises(TypeError):
            index.resources[_MARKER] = b"mutated"
        await self.bot.close()
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertEqual(index.read(_MARKER), b"first")

    async def deliver_complete_archive(self, pack_id, data):
        self.transport.deliver(self.metadata(pack_id, data, len(data)))
        request = await self.outgoing()
        self.assertEqual((request.resource_name, request.chunk), (f"{pack_id}_1.0.0", 0))
        self.transport.deliver(self.chunk(pack_id, 0, 0, data))

    async def test_custom_budget_counts_actual_descriptors_across_packs(self):
        first = archive_bytes(_FIRST, b"one")
        second = archive_bytes(_SECOND, b"two")
        for shortfall in (0, 1):
            with self.subTest(shortfall=shortfall):
                await self.bot.close()
                self.make_connection()
                b = self.b.ResourcePackClientResponsePacket

                async def accept(offer):
                    self.assertEqual([pack.size for pack in offer.packs], [50, 50])
                    return ResourcePackAcceptance(max_total_archive_bytes=len(first) + len(second) - shortfall)

                pending = asyncio.create_task(self.join(accept))
                self.transport.deliver(self.info((_FIRST, _SECOND)))
                self.assertEqual((await self.outgoing()).response.downloading_packs,
                                 [f"{_FIRST}_1.0.0", f"{_SECOND}_1.0.0"])
                await self.deliver_complete_archive(_FIRST, first)
                self.assertIsNone(self.bot.resource_pack_index)
                if shortfall:
                    self.transport.deliver(self.metadata(_SECOND, second, len(second)))
                    with self.assertRaisesRegex(ResourcePackError, "archive budget exceeded"):
                        await pending
                    self.assertIsNone(self.bot.resource_pack_index)
                    self.assertTrue(self.transport.closed and self.transport.outgoing.empty())
                    continue
                await self.deliver_complete_archive(_SECOND, second)
                self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
                self.transport.deliver(self.stack(_FIRST, _SECOND))
                self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
                self.start_game()
                await pending
                self.assertEqual([pack.size for pack in self.bot.resource_pack_index.packs], [len(first), len(second)])
                self.assertEqual(self.bot.resource_pack_index.read(_MARKER), b"two")

    async def test_custom_budget_preserves_descriptor_validation_and_chunk_limit(self):
        data = archive_bytes(_FIRST, b"fixture")
        for bad_hash_length in (False, True):
            with self.subTest(bad_hash_length=bad_hash_length):
                await self.bot.close()
                self.make_connection()
                if bad_hash_length:
                    # Both metadata and budget are invalid. The metadata failure takes precedence.
                    budget = 1
                    descriptor = self.metadata(_FIRST, data, len(data))
                    descriptor.file_hash = b"short"
                else:
                    budget = 128 * 1024 * 1024
                    descriptor = self.metadata(_FIRST, data, 64 * 1024 * 1024 + 1)
                pending = asyncio.create_task(self.join(lambda offer: ResourcePackAcceptance(budget)))
                self.transport.deliver(self.info((_FIRST,)))
                await self.outgoing()
                self.transport.deliver(descriptor)
                with self.assertRaisesRegex(ResourcePackError, "invalid resource-pack download size, chunk count or SHA-256"):
                    await pending
                self.assertIsNone(self.bot.resource_pack_index)
                self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_concurrent_joins_keep_independent_archive_budgets(self):
        data = archive_bytes(_FIRST, b"fixture")
        other = Bot("OtherPackFixture", protocol=2225)
        self.addAsyncCleanup(other.close)
        first, second = self.transport, self.make_transport(other)
        wires = {19132: first, 19133: second}
        for wire in wires.values():
            wire.deliver(self.info((_FIRST,)))

        def connection(address, **options):
            return wires[int(address.rsplit(":", 1)[1])]

        with patch("endpilot.transport.nethernet.connect", side_effect=connection):
            allowed = asyncio.create_task(self.bot.join_nethernet(
                "http://127.0.0.1:19132", timeout=2, on_resource_packs=lambda offer: ResourcePackAcceptance(len(data)),
            ))
            self.addAsyncCleanup(self.cancel_join, allowed)
            await self.outgoing()
            denied = asyncio.create_task(other.join_nethernet(
                "http://127.0.0.1:19133", timeout=2, on_resource_packs=lambda offer: ResourcePackAcceptance(len(data) - 1),
            ))
            self.addAsyncCleanup(self.cancel_join, denied)
            await asyncio.wait_for(second.outgoing.get(), 1)
            second.deliver(self.metadata(_FIRST, data, len(data)))
            with self.assertRaisesRegex(ResourcePackError, "archive budget exceeded"):
                await denied
            self.assertTrue(second.closed and second.outgoing.empty())
            self.assertIsNone(other.resource_pack_index)
            await self.deliver_complete_archive(_FIRST, data)
            await self.outgoing()
            first.deliver(self.stack(_FIRST))
            await self.outgoing()
            self.start_game()
            await allowed
        self.assertEqual(self.bot.resource_pack_index.read(_MARKER), b"fixture")

    async def cancel_join(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_cancelled_download_does_not_spend_the_next_joins_budget(self):
        first = archive_bytes(_FIRST, b"first")
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackAcceptance(len(first))))
        self.addAsyncCleanup(self.cancel_join, pending)
        self.transport.deliver(self.info((_FIRST,)))
        await self.outgoing()
        split = len(first) - 20
        self.transport.deliver(self.metadata(_FIRST, first, split))
        self.assertEqual((await self.outgoing()).chunk, 0)
        self.transport.deliver(self.chunk(_FIRST, 0, 0, first[:split]))
        self.assertEqual((await self.outgoing()).chunk, 1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())
        self.assertIsNone(self.bot.resource_pack_index)

        self.transport = self.make_transport(self.bot)
        second = archive_bytes(_FIRST, b"second, longer archive")
        retry = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.addAsyncCleanup(self.cancel_join, retry)
        self.transport.deliver(self.info((_FIRST,)))
        await self.outgoing()
        await self.deliver_complete_archive(_FIRST, second)
        await self.outgoing()
        self.transport.deliver(self.stack(_FIRST))
        await self.outgoing()
        self.start_game()
        await retry
        self.assertEqual(self.bot.resource_pack_index.read(_MARKER), b"second, longer archive")

    async def test_addon_marked_resource_pack_loads_through_the_normal_stack(self):
        b = self.b.ResourcePackClientResponsePacket

        def accept(offer):
            pack, = offer.packs
            self.assertEqual((pack.pack_id, pack.version), (_FIRST, "1.0.0"))
            self.assertTrue(pack.is_addon)
            self.assertFalse(pack.encrypted or pack.has_scripts)
            return ResourcePackDecision.ACCEPT

        pending = asyncio.create_task(self.join(accept))
        self.transport.deliver(self.info((_FIRST,), required=True, addon=True))
        self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_FIRST}_1.0.0"])
        metadata = {"product_type": "addon"}
        data = archive_bytes(_FIRST, b"fixture", manifest_fields={"metadata": metadata})
        await self.deliver_complete_archive(_FIRST, data)
        self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
        self.assertIsNone(self.bot.resource_pack_index)
        self.transport.deliver(self.stack(_FIRST))
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertEqual(index.read(_MARKER), b"fixture")
        self.assertEqual(json.loads(index.read("manifest.json"))["metadata"], metadata)
        pack, = index.packs
        self.assertEqual((pack.pack_id, pack.sha256), (_FIRST, hashlib.sha256(data).hexdigest()))

    async def test_pack_level_addon_disables_local_recipe_tags_after_loading(self):
        b = self.b
        recipe = b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
            recipe_id="test:tagged_planks", net_id=1, tag="crafting_table",
            ingredients=[b.SerializedRecipeIngredient(descriptor={"item_tag": "minecraft:planks"},
                                                      stack_size=1, aux_value=32767)],
            results=[b.SerializedNetworkItemInstanceDescriptor(id=2, stack_size=1)],
        )])
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=1, name="minecraft:birch_planks"),
                                                b.ItemData(id=2, name="minecraft:stick")])
        inventory = b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[
            b.SerializedNetworkItemStackDescriptor(id=1, stack_size=1),
        ])
        settings = b.LevelSettings(game_rules=b.GameRulesChangedPacketData(rules=[
            b.GameRule(name="doLimitedCrafting", value=False),
        ]))

        for pack_addon in (False, True):
            with self.subTest(pack_addon=pack_addon):
                if pack_addon:
                    await self.bot.close()
                    self.transport = PackTransport(self.bot.protocol)
                    self.transport.deliver(b.NetworkSettingsPacket(
                        compression_algorithm=b.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
                    ), compressed_connection=False)
                first = self.info((_FIRST,)).resource_packs
                second = self.info((_SECOND,), addon=pack_addon).resource_packs
                offers = []

                def accept(offer):
                    offers.append(tuple(pack.is_addon for pack in offer.packs))
                    return ResourcePackDecision.ACCEPT

                pending = asyncio.create_task(self.join(accept))
                self.transport.deliver(b.ResourcePacksInfoPacket(has_addon_packs=False, resource_packs=first + second))
                self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_FIRST}_1.0.0", f"{_SECOND}_1.0.0"])
                await self.deliver_complete_archive(_FIRST, archive_bytes(_FIRST, b"ordinary"))
                await self.deliver_complete_archive(_SECOND, archive_bytes(_SECOND, b"second"))
                self.assertIsInstance((await self.outgoing()).response, b.ResourcePackClientResponsePacket.DownloadingFinished)
                self.transport.deliver(self.stack(_FIRST, _SECOND))
                self.assertIsInstance((await self.outgoing()).response, b.ResourcePackClientResponsePacket.ResourcePackStackFinished)
                self.transport.deliver(
                    b.StartGamePacket(runtime_id=11, entity_id=45, server_version="1.26.66", settings=settings),
                    recipe, registry, inventory, b.PlayStatusPacket(status=3),
                )
                await pending
                self.assertEqual(offers, [(False, pack_addon)])
                self.assertEqual(self.bot.resource_pack_index.read(_MARKER), b"second")
                announced, = self.bot.recipes_all("stick", grid_size=2)
                if pack_addon:
                    self.assertEqual(self.bot.recipes_for("stick", grid_size=2), ())
                    self.assertIsNone(self.bot.plan_recipe_delta(announced.recipe_id))
                else:
                    self.assertEqual(self.bot.recipes_for("stick", grid_size=2), (announced,))
                    plan = self.bot.plan_recipe_delta(announced.recipe_id)
                    self.assertEqual(plan.materials[0][0].name, "minecraft:birch_planks")

    async def test_server_subpacks_overlay_package_roots_in_stack_order(self):
        selections = {_FIRST: "blue", _SECOND: "green"}

        def accept(offer):
            self.assertEqual({pack.pack_id: pack.subpack_name for pack in offer.packs}, selections)
            return ResourcePackDecision.ACCEPT

        pending = asyncio.create_task(self.join(accept))
        self.transport.deliver(self.info((_FIRST, _SECOND), subpacks=selections))
        downloading = (await self.outgoing()).response
        self.assertEqual(downloading.downloading_packs, [f"{_FIRST}_1.0.0", f"{_SECOND}_1.0.0"])
        fields = {"subpacks": _SUBPACKS}
        first_blue = b"fixture.message=First blue: %%2, %%1, %%2"
        french = b"fixture.message=Racine: %s et %s"
        first = archive_bytes(_FIRST, b"fixture.message=First root", manifest_fields=fields, files={
            "subpacks/blue/": b"",
            f"subpacks/blue/{_MARKER}": first_blue,
            "subpacks/blue/textures/blue.png": b"blue texture",
            "subpacks/green/texts/de_DE.lang": b"fixture.message=First green",
            "subpacks/green/unselected-first.txt": b"first green",
            "texts/fr_FR.lang": french,
            "root-only.txt": b"first fallback",
            "shared.txt": b"first root overrides earlier subpack",
        })
        second = archive_bytes(_SECOND, b"fixture.message=Second root", manifest_fields=fields, files={
            f"subpacks/green/{_MARKER}": b"fixture.message=Second green\nfixture.lower=Lower stack key",
            "subpacks/green/textures/green.png": b"green texture",
            "textures/green.png": b"second root texture",
            "subpacks/green/shared.txt": b"second green",
            "subpacks/blue/unselected-second.txt": b"second blue",
        })
        await self.deliver_complete_archive(_FIRST, first)
        await self.deliver_complete_archive(_SECOND, second)
        response = self.b.ResourcePackClientResponsePacket
        self.assertIsInstance((await self.outgoing()).response, response.DownloadingFinished)
        self.assertIsNone(self.bot.resource_pack_index)

        self.transport.deliver(self.stack(_SECOND, _FIRST, subpacks=selections))
        self.assertIsInstance((await self.outgoing()).response, response.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertEqual([(pack.pack_id, pack.subpack_name) for pack in index.packs], [
            (_SECOND, "green"), (_FIRST, "blue"),
        ])
        self.assertEqual({name: value for name, value in index.resources.items() if name != "manifest.json"}, {
            _MARKER: first_blue,
            "root-only.txt": b"first fallback",
            "shared.txt": b"first root overrides earlier subpack",
            "texts/fr_FR.lang": french,
            "textures/blue.png": b"blue texture",
            "textures/green.png": b"green texture",
        })

        events = asyncio.Queue()
        self.bot.subscribe_text(events.put_nowait, kind=TextPacketType.TEXT_OBJECT_WHISPER)
        text = self.b.TextPacket
        self.transport.deliver(*(text(
            localize=False,
            body=text.MessageOnly(type=TextPacketType.TEXT_OBJECT_WHISPER, message=json.dumps({"rawtext": [node]})),
            xuid="", platform_id="", filtered_message=None,
        ) for node in (
            {"translate": "fixture.message", "with": {"rawtext": [{"text": "left"}, {"text": "right"}]}},
            {"translate": "fixture.lower"},
        )))
        async with asyncio.timeout(1):
            event, lower = await events.get(), await events.get()
        self.assertEqual(event.resolve_text(locale="en_US", resource_pack_index=index), "First blue: right, left, right")
        self.assertEqual(event.resolve_text(locale="fr_FR", resource_pack_index=index), "Racine: left et right")
        self.assertIsNone(event.resolve_text(locale="de_DE", resource_pack_index=index))
        self.assertIsNone(lower.resolve_text(locale="en_US", resource_pack_index=index))

    async def test_display_matching_reuses_resolution_per_event_and_locale(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,)))
        await self.outgoing()
        await self.deliver_complete_archive(_FIRST, archive_bytes(_FIRST, b"fixture.message=[%s]  %s", files={
            "texts/fr_FR.lang": "fixture.message=%s reçoit %s".encode(),
        }))
        await self.outgoing()
        self.transport.deliver(self.stack(_FIRST))
        await self.outgoing()
        self.start_game()
        await pending

        display = r"^report\|(.*)\|end$"
        pattern = (r"^<Player> begin$", display)
        french = self.bot.add_display_pattern("report", pattern, locale="fr_FR", repeat=False)
        english = self.bot.add_display_pattern("report", pattern, locale="en_US")
        self.bot.add_display_pattern("report", pattern, locale="de_DE")
        self.bot.add_display_pattern("report", pattern)
        events, sent, display_matches = [], [], []
        self.bot.subscribe_text(events.append)
        self.bot.packets.subscribe_sent(sent.append)
        self.bot.subscribe_display_match("report", display_matches.append)
        text = self.b.TextPacket

        def report(key):
            message = json.dumps({"rawtext": [
                {"text": "report|"}, {"translate": key, "with": ["Alice", "snow"]}, {"text": "|end"},
            ]})
            return text(localize=False, body=text.MessageOnly(type=TextPacketType.TEXT_OBJECT_WHISPER, message=message))

        async with asyncio.TaskGroup() as group:
            by_name = group.create_task(self.bot.wait_for_display_match("report", timeout=1))
            by_id = group.create_task(self.bot.wait_for_display_match(english, timeout=1))
            content_en = group.create_task(self.bot.wait_for_message(re.compile(display), locale="en_US", timeout=1))
            content_fr = group.create_task(self.bot.wait_for_message(re.compile(display), locale="fr_FR", timeout=1))
            default = group.create_task(self.bot.wait_for_message(re.compile(display), "barrier", timeout=1))
            literal = group.create_task(self.bot.wait_for_message(
                re.compile(display), "barrier", include_text_objects=True, timeout=1,
            ))
            cancelled = group.create_task(self.bot.wait_for_message(re.compile(display), locale="es_ES", timeout=1))
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            read = resource_packs.ResourcePackIndex.read
            with patch.object(resource_packs.ResourcePackIndex, "read", autospec=True, side_effect=read) as reads:
                self.transport.deliver(
                    text(localize=False, body=text.AuthorAndMessage(
                        type=TextPacketType.CHAT, author="Player\u00a7r", message="begin",
                    )),
                    report("chat.type.announcement"), report("fixture.message"), report("fixture.message"),
                    text(localize=False, body=text.MessageOnly(type=TextPacketType.RAW, message="barrier")),
                )
                self.assertEqual(await default, "barrier")
                self.assertEqual(await literal, "barrier")
                self.assertEqual(Counter(call.args[1] for call in reads.call_args_list), {
                    "texts/fr_FR.lang": 2, "texts/en_US.lang": 3, "texts/de_DE.lang": 3,
                })
        self.assertEqual((await by_name).pattern_id, french)
        self.assertEqual((await by_id).matches[1][1], "[Alice]  snow")
        self.assertEqual((await by_name).matches[1][1], "Alice reçoit snow")
        self.assertEqual((await by_name).events, (events[0], events[2]))
        self.assertEqual((await by_id).events, (events[0], events[2]))
        self.assertEqual(display_matches, [await by_name, await by_id])
        self.assertEqual(events[0].author, "Player\u00a7r")
        self.assertEqual(await content_en, "report|[Alice]  snow|end")
        self.assertEqual(await content_fr, "report|Alice reçoit snow|end")
        self.assertEqual(len(events), 5)
        self.assertFalse(sent)

        await self.bot.close()
        self.transport = PackTransport(self.bot.protocol)
        self.transport.deliver(self.b.NetworkSettingsPacket(
            compression_algorithm=self.b.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
        ), compressed_connection=False)
        self.start_game()
        await self.join()
        self.assertEqual(self.bot.remove_display_pattern("report"), 0)
        async with asyncio.TaskGroup() as group:
            fresh = group.create_task(self.bot.wait_for_message(re.compile(display), "barrier", locale="en_US", timeout=1))
            await asyncio.sleep(0)
            self.transport.deliver(
                report("fixture.message"),
                text(localize=False, body=text.MessageOnly(type=TextPacketType.RAW, message="barrier")),
            )
        self.assertEqual(await fresh, "barrier")

    async def assert_invalid_stack(self, pack_id, subpack, message):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,), subpacks={_FIRST: "blue"}))
        await self.outgoing()
        data = archive_bytes(_FIRST, b"base", manifest_fields={"subpacks": _SUBPACKS}, files={
            f"subpacks/blue/{_MARKER}": b"blue", f"subpacks/green/{_MARKER}": b"green",
        })
        await self.deliver_complete_archive(_FIRST, data)
        self.assertIsInstance((await self.outgoing()).response, self.b.ResourcePackClientResponsePacket.DownloadingFinished)
        self.transport.deliver(self.stack(pack_id, subpacks={pack_id: subpack}))
        with self.assertRaisesRegex(ResourcePackError, message):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_stack_cannot_change_an_offered_subpack_even_to_another_valid_choice(self):
        await self.assert_invalid_stack(_FIRST, "green", "stack subpack does not match the offer")

    async def test_stack_cannot_omit_the_offered_subpack_name(self):
        await self.assert_invalid_stack(_FIRST, "", "stack subpack does not match the offer")

    async def test_stack_rejects_an_invalid_pack_id(self):
        await self.assert_invalid_stack("invalid-uuid", "blue", "invalid resource-pack ID")

    async def test_stack_rejects_braces_around_a_loaded_pack_id(self):
        await self.assert_invalid_stack(f"{{{_FIRST}}}", "blue", "invalid resource-pack ID")

    async def test_stack_rejects_an_unloaded_pack_id(self):
        await self.assert_invalid_stack(_SECOND, "blue", "unloaded resource pack")

    async def test_subpack_filtering_does_not_release_the_unpacked_budget_for_later_archives(self):
        first = archive_bytes(_FIRST, b"base", manifest_fields={"subpacks": _SUBPACKS}, files={
            f"subpacks/blue/{_MARKER}": b"blue", f"subpacks/green/{_MARKER}": b"green",
        })
        second = archive_bytes(_SECOND, b"ordinary")
        limit = 0
        for data in (first, second):
            with ZipFile(BytesIO(data)) as archive:
                limit += sum(file.file_size for file in archive.infolist())
        with patch.object(resource_packs, "_MAX_RESOURCES", limit - 1):
            pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
            self.transport.deliver(self.info((_FIRST, _SECOND), subpacks={_FIRST: "blue"}))
            await self.outgoing()
        await self.deliver_complete_archive(_FIRST, first)
        await self.deliver_complete_archive(_SECOND, second)
        with self.assertRaisesRegex(ResourcePackError, "in-memory index limit"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_empty_offer_keeps_join_without_asking_for_consent(self):
        pending = asyncio.create_task(self.join(lambda offer: self.fail("empty offer prompted for consent")))
        self.transport.deliver(self.info(()), self.stack())
        b = self.b.ResourcePackClientResponsePacket
        self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertFalse(index.resources)
        self.assertEqual(index.builtin_packs, ())
        with self.assertRaises(KeyError):
            index.read(_MARKER)

    async def test_builtin_reference_hides_earlier_language_and_later_download_restores_it(self):
        b = self.b.ResourcePackClientResponsePacket
        language_file = b"fixture.marker=downloaded %s\n"
        data = archive_bytes(_FIRST, language_file)
        for base_language in (None, {"en_US": b"fixture.marker=base %s\n"}):
            for language_visible in (False, True):
                with self.subTest(base=base_language is not None, language_visible=language_visible):
                    await self.bot.close()
                    self.make_connection(chat_languages=base_language)
                    pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
                    self.transport.deliver(self.info((_FIRST,)))
                    self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_FIRST}_1.0.0"])
                    await self.deliver_complete_archive(_FIRST, data)
                    self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
                    order = (_BUILTIN, _FIRST) if language_visible else (_FIRST, _BUILTIN)
                    self.transport.deliver(self.stack(_OTHER_BUILTIN, *order, versions={_OTHER_BUILTIN: "1.26.40"}))
                    self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
                    self.start_game()
                    await pending
                    index = self.bot.resource_pack_index
                    self.assertEqual(index.builtin_packs, (BuiltinResourcePack(0, _OTHER_BUILTIN, "1.26.40"),
                                                         BuiltinResourcePack(order.index(_BUILTIN) + 1, _BUILTIN, "1.0.0")))
                    with self.assertRaises(FrozenInstanceError):
                        index.builtin_packs[0].stack_index = 7
                    self.assertEqual([(pack.pack_id, pack.sha256) for pack in index.packs],
                                     [(_FIRST, hashlib.sha256(data).hexdigest())])
                    with self.assertRaisesRegex(ValueError, "built-in pack"):
                        index.read("unobservable.txt")
                    if language_visible:
                        self.assertEqual(index.read(_MARKER), language_file)
                    else:
                        self.assertNotIn(_MARKER, index.resources)
                        with self.assertRaisesRegex(ValueError, "built-in pack"):
                            index.read(_MARKER)

                    chat, text_events = asyncio.Queue(), []
                    self.bot.subscribe_chat(chat.put_nowait)
                    self.bot.subscribe_text(text_events.append)
                    text = self.b.TextPacket
                    raw = '{"rawtext":[{"text":"prefix "},{"translate":"fixture.marker","with":["Alice"]}]}'
                    self.transport.deliver(
                        text(localize=True, body=text.MessageAndParams(
                            type=TextPacketType.TRANSLATE, message="fixture.marker", params=["Alice"],
                        )),
                        text(body=text.MessageOnly(type=TextPacketType.TEXT_OBJECT, message=raw)),
                    )
                    async with asyncio.timeout(1):
                        native, rawtext = await chat.get(), await chat.get()
                    self.assertEqual((native.translation_key, native.params), ("fixture.marker", ("Alice",)))
                    self.assertEqual(native.message, "downloaded Alice" if language_visible else None)
                    self.assertEqual(rawtext.raw_message, raw)
                    self.assertEqual(rawtext.message, "prefix downloaded Alice" if language_visible else None)
                    self.assertEqual([event.message for event in text_events], ["fixture.marker", raw])

    async def test_unoffered_stack_needs_exact_builtin_identity_version_protocol_and_empty_subpack(self):
        for protocol, pack, version, subpack, message in (
            (2225, _FIRST, "1.0.0", "", "unloaded resource pack"),
            (2225, _BUILTIN, "1.0.1", "", "unloaded resource pack"),
            (2225, _BUILTIN, "1.0.0", "unknown", "unloaded resource pack"),
            (2225, "", "1.0.0", "", "invalid resource-pack ID"),
            (2193, _BUILTIN, "1.0.0", "", "unloaded resource pack"),
        ):
            with self.subTest(protocol=protocol, pack=pack, version=version, subpack=subpack):
                await self.bot.close()
                self.make_connection(protocol=protocol)
                self.transport.deliver(self.info(()), self.stack(pack, subpacks={pack: subpack}, versions={pack: version}))
                with self.assertRaisesRegex(ResourcePackError, message):
                    await self.join(lambda offer: self.fail("empty offer prompted for consent"))
                self.assertIsInstance((await self.outgoing()).response,
                                      self.b.ResourcePackClientResponsePacket.DownloadingFinished)
                self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_offered_builtin_id_uses_only_normal_verified_download(self):
        b = self.b.ResourcePackClientResponsePacket
        data = archive_bytes(_BUILTIN, b"server ordinary pack")
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_BUILTIN,)))
        self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_BUILTIN}_1.0.0"])
        await self.deliver_complete_archive(_BUILTIN, data)
        self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
        self.transport.deliver(self.stack(_BUILTIN))
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertEqual(index.builtin_packs, ())
        self.assertEqual([pack.sha256 for pack in index.packs], [hashlib.sha256(data).hexdigest()])
        self.assertEqual(index.read(_MARKER), b"server ordinary pack")

    async def test_stack_rejects_a_repeated_download_with_the_exact_builtin_identity(self):
        b = self.b.ResourcePackClientResponsePacket
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_BUILTIN,)))
        self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_BUILTIN}_1.0.0"])
        await self.deliver_complete_archive(_BUILTIN, archive_bytes(_BUILTIN, b"fixture.marker=downloaded\n"))
        self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
        self.assertIsNone(self.bot.resource_pack_index)
        self.transport.deliver(self.stack(_BUILTIN, _OTHER_BUILTIN, _BUILTIN.hex.upper(),
                                          versions={_OTHER_BUILTIN: "1.26.40"}))
        self.start_game()
        with self.assertRaisesRegex(ResourcePackError, "ambiguous built-in resource-pack identity"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_other_repeated_downloads_keep_their_stack_order(self):
        for protocol, pack_id, subpack in (
            (2225, _FIRST, ""), (2225, _OTHER_BUILTIN, ""), (2225, _BUILTIN, "blue"), (2193, _BUILTIN, ""),
        ):
            with self.subTest(protocol=protocol, pack_id=pack_id, subpack=subpack):
                await self.bot.close()
                self.make_connection(protocol=protocol)
                b = self.b.ResourcePackClientResponsePacket
                selections = {pack_id: subpack}
                pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
                self.transport.deliver(self.info((pack_id,), subpacks=selections))
                await self.outgoing()
                data = archive_bytes(pack_id, b"ordinary") if not subpack else archive_bytes(
                    pack_id, b"ordinary", manifest_fields={"subpacks": _SUBPACKS},
                    files={f"subpacks/blue/{_MARKER}": b"blue", f"subpacks/green/{_MARKER}": b"green"},
                )
                await self.deliver_complete_archive(pack_id, data)
                self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
                self.transport.deliver(self.stack(pack_id, pack_id, subpacks=selections))
                self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
                self.start_game()
                await pending
                index = self.bot.resource_pack_index
                self.assertEqual([pack.pack_id for pack in index.packs], [pack_id, pack_id])
                self.assertEqual(index.builtin_packs, ())
                self.assertEqual(index.read(_MARKER), b"blue" if subpack else b"ordinary")

    async def test_repeated_unoffered_builtin_references_keep_their_stack_positions(self):
        b = self.b.ResourcePackClientResponsePacket
        pending = asyncio.create_task(self.join(lambda offer: self.fail("empty offer prompted for consent")))
        self.transport.deliver(self.info(()), self.stack(_BUILTIN, _BUILTIN))
        self.assertIsInstance((await self.outgoing()).response, b.DownloadingFinished)
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
        self.start_game()
        await pending
        index = self.bot.resource_pack_index
        self.assertEqual(index.builtin_packs, tuple(BuiltinResourcePack(i, _BUILTIN, "1.0.0") for i in (0, 1)))
        self.assertEqual(index.packs, ())

    async def test_offered_builtin_uuid_cannot_also_use_a_different_builtin_version(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_OTHER_BUILTIN,)))
        await self.outgoing()
        await self.deliver_complete_archive(_OTHER_BUILTIN, archive_bytes(_OTHER_BUILTIN, b"downloaded"))
        self.assertIsInstance((await self.outgoing()).response, self.b.ResourcePackClientResponsePacket.DownloadingFinished)
        stack = self.stack(_OTHER_BUILTIN)
        self.transport.deliver(self.b.ResourcePackStackPacket(texture_pack_ids_and_versions=[
            *stack.texture_pack_ids_and_versions,
            self.b.PackInstanceId(pack_id=str(_OTHER_BUILTIN), version="1.26.40", subpack_name=""),
        ]))
        with self.assertRaisesRegex(ResourcePackError, "unloaded resource pack"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_offered_builtin_id_cannot_bypass_a_bad_download_hash(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_BUILTIN,)))
        await self.outgoing()
        data = archive_bytes(_BUILTIN, b"fixture")
        self.transport.deliver(self.metadata(_BUILTIN, data, len(data), hash_data=b"different"))
        self.assertEqual((await self.outgoing()).chunk, 0)
        self.transport.deliver(self.chunk(_BUILTIN, 0, 0, data), self.stack(_BUILTIN))
        with self.assertRaisesRegex(ResourcePackError, "SHA-256 does not match"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_optional_refusal_allows_only_independent_builtin_references(self):
        b = self.b.ResourcePackClientResponsePacket
        for offered, ids, offer_required, stack_required, succeeds in (
            (_FIRST, (_BUILTIN,), False, False, True),
            (_BUILTIN, (_BUILTIN,), False, False, False),
            (_FIRST, (_BUILTIN, _FIRST), False, False, False),
            (_FIRST, (_BUILTIN, _SECOND), False, False, False),
            (_FIRST, (_BUILTIN,), True, False, False),
            (_FIRST, (_BUILTIN,), False, True, False),
        ):
            with self.subTest(offered=offered, ids=ids, offer_required=offer_required, stack_required=stack_required):
                await self.bot.close()
                self.make_connection()
                pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.REFUSE))
                self.transport.deliver(self.info((offered,), required=offer_required))
                self.assertIsInstance((await self.outgoing()).response, b.Cancel)
                self.transport.deliver(self.stack(*ids, required=stack_required))
                if succeeds:
                    self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
                    self.start_game()
                    await pending
                    self.assertEqual(self.bot.resource_pack_index.builtin_packs,
                                     (BuiltinResourcePack(0, _BUILTIN, "1.0.0"),))
                    self.assertEqual(self.bot.resource_pack_index.packs, ())
                else:
                    with self.assertRaisesRegex(ResourcePackError, "after refusal"):
                        await pending
                    self.assertIsNone(self.bot.resource_pack_index)
                    self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_plugin_pack_handler_survives_reconnect_and_explicit_handler_takes_precedence(self):
        calls = []

        class Accept:
            def __bool__(self):
                return False

            async def __call__(self, offer):
                calls.append(("default", offer.packs[0].pack_id))
                return ResourcePackDecision.ACCEPT

        def configure(bot):
            bot.default_resource_pack_handler = Accept()

        def refuse(offer):
            calls.append(("explicit", offer.packs[0].pack_id))
            return ResourcePackDecision.REFUSE

        self.bot.load_plugin(configure)
        response = self.b.ResourcePackClientResponsePacket
        data = archive_bytes(_FIRST, b"plugin default")
        for join, endpoint, handler in (
            (self.bot.join_nethernet, "http://127.0.0.1:19132", None),
            (self.bot.join_raknet, "127.0.0.1", refuse),
            (self.bot.join_raknet, "127.0.0.1", None),
            (self.bot.join_address, "raknet://127.0.0.1:19132", None),
            (self.bot.join_transport, None, None),
        ):
            with self.subTest(join=join.__name__, explicit=handler is not None):
                self.transport = self.make_transport(self.bot)
                options = {"timeout": 2, "on_resource_packs": handler}
                if endpoint is None:
                    endpoint = self.transport
                    options["server_address"] = "127.0.0.1:19132"
                with (
                    patch("endpilot.transport.nethernet.connect", return_value=self.transport),
                    patch("endpilot.transport.raknet.connect", return_value=self.transport),
                ):
                    pending = asyncio.create_task(join(endpoint, **options))
                    self.transport.deliver(self.info((_FIRST,), required=handler is None))
                    reply = (await self.outgoing()).response
                    if handler is None:
                        self.assertEqual(reply.downloading_packs, [f"{_FIRST}_1.0.0"])
                        await self.deliver_complete_archive(_FIRST, data)
                        self.assertIsInstance((await self.outgoing()).response, response.DownloadingFinished)
                        self.transport.deliver(self.stack(_FIRST, required=True))
                    else:
                        self.assertIsInstance(reply, response.Cancel)
                        self.transport.deliver(self.stack())
                    self.assertIsInstance((await self.outgoing()).response, response.ResourcePackStackFinished)
                    self.start_game()
                    await pending
                if handler is None:
                    self.assertEqual(self.bot.resource_pack_index.read(_MARKER), b"plugin default")
                else:
                    self.assertEqual(self.bot.resource_pack_index.packs, ())
                await self.bot.close()
                self.assertTrue(self.transport.closed)
        self.assertEqual(calls, [(handler, _FIRST) for handler in
                                 ("default", "explicit", "default", "default", "default")])

    async def test_inflight_join_keeps_original_handler_through_fallback_and_failure(self):
        entered = asyncio.Event()
        resume = asyncio.Event()
        calls = []
        failure = LookupError("policy fixture failed")

        async def no_nethernet(url, **kwargs):
            if url.startswith("https://"):
                entered.set()
                await resume.wait()
            raise _NetherNetUnavailable(ConnectionError("fixture has no NetherNet endpoint"))

        def original(offer):
            calls.append("original")
            raise failure

        def replacement(offer):
            calls.append("replacement")
            return ResourcePackDecision.REFUSE

        self.bot.default_resource_pack_handler = original
        self.transport.deliver(self.info((_FIRST,), required=True))
        authority = "127.0.0.1:19132"
        with (
            patch("endpilot.transport.nethernet.connect", side_effect=no_nethernet) as nethernet,
            patch("endpilot.transport.raknet.connect", return_value=self.transport) as raknet,
        ):
            pending = asyncio.create_task(self.bot.join_address(authority, timeout=2))
            async with asyncio.timeout(1):
                await entered.wait()
            self.bot.default_resource_pack_handler = replacement
            resume.set()
            with self.assertRaises(LookupError) as caught:
                await pending
            self.assertIs(caught.exception, failure)
            self.assertEqual([call.args[0] for call in nethernet.await_args_list],
                             [f"https://{authority}", f"http://{authority}"])
            raknet.assert_awaited_once_with("127.0.0.1", 19132)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())
        self.assertIsNone(self.bot.resource_pack_index)
        self.transport = self.make_transport(self.bot)
        pending = asyncio.create_task(self.join())
        self.transport.deliver(self.info((_FIRST,)))
        response = self.b.ResourcePackClientResponsePacket
        self.assertIsInstance((await self.outgoing()).response, response.Cancel)
        self.transport.deliver(self.stack())
        self.assertIsInstance((await self.outgoing()).response, response.ResourcePackStackFinished)
        self.start_game()
        await pending
        self.assertEqual(calls, ["original", "replacement"])

    async def test_cleared_policy_and_other_bot_keep_required_offer_refusal(self):
        def accept(offer):
            self.fail("the pack handler belongs to a different bot or was cleared")

        self.bot.default_resource_pack_handler = accept
        other = Bot("PackFixtureOther")
        self.addAsyncCleanup(other.close)
        for bot in (other, self.bot):
            if bot is self.bot:
                bot.default_resource_pack_handler = None
            transport = self.make_transport(bot)
            transport.deliver(self.info((_FIRST,), required=True), self.b.DisconnectPacket())
            with self.assertRaises(LoginRefused):
                await bot.join_transport(transport, server_address="127.0.0.1:19132", timeout=2)
            self.assertIsInstance(transport.outgoing.get_nowait().response,
                                  self.b.ResourcePackClientResponsePacket.Cancel)
            self.assertTrue(transport.closed and transport.outgoing.empty())

    async def test_default_refusal_records_server_disconnect_instead_of_completion(self):
        pending = asyncio.create_task(self.join())
        self.transport.deliver(self.info((_FIRST,), required=True, addon=True))
        self.assertIsInstance((await self.outgoing()).response, self.b.ResourcePackClientResponsePacket.Cancel)
        self.transport.deliver(self.b.DisconnectPacket())
        with self.assertRaises(LoginRefused):
            await pending
        self.assertTrue(self.transport.closed)
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.outgoing.empty())

    async def test_optional_refusal_can_follow_server_empty_stack(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.REFUSE))
        self.transport.deliver(self.info((_FIRST,)))
        b = self.b.ResourcePackClientResponsePacket
        self.assertIsInstance((await self.outgoing()).response, b.Cancel)
        self.transport.deliver(self.stack())
        self.assertIsInstance((await self.outgoing()).response, b.ResourcePackStackFinished)
        self.start_game()
        await pending
        self.assertEqual(self.bot.resource_pack_index.packs, ())

    async def test_cancel_closes_connection_without_reporting_completion(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.CANCEL))
        self.transport.deliver(self.info((_FIRST,), addon=True), self.stack(_BUILTIN))
        self.assertIsInstance((await self.outgoing()).response, self.b.ResourcePackClientResponsePacket.Cancel)
        with self.assertRaises(ResourcePackCancelled):
            await pending
        self.assertTrue(self.transport.closed)
        self.assertTrue(self.transport.outgoing.empty())

    async def test_encrypted_offer_refuses_to_start_download(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,), key="fixture-encryption", subpacks={_FIRST: "blue"}, addon=True))
        with self.assertRaisesRegex(ResourcePackError, "unencrypted"):
            await pending
        self.assertTrue(self.transport.outgoing.empty())

    async def test_client_script_offer_refuses_to_start_download(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,), addon=True, scripts=True))
        with self.assertRaisesRegex(ResourcePackError, "only ordinary unencrypted resource packs"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_unsafe_subpack_offer_refuses_to_start_download(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,), subpacks={_FIRST: "../blue"}))
        with self.assertRaisesRegex(ResourcePackError, "invalid resource-pack subpack folder name"):
            await pending
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_premium_subpack_metadata_refuses_to_request_chunks(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackAcceptance(128 * 1024 * 1024)))
        self.transport.deliver(self.info((_FIRST,), subpacks={_FIRST: "blue"}, addon=True))
        await self.outgoing()
        self.transport.deliver(self.metadata(_FIRST, b"fixture metadata only", 64, premium=True))
        with self.assertRaisesRegex(ResourcePackError, "unsupported resource-pack format"):
            await pending
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_nonresource_descriptor_refuses_before_requesting_chunks(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,), addon=True))
        self.assertEqual((await self.outgoing()).response.downloading_packs, [f"{_FIRST}_1.0.0"])
        self.transport.deliver(self.metadata(_FIRST, b"fixture", 64, pack_type=self.b.PackType.ADDON))
        with self.assertRaisesRegex(ResourcePackError, "unsupported resource-pack format"):
            await pending
        self.assertIsNone(self.bot.resource_pack_index)
        self.assertTrue(self.transport.closed and self.transport.outgoing.empty())

    async def test_out_of_order_resource_chunk_fails(self):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,)))
        await self.outgoing()
        data = archive_bytes(_FIRST, b"fixture")
        self.transport.deliver(self.metadata(_FIRST, data, len(data)))
        self.assertEqual((await self.outgoing()).chunk, 0)
        self.transport.deliver(self.chunk(_FIRST, 1, 0, data))
        with self.assertRaisesRegex(ResourcePackError, "index or offset"):
            await pending
        self.assertTrue(self.transport.outgoing.empty())

    async def assert_invalid_archive(self, data, message, *, hash_data=None):
        pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
        self.transport.deliver(self.info((_FIRST,)))
        await self.outgoing()
        self.transport.deliver(self.metadata(_FIRST, data, len(data), hash_data=hash_data))
        await self.outgoing()
        self.transport.deliver(self.chunk(_FIRST, 0, 0, data))
        with self.assertRaisesRegex(ResourcePackError, message):
            await pending
        self.assertTrue(self.transport.outgoing.empty())

    async def test_incorrect_archive_hash_does_not_complete_download(self):
        await self.assert_invalid_archive(archive_bytes(_FIRST, b"fixture"), "SHA-256", hash_data=b"other")

    async def test_archive_manifest_must_match_offer_even_with_correct_hash(self):
        await self.assert_invalid_archive(archive_bytes(_SECOND, b"fixture"), "manifest identity")

    async def test_script_manifest_is_still_rejected(self):
        await self.assert_invalid_archive(archive_bytes(_FIRST, b"fixture", manifest_fields={
            "modules": [{"type": "resources"}, {"type": "script"}],
        }), "only ordinary resource-pack modules")

    async def start_partial_download(self):
        exchanges = []

        def track(*args):
            exchange = resource_packs.ResourcePackExchange(*args)
            exchanges.append(exchange)
            return exchange

        with patch("endpilot.login.ResourcePackExchange", side_effect=track):
            pending = asyncio.create_task(self.join(lambda offer: ResourcePackDecision.ACCEPT))
            self.transport.deliver(self.info((_FIRST, _SECOND, _THIRD), subpacks={_FIRST: "blue"}))
            await self.outgoing()
        first = archive_bytes(_FIRST, b"base", manifest_fields={"subpacks": _SUBPACKS}, files={
            f"subpacks/blue/{_MARKER}": b"first", f"subpacks/green/{_MARKER}": b"unused",
        })
        second = archive_bytes(_SECOND, b"second")
        third = archive_bytes(_THIRD, b"third")
        split = len(second) - 7
        self.transport.deliver(self.metadata(_FIRST, first, len(first)), self.metadata(_SECOND, second, split),
                               self.metadata(_THIRD, third, len(third)))
        self.assertEqual((await self.outgoing()).resource_name, f"{_FIRST}_1.0.0")
        self.transport.deliver(self.chunk(_FIRST, 0, 0, first))
        self.assertEqual((await self.outgoing()).resource_name, f"{_SECOND}_1.0.0")
        self.transport.deliver(self.chunk(_SECOND, 0, 0, second[:split]))
        self.assertEqual((await self.outgoing()).chunk, 1)

        exchange = exchanges[0]
        active, queued = exchange._download.data, exchange._queued[0].data
        _, previous = exchange._loaded[_FIRST, "1.0.0"]
        self.assertEqual(active.tell(), split)
        self.assertFalse(queued.closed)
        self.assertEqual(previous[_MARKER], b"first")
        return pending, active, queued, previous, split, second

    async def test_cancel_releases_active_and_queued_buffers_and_loaded_pack(self):
        pending, active, queued, previous, _, _ = await self.start_partial_download()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(active.closed and queued.closed and self.transport.closed)
        self.assertFalse(previous)
        self.assertIsNone(self.bot.resource_pack_index)

    async def test_failed_download_releases_buffers_and_loaded_pack_with_error_retained(self):
        pending, active, queued, previous, split, second = await self.start_partial_download()
        self.transport.deliver(self.chunk(_SECOND, 1, split, second[split:] + b"!"))
        try:
            await pending
        except ResourcePackError as error:
            self.assertRegex(str(error), "chunk length")
            self.assertIsNotNone(error.__traceback__)
            self.assertTrue(active.closed and queued.closed and self.transport.closed)
            self.assertFalse(previous)
        else:
            self.fail("expected mismatched final chunk to abort the download")
        self.assertIsNone(self.bot.resource_pack_index)
