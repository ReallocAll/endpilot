"""Static assertions against stock StartGame and observed terrain identities."""

import unittest

from endpilot.block_catalog import vanilla_blocks
from endpilot.block_data import matches_vanilla_palette, vanilla_block_state
from endpilot.entity_state import _actor_motion_data
from endpilot.protocol import Protocol
from endpilot.subchunks import _request_limit, _section_entries
from native_ground import RegionNativeModel, put_block
from endpilot._parkour_search import ParkourSearch


class BlockFamilies(unittest.TestCase):
    def test_ordinary_ascent_accepts_dry_ground_cover_only_at_foot_level(self):
        from endpilot.block_data import _hashes_for_name
        from native_ground import forget_block

        source, landing = (0, 66, 0), (1, 67, 0)
        for protocol in (2169, 2193, 2225, 2259):
            _, blocks = RegionNativeModel().fixture(protocol)
            def put(cell, name, layer=0):
                value = _hashes_for_name("minecraft:" + name, protocol=protocol)[0]
                put_block(blocks, (*cell, layer), value)

            put((1, 66, 0), "grass_block")
            for start, end in (("short_grass", "air"), ("air", "fern"), ("short_grass", "fern")):
                with self.subTest(protocol=protocol, start=start, end=end):
                    put(source, start)
                    put(landing, end)
                    self.assertIs(blocks.terrain.ascent_step(source, landing), True)
            for cell in (source, landing):
                put(cell, "water", 1)
                self.assertIs(blocks.terrain.ascent_step(source, landing), False)
                forget_block(blocks, (*cell, 1))
                self.assertIsNone(blocks.terrain.ascent_step(source, landing))
                put(cell, "air", 1)
                put(cell, "vine")
                self.assertIsNot(blocks.terrain.ascent_step(source, landing), True)
                put(cell, "short_grass")
            put((0, 69, 0), "stone")
            self.assertIs(blocks.terrain.ascent_step(source, landing), True)
            put((0, 68, 0), "stone")
            self.assertIs(blocks.terrain.ascent_step(source, landing), False)

    def test_two_block_cover_uses_both_current_collision_shapes_and_dry_layers(self):
        from endpilot.block_data import _hashes_for_name, _hashed_registry
        from native_ground import forget_block

        protocol = 2259
        for plant in ("minecraft:large_fern", "minecraft:tall_grass"):
            with self.subTest(plant=plant):
                _, blocks = RegionNativeModel().fixture(protocol)
                feet = (0, 66, 0)
                parts = _hashes_for_name(plant, protocol=protocol)
                self.assertEqual(len(parts), 2)
                for value in parts:
                    _, properties, _ = _hashed_registry(protocol)[1][value]
                    y = 66 + properties["upper_block_bit"]
                    put_block(blocks, (0, y, 0, 0), value)
                self.assertIs(blocks.terrain.cruise_stance(feet), True)
                self.assertIs(blocks.terrain.flat_stance(feet), False)
                forget_block(blocks, (0, 67, 0, 1))
                self.assertIsNone(blocks.terrain.flat_stance(feet, allow_vegetation=True))
                water = _hashes_for_name("minecraft:water", protocol=protocol)[0]
                put_block(blocks, (0, 67, 0, 1), water)
                self.assertFalse(blocks.terrain.cruise_stance(feet))

    def test_version_specific_hashes_do_not_guess_from_the_latest_catalog(self):
        for number in (776, 786, 800, 818, 819, 827, 844, 859, 860, 898, 924, 944, 975, 1001, 2168, 2169, 2193, 2259):
            with self.subTest(number=number):
                grass = vanilla_block_state(3727763636, hashed=True, protocol=number)
                self.assertEqual(grass.name, "minecraft:grass_block")
                self.assertIsNone(vanilla_block_state(3727763636, hashed=False, protocol=number))
        self.assertIsNone(vanilla_block_state(761630168, hashed=True, protocol=924))
        self.assertNotIn("minecraft:sulfur", vanilla_blocks(924))
        self.assertEqual(vanilla_block_state(761630168, hashed=True, protocol=2168).name, "minecraft:sulfur")

    def test_859_requires_its_own_checksum_and_omits_changed_geometry(self):
        self.assertFalse(matches_vanilla_palette(8540414686134888609, [], protocol=859))
        self.assertTrue(matches_vanilla_palette(2897699860790752029, [], protocol=859))
        self.assertFalse(matches_vanilla_palette(2897699860790752029, [object()], protocol=859))
        self.assertIn("minecraft:stone", vanilla_blocks(859))
        self.assertNotIn("minecraft:copper_golem_statue", vanilla_blocks(859))
        self.assertIn("minecraft:copper_golem_statue", vanilla_blocks(860))
        with self.assertRaises(ValueError):
            vanilla_blocks(766)

    def test_sequential_identity_uses_the_2193_order_and_properties(self):
        from endpilot.block_data import _vanilla_block_identity_2193 as identity
        self.assertEqual(identity(7453), ("minecraft:redstone_wire", {"redstone_signal": 0}))
        self.assertEqual(identity(22090), ("minecraft:dandelion", {}))
        self.assertIsNone(identity(-1))
        self.assertIsNone(identity(22091))

    def test_legacy_plants_use_height_and_the_selected_flower_width(self):
        from endpilot.block_data import _hashes_for_name, _legacy_plant_box
        from endpilot.block_raycast import _legacy_plant_outline
        for protocol, width in ((776, .4), (786, .55)):
            flower = "minecraft:dandelion"
            box = _legacy_plant_box(protocol, _hashes_for_name(flower, protocol=protocol)[0])
            low, _ = _legacy_plant_outline((0, 0, 0), flower, box)
            self.assertAlmostEqual(low[3] - low[0], width)
            grass = "minecraft:short_grass"
            box = _legacy_plant_box(protocol, _hashes_for_name(grass, protocol=protocol)[0])
            for y, expected in ((76, .141663), (100, .125)):
                bounds, unknown = _legacy_plant_outline((-105, y, 280), grass, box)
                self.assertFalse(unknown)
                self.assertAlmostEqual(bounds[0], expected, places=5)

    def test_2225_ground_cover_clearance_requires_dry_observed_layers(self):
        from endpilot.block_data import _hashes_for_name
        from native_ground import forget_block

        actor, blocks = RegionNativeModel().fixture(2225)
        pos = (0, 66, 0)
        def put(layer, name):
            put_block(blocks, (*pos, layer), _hashes_for_name("minecraft:" + name)[0])

        def sweep():
            return blocks.terrain.flight_clearance((.5, 66., .5), (.6, 66., .5))

        for name in ("allium", "azure_bluet", "blue_orchid", "cornflower", "dandelion", "fern", "leaf_litter",
                     "lily_of_the_valley", "orange_tulip", "oxeye_daisy", "pink_tulip",
                     "poppy", "red_tulip", "white_tulip"):
            with self.subTest(name=name):
                put(0, name)
                put(1, "air")
                self.assertIs(sweep(), True)
                self.assertEqual(blocks.observed_block_collision_boxes(pos), ())
                self.assertEqual(actor.stationary_supported_feet(blocks), (.5, 66., .5))
                put(1, "water")
                self.assertIsNot(sweep(), True)
                self.assertIsNone(blocks.observed_block_collision_boxes(pos))
                self.assertIsNone(actor.stationary_supported_feet(blocks))
                forget_block(blocks, (*pos, 1))
                self.assertIsNot(sweep(), True)
                self.assertIsNone(blocks.observed_block_collision_boxes(pos))
                self.assertIsNone(actor.stationary_supported_feet(blocks))

    def test_2259_wildflowers_keep_selection_and_require_a_known_dry_layer(self):
        from endpilot.block_data import _hashes_for_name
        from native_ground import forget_block

        actor, blocks = RegionNativeModel().fixture(2259)
        pos = (0, 66, 0)
        flowers = _hashes_for_name("minecraft:wildflowers", protocol=2259)
        self.assertEqual(len(flowers), 32)
        for runtime in flowers:
            state = vanilla_block_state(runtime, hashed=True, protocol=2259)
            self.assertFalse(state.is_air)
            self.assertEqual(state.outline, (0, 0, 0, 1, .1875, 1))
            put_block(blocks, (*pos, 0), runtime)
            self.assertEqual(blocks.observed_block_collision_boxes(pos), ())
            self.assertEqual(actor.stationary_supported_feet(blocks), (.5, 66., .5))

        put_block(blocks, (*pos, 1), _hashes_for_name("minecraft:water", protocol=2259)[0])
        self.assertIsNone(actor.stationary_supported_feet(blocks))
        forget_block(blocks, (*pos, 1))
        self.assertIsNone(actor.stationary_supported_feet(blocks))
        # Pink petals share the same outline and state layout. Neither is
        # evidence of a compatible ordinary body shape.
        petals = _hashes_for_name("minecraft:pink_petals", protocol=2259)[0]
        self.assertIsNone(vanilla_block_state(petals, hashed=True, protocol=2259).collision_boxes)
        self.assertIsNone(vanilla_block_state(flowers[0], hashed=True, protocol=2225).collision_boxes)

    def test_tulips_keep_dry_footing_only_without_a_liquid_layer(self):
        from endpilot.block_data import _hashes_for_name

        for protocol in (2193, 2259):
            actor, blocks = RegionNativeModel().fixture(protocol)
            def put(layer, name):
                runtime = _hashes_for_name("minecraft:" + name, protocol=protocol)[0]
                put_block(blocks, (0, 66, 0, layer), runtime)

            for color in ("orange", "pink", "white", "red"):
                with self.subTest(protocol=protocol, color=color):
                    put(0, color + "_tulip")
                    put(1, "air")
                    self.assertEqual(actor.stationary_supported_feet(blocks), (.5, 66., .5))
                    put(1, "water")
                    self.assertIsNone(actor.stationary_supported_feet(blocks))

    def test_dry_plant_near_a_log_does_not_hide_the_interaction_face(self):
        from endpilot.block_data import _hashes_for_name
        from endpilot.block_raycast import trace_blocks_towards
        _, blocks = RegionNativeModel().fixture(protocol=2225)
        target, plant = (0, 66, 0), (1, 66, 0)
        put_block(blocks, (*target, 0), _hashes_for_name("minecraft:oak_log")[0])

        def trace():
            return trace_blocks_towards((.5, 67.62, -.5), (.5, 66.5, .5),
                                        dimension_id=0, max_distance=4, outline_at=blocks._outline_at)

        for name in ("minecraft:short_grass", "minecraft:fern", "minecraft:dandelion"):
            put_block(blocks, (*plant, 0), _hashes_for_name(name)[0])
            self.assertEqual(trace().status, "hit")
            self.assertEqual(trace().position, target)
        put_block(blocks, (*plant, 1), _hashes_for_name("minecraft:water")[0])
        self.assertEqual(trace().status, "unknown")

    def test_offset_flowers_can_block_a_low_click_but_leave_a_high_one_clear(self):
        from endpilot.block_data import _hashes_for_name
        from endpilot.block_raycast import trace_blocks_towards

        plant, target = (0, 66, 0), (0, 66, 1)
        for protocol in (2193, 2225, 2259):
            _, blocks = RegionNativeModel().fixture(protocol)
            def put(position, name, layer=0):
                runtime = _hashes_for_name("minecraft:" + name, protocol=protocol)[0]
                put_block(blocks, (*position, layer), runtime)

            def trace(height):
                return trace_blocks_towards((.425, height, -1.5), (.425, height, 1.5),
                                            dimension_id=0, max_distance=4, outline_at=blocks._outline_at)

            put(target, "oak_log")
            for name in ("allium", "azure_bluet", "blue_orchid", "cornflower", "dandelion",
                         "lily_of_the_valley", "orange_tulip", "oxeye_daisy", "pink_tulip",
                         "poppy", "red_tulip", "torchflower", "white_tulip"):
                with self.subTest(protocol=protocol, name=name):
                    put(plant, name)
                    self.assertEqual(trace(66.4).position, plant)
                    self.assertEqual(trace(66.8).position, target)
            put(plant, "water", 1)
            self.assertEqual(trace(66.8).status, "unknown")

    def test_offset_flowers_use_measured_world_coordinates_only_in_verified_families(self):
        from endpilot.block_data import _hashes_for_name, _known_offset_plant

        pos = (16, 64, 7)
        runtime = _hashes_for_name("minecraft:orange_tulip")[0]
        self.assertFalse(_known_offset_plant(runtime, 2169))
        _, blocks = RegionNativeModel().fixture(2259)
        put_block(blocks, (*pos, 0), runtime)
        put_block(blocks, (*pos, 1), _hashes_for_name("minecraft:air")[0])
        bounds, unknown = blocks._outline_at(pos)
        self.assertFalse(unknown)
        # The north face overhangs the cell. Bedrock reports its absolute local offset.
        for actual, expected in zip(bounds, (.133333, 0., -.066667, .683334, .599998, .483333), strict=True):
            self.assertAlmostEqual(actual, expected, places=5)

    def test_stock_checksum_does_not_authorize_custom_declarations(self):
        checksum = 2895848103575852611
        for number in (2168, 2169):
            self.assertTrue(matches_vanilla_palette(checksum, [], protocol=number))
            self.assertFalse(matches_vanilla_palette(checksum, [object()], protocol=number))
        self.assertFalse(matches_vanilla_palette(checksum, [], protocol=1001))

    def test_uncached_sections_and_empty_columns(self):
        p = Protocol(924)
        b = p.binding
        packet = b.SubChunkPacket(cache_enabled=False, uncached_sub_chunk_data=[b.SubChunkPacket.UncachedSubChunkPacketData()])
        self.assertEqual(len(_section_entries(p.decode(p.encode(packet)))), 1)
        for count, expected in ((0, None), (0xffffffff, -1), (0xfffffffe, 7)):
            packet = b.LevelChunkPacket(sub_chunks_count=count, client_request_sub_chunk_limit=7)
            self.assertEqual(_request_limit(p.decode(p.encode(packet)), 924), expected)

    def test_legacy_delta_preserves_omitted_position_components(self):
        p = Protocol(924)
        packet = p.binding.MoveActorDeltaPacket()
        move = packet.move_data
        move.header = 65
        move.new_position_x = 8.5
        packet.move_data = move
        data = _actor_motion_data(p.decode(p.encode(packet)))
        self.assertEqual((data.new_position_x, data.new_position_y, data.new_position_z), (8.5, None, None))
        self.assertTrue(data.is_on_ground)

    def test_parkour_search_checks_the_current_observed_pad(self):
        _, blocks = RegionNativeModel().fixture(protocol=2225)
        search = ParkourSearch(blocks)
        self.assertEqual(search.find(blocks, (0, 66, 0), lambda cell: cell == (1, 66, 0),
                                lambda: False, False, (1, 66, 0), origin=(0, 66, 0)), {})
