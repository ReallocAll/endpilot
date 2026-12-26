"""Stock 1.26.71.1 Script API ray evidence, separate from body collision."""
from math import fmod
from types import SimpleNamespace as NS
import unittest

from endpilot import block_data as bd
from endpilot.block_raycast import _plant_raycast_outline
from endpilot.blocks import Blocks, BlockObservation


class PositionedPlant2259(unittest.TestCase):
    def blocks(self, protocol, placements, *, extra=None, verified=True):
        b = object.__new__(Blocks)
        b._protocol = protocol
        b.dimension_id = 0
        b.packets = NS(protocol=NS(number=protocol))
        b._custom_blocks = False
        b.hashed_runtime_ids = True
        b._verified_vanilla_palette_protocol = protocol if verified else None
        air = bd._hashes_for_name("minecraft:air", protocol=protocol)[0]
        def observe(pos, layer=0):
            if layer == 1 and extra is not None and pos in extra:
                runtime = extra[pos]
                return None if runtime is None else BlockObservation(pos, runtime, 1, False)
            runtime = placements.get(pos, air) if layer == 0 else air
            return BlockObservation(pos, runtime, layer, runtime == air)
        b.observed_block = observe
        return b

    def test_origin_matches_pinned_raw_selection_not_visual_box(self):
        for name in ("minecraft:short_grass", "minecraft:fern", "minecraft:dandelion"):
            runtime = bd._hashes_for_name(name, protocol=2259)[0]
            self.assertTrue(bd._known_offset_plant_2259(runtime))
            box, unknown = _plant_raycast_outline(
                (0, 0, 0), name, {}, empty_extra_layer=True, protocol=2259)
            self.assertFalse(unknown)
            for value, raw in zip(box, bd._OFFSET_PLANT_ORIGIN_2259[name], strict=True):
                self.assertAlmostEqual(value, raw, delta=2e-7)

    def test_real_stock_script_face_locations_and_edge_contrasts(self):
        # Actual independent stock BDS Script API getBlockFromRay,
        # includePassableBlocks=true. It returns absolute fractional face
        # coordinates; integer/overhanging bounds may wrap at the cell edge.
        # Values frozen from a new flat control fixture, not product-generated.
        cases = (
            ("short_grass", (4,80,4), (.016666650772094727,.7833333015441895,.21666669845581055,.016666889190673828,.6533355712890625)),
            ("short_grass", (-4,80,4), (.05000019073486328,.75,.05000019073486328,.8499999046325684,.720001220703125)),
            ("short_grass", (4,80,-4), (.05000019073486328,.75,.04999971389770508,.8499999046325684,.720001220703125)),
            ("short_grass", (-4,80,-4), (.016666889190673828,.7833333015441895,.21666669845581055,.016666889190673828,.6533355712890625)),
            ("fern", (10,80,0), (.1833333969116211,.983332633972168,.3500000238418579,.1499999761581421,.7866668701171875)),
            ("dandelion", (0,80,10), (.13333332538604736,.6833333969116211,.03333282470703125,.5833330154418945,.5999984741210938)),
        )
        for name, pos, actual in cases:
            with self.subTest(name=name, pos=pos):
                block = "minecraft:" + name
                runtime = bd._hashes_for_name(block, protocol=2259)[0]
                b = self.blocks(2259, {pos:runtime})
                box, unresolved = b._outline_at(pos)
                self.assertFalse(unresolved)
                self.assertEqual(b._public_raycast_outline_at(pos), (box, False))
                predicted = tuple(abs(fmod(box[i],1.)) for i in (0,3,2,5,4))
                for pred, real in zip(predicted,actual,strict=True):
                    self.assertAlmostEqual(pred, real, delta=2e-6)
                # Replay the observed high-Y and low-Z inside/outside ray
                # contrast on known air around the selection shape.
                for local_y, local_z, expected in (
                    (actual[-1]-.03,.5,"hit"),(actual[-1]+.03,.5,"miss"),
                    (.4,actual[2]+.03,"hit"),(.4,actual[2]-.03,"miss"),
                ):
                    origin=(pos[0]-.75,pos[1]+local_y,pos[2]+local_z)
                    end=(pos[0]+1.75,pos[1]+local_y,pos[2]+local_z)
                    trace = b._raycast_public_towards(origin, end, 2.5)
                    self.assertEqual(trace.status, expected)
                    if expected == "hit":
                        self.assertEqual(trace.position, pos)

    def test_real_natural_neighbor_does_not_block_clear_ray_but_can_be_hit(self):
        # Original actual natural eye/neighbor/target positions. The target
        # and remaining surrounding air here form a synthetic control, not
        # a claim that the complete original world was reconstructed.
        grass=(-704,64,306)
        target=(-702,64,306)
        grass_id=2827903781
        oak=bd._hashes_for_name("minecraft:oak_log",protocol=2259)[0]
        b=self.blocks(2259,{grass:grass_id,target:oak})
        eye=(-702.747314453125,65.62001037597656,305.56982421875)
        end=(-701.5,64.5,306.5)
        hit=b._raycast_public_towards(eye, end, 4.5)
        self.assertEqual((hit.status,hit.position),("hit",target))
        # A direct ray through the actual selection must hit the grass, not
        # the target behind it. Collision empty is not selection empty.
        hit=b._raycast_public_towards((-704.5, 64.4, 306.5), end, 4.5)
        self.assertEqual((hit.status,hit.position),("hit",grass))
        unknown=self.blocks(2259,{grass:4294967294,target:oak})
        blocked=unknown._raycast_public_towards(eye, end, 4.5)
        self.assertEqual((blocked.status,blocked.position),("unknown",grass))

    def test_aux_identity_protocol_and_unproved_plant_remain_distinct(self):
        pos=(4,80,4)
        grass=2827903781
        water=bd._hashes_for_name("minecraft:water",protocol=2259)[0]
        for extra in (None,water):
            b=self.blocks(2259,{pos:grass},extra={pos:extra})
            self.assertEqual(b._outline_at(pos),(None,True))
        b=self.blocks(2259,{pos:grass},verified=False)
        self.assertEqual(b._outline_at(pos),(None,True))
        self.assertFalse(bd._known_offset_plant_2259(4294967294))
        poppy=bd._hashes_for_name("minecraft:poppy",protocol=2259)[0]
        self.assertFalse(bd._known_offset_plant_2259(poppy))
        self.assertEqual(self.blocks(2259,{pos:poppy})._outline_at(pos),(None,True))
        self.assertEqual(self.blocks(2225,{pos:grass})._outline_at(pos),(None,True))
        old_flower=bd._hashes_for_name("minecraft:dandelion",protocol=2225)[0]
        old=self.blocks(2225,{pos:old_flower})
        self.assertEqual(old._outline_at(pos),(None,True))
        self.assertEqual(old._public_raycast_outline_at(pos),
                         _plant_raycast_outline(pos,"minecraft:dandelion",{},empty_extra_layer=True))
        new=self.blocks(2259,{pos:old_flower})
        self.assertEqual(new._outline_at(pos),old._public_raycast_outline_at(pos))
