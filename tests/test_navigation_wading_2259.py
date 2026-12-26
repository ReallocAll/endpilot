"""Measured stock 2259 block observations; this is not a recorded swim trajectory."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot.block_data import _hashes_for_name
from endpilot.blocks import BlockObservation, Blocks, _WadingShore
from endpilot.movement import Movement
from endpilot.navigation import FootGoal, NavigationRules, _GoalState, _StandingGraph
from endpilot.protocol import Protocol

START = (0, -59, 0)
LAND = (6, -59, 0)
DEPTHS = (0, 1, 2, 3, 2, 1)
ROWS = json.loads(Path(__file__).with_name("fixtures").joinpath("navigation_2259_wading_observed.json").read_text())


class Wading2259(TestCase):
    def fixture(self, number=2259, *, verified=True, hashed=True, custom=False):
        b = object.__new__(Blocks)
        b._protocol = number
        b.packets = SimpleNamespace(protocol=Protocol(number))
        b._custom_blocks = custom
        b._verified_vanilla_palette_protocol = number if verified else None
        b.hashed_runtime_ids = hashed
        b.dimension_id = 0
        b._navigation_revision = 0
        b._missing_sections = None
        rows = {}
        for pos, runtime, air, extra, extra_air in ROWS:
            pos = tuple(pos)
            rows[pos, 0] = BlockObservation(pos, runtime, 0, air)
            rows[pos, 1] = BlockObservation(pos, extra, 1, extra_air)
        b.observed_block = lambda pos, layer=0: rows.get((pos, layer))
        return b, rows

    def graph(self, b, *, allow_water=True):
        rules = NavigationRules(max_digs=0, max_placements=0, allow_swimming=True,
                                allow_parkour=False, search_radius=8, vertical_radius=4)
        return _StandingGraph(b, START, rules, allow_vertical=True, allow_gap=True,
                              allow_water=allow_water, grass_path_walking=lambda: True)

    def test_real_water_observations_prove_same_wading_geometry(self):
        for number in (2225, 2259):
            with self.subTest(number=number):
                b, _ = self.fixture(number)
                g = self.graph(b)
                shore = b._wading_water_crossing(START, 1, 0, 6)
                self.assertEqual(shore, _WadingShore(DEPTHS, 3, 4))
                self.assertEqual(g._water_shore(START, LAND, 6), shore)
                plan = g.plan(START, _GoalState(FootGoal(LAND)), limit=299)
                self.assertEqual((plan.status, plan.nodes), ("found", (START, LAND)))

    def test_unqualified_palette_and_other_water_families_remain_closed(self):
        for bad in ({"verified": False}, {"hashed": False}, {"custom": True}):
            with self.subTest(bad=bad):
                b, _ = self.fixture(**bad)
                self.assertIs(b._wading_water_crossing(START, 1, 0, 6), False)
        b, _ = self.fixture()
        self.assertIs(b._still_water_crossing(START, 1, 0, 6), False)
        self.assertIs(b._roofed_water_crossing(START, 1, 0, 4), False)
        self.assertIs(self.graph(b, allow_water=False)._water_shore(START, LAND, 6), False)

    def test_flow_water_aux_water_unknown_head_support_and_dangerous_exit(self):
        for fault in ("flow", "wet_aux", "unknown_water", "head", "missing_support", "unsafe_exit"):
            with self.subTest(fault=fault):
                b, rows = self.fixture()
                if fault in ("flow", "wet_aux"):
                    pos = (2, -60, 0)
                    layer = int(fault == "wet_aux")
                    runtime = next(h for h in _hashes_for_name("minecraft:water", protocol=2259)
                                   if h != 1211861802) if fault == "flow" else 1211861802
                    rows[pos, layer] = BlockObservation(pos, runtime, layer, False)
                elif fault == "unknown_water":
                    del rows[(2, -60, 0), 0]
                elif fault == "head":
                    pos = (3, -58, 0)
                    rows[pos, 0] = BlockObservation(pos, 2150698529, 0, False)
                elif fault == "missing_support":
                    del rows[(1, -61, 0), 0]
                elif fault == "unsafe_exit":
                    pos = (6, -60, 0)
                    magma = _hashes_for_name("minecraft:magma", protocol=2259)[0]
                    rows[pos, 0] = BlockObservation(pos, magma, 0, False)
                self.assertNotIsInstance(b._wading_water_crossing(START, 1, 0, 6), _WadingShore)


class WadingEntry2259(IsolatedAsyncioTestCase):
    def fixture(self, air_supply):
        p = Protocol(2259)
        native = p.binding
        wire = SimpleNamespace(protocol=p, subscribe_raw=lambda _: lambda: None,
                               subscribe_reader_end=lambda _: lambda: None,
                               _reader_end_result=lambda: (False, None))
        owner = Movement(wire, 1, _gap_jump_allowed=lambda: True, movement_speed=.1,
                         _navigation_air_supply=lambda: air_supply)
        blocks = Blocks(wire, owner, None, hashed_runtime_ids=True, player_game_type="SURVIVAL",
                        _verified_vanilla_palette_protocol=2259)
        # Synthetic accepted dry Respawn at the server-observed stable foot cell.
        # The actual baseline SDK correction was stale/airborne; don't turn it
        # into a grounded report or pretend to replay its full motion.
        owner._on_packet(p.encode(native.RespawnPacket(
            runtime_id=1, state=native.PlayerRespawnState.READY_TO_SPAWN,
            pos=native.Vec3(x=.5, y=-59 + 1.62, z=.5))))
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone = 2150698529
        for x in range(-4, 11):
            for z in range(-4, 5):
                for y in range(-64, -51):
                    solid = (y <= -60 or -59 <= y <= -55
                             and ((abs(z) == 1 and -3 <= x <= 8) or (x in (-3, 8) and z == 0)))
                    blocks._updates[x, y, z, 0] = stone if solid else air
                    blocks._updates[x, y, z, 1] = air
        for pos, runtime, _, extra, extra_air in ROWS:
            pos = tuple(pos)
            blocks._updates[*pos, 0] = runtime
            blocks._updates[*pos, 1] = air if extra_air else extra
        return owner, blocks

    async def test_air_budget_and_initial_dry_entry(self):
        rules = NavigationRules(search_radius=8, vertical_radius=4, max_expansions=299,
                                max_digs=0, max_placements=0, allow_parkour=False)
        for air_supply in (300, 186, None):
            with self.subTest(air=air_supply):
                owner, blocks = self.fixture(air_supply)
                sent = []
                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    sent.append(packet)
                    owner._stop_requested = True
                with patch.object(owner, "_send_typed_input", side_effect=send):
                    result = await owner.navigate(blocks, FootGoal(LAND), rules, ticks=250, timeout=24)
                if air_supply == 300:
                    self.assertEqual((result.status, result.frames), ("stopped", 1))
                    self.assertEqual(sent[0].move.y, 1.)
                    self.assertIsNone(owner.state.on_ground)
                else:
                    self.assertFalse(any(q.move.y > 0 for q in sent))
                    self.assertNotEqual(result.status, "reached")
