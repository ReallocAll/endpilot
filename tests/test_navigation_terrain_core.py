"""Pure terrain checks for the new navigation core; no client or fixture state."""
from itertools import product
from unittest import TestCase

from endpilot._navigation_terrain import (
    TerrainFit, TerrainRoles, drop_phases, fit, fit_standing, prove_dry_standing_plane, sand_foundations, section_group, standing_box,
)
from endpilot.block_data import _dry_exterior_indices, _lookup_state_ids, vanilla_block_state


_SMALL_FLOWERS = (
    "allium azure_bluet blue_orchid cornflower dandelion lily_of_the_valley "
    "orange_tulip oxeye_daisy pink_tulip poppy red_tulip white_tulip"
).split()


class NavigationTerrainCore(TestCase):
    def test_scope_comes_from_body_and_halo_not_wire_center(self):
        corner=standing_box((0,85,0),(1,85,2))
        self.assertEqual(section_group(corner.owners),((-1,5,-1),(-1,5,0),(0,5,-1),(0,5,0)))
        vertical=standing_box((-11,-1,-11),(-12,-1,-9))
        self.assertEqual(section_group(vertical.owners),((-1,-1,-1),(-1,0,-1)))
        self.assertEqual(len(section_group(standing_box((0,63,0),(1,63,2)).owners)),8)

    def test_missing_wet_and_unsupported_dry_shapes_stay_unknown(self):
        roles=standing_box((0,85,0),(0,85,0))
        air,grass,short=3690217760,3727763636,2827903781
        rows={p:(grass if p in roles.support else air,None) for p in roles.owners}
        foot=(0,85,0)
        self.assertIs(fit(roles,rows|{foot:(short,None)}),TerrainFit.CLEAR)
        self.assertIs(fit(roles,rows|{foot:(short,0x483b8b2a)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,rows|{foot:(grass,None)}),TerrainFit.BLOCKED)
        self.assertIs(fit(roles,rows|{(0,84,0):(air,None)}),TerrainFit.BLOCKED)
        self.assertIs(fit(roles,rows|{(0,84,0):(short,None)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,{p:v for p,v in rows.items() if p!=foot}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,rows|{foot:(short,)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(TerrainRoles(frozenset(),roles.support,roles.body),rows),TerrainFit.UNKNOWN)

    def test_leaf_litter_is_dry_body_cover_not_a_floor_or_coast_grant(self):
        roles=standing_box((0,65,0),(1,65,0))
        air,grass,litter=3690217760,3727763636,10836905
        rows={p:(grass if p in roles.support else air,None) for p in roles.owners}
        foot,floor=(1,65,0),(1,64,0)
        self.assertIs(fit(roles,rows|{foot:(litter,None)}),TerrainFit.CLEAR)
        self.assertIs(fit(roles,rows|{foot:(litter,air)}),TerrainFit.CLEAR)
        self.assertIs(fit(roles,rows|{foot:(litter,0x483b8b2a)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,rows|{floor:(litter,None)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,rows|{foot:(litter,None)},dry_body=frozenset()),TerrainFit.UNKNOWN)

    def test_thin_snow_only_uses_dry_grass_backing_and_an_unmixed_feet_sweep(self):
        start,end=(0,85,0),(1,85,0)
        roles=standing_box(start,end)
        air,grass=(3690217760,None),(3727763636,None)
        rows=dict.fromkeys(roles.owners,air)|dict.fromkeys(roles.support,grass)
        foot,head,floor,edge,under=(1,85,0),(1,86,0),(1,84,0),(1,85,1),(1,84,1)
        snow,mixed,deep,wet=(3699616834,None),(3699616834,2827903781),(3638142011,None),(3699616834,0x483b8b2a)
        clear=rows|{foot:snow,edge:mixed,under:grass}
        def sweep(blocks):
            return fit_standing(start,end,blocks,feet_y=85.)
        self.assertIs(sweep(clear),TerrainFit.CLEAR)
        self.assertIs(fit(roles,clear),TerrainFit.UNKNOWN)
        for invalid in (clear|{foot:mixed},clear|{foot:deep},clear|{foot:wet},
                        clear|{foot:(3252054983,None)},clear|{head:snow},
                        clear|{floor:snow},clear|{edge:wet},clear|{under:wet},
                        clear|{under:air},{p:v for p,v in clear.items() if p!=under},
                        {p:v for p,v in clear.items() if p!=floor}):
            self.assertIsNot(sweep(invalid),TerrainFit.CLEAR)

    def test_fitted_terminal_cannot_follow_an_ordinary_drop(self):
        from endpilot._navigation_plan import _dry_route_candidates, NoDryRoute
        from endpilot._navigation_terrain import standing_box

        start,end=(0,70,-4),(0,69,5)
        owners=standing_box(start,(0,70,5)).owners | standing_box((0,69,-4),end).owners
        air,grass,snow=(3690217760,None),(3727763636,None),(3699616834,None)
        rows={cell: grass if cell[1] < (70 if cell[2]<=0 else 69) else air for cell in owners}
        # No cover in the ordinary early drop; only at its far, flat successor.
        rows[end]=snow
        for goal_y in (end[1],None):
            with self.subTest(goal_y=goal_y), self.assertRaises(NoDryRoute):
                tuple(_dry_route_candidates(rows,start,end[::2],(0,-4,0,5),goal_y=goal_y,
                                            fitted_drop_end=end))

    def test_wide_terminal_drop_overlap_can_reuse_only_proved_ground_covers(self):
        from endpilot._navigation_terrain import _fit_wide_terminal_ground_cover, drop_phases

        lip,land,stop=(0,70,0),(0,69,1),(0,69,3)
        top,bottom,transit,coast=drop_phases(lip,land,stop)
        air,grass,snow=(3690217760,None),(3727763636,None),(3699616834,None)
        owners=frozenset.union(*(phase.owners for phase in (top,bottom,transit,coast)))
        rows=dict.fromkeys(owners,air)|dict.fromkeys(top.support|bottom.support,grass)
        rows.update({lip:snow,land:snow})
        self.assertTrue(_fit_wide_terminal_ground_cover(lip,land,stop,rows))
        self.assertFalse(_fit_wide_terminal_ground_cover(lip,land,(0,69,2),rows))
        for pos,replacement in (((0,69,0),air), (lip,(snow[0],0x483b8b2a)),
                                (land,(3638142011,None)), ((0,70,1),snow),
                                ((0,71,2),grass)):
            self.assertFalse(_fit_wide_terminal_ground_cover(lip,land,stop,rows|{pos:replacement}))
        self.assertFalse(_fit_wide_terminal_ground_cover(
            lip,land,stop,{p:v for p,v in rows.items() if p!=(0,68,1)}))

    def test_catalog_support_and_contained_halo_are_distinct(self):
        roles=standing_box((0,85,0),(1,85,0))
        air,oak,terracotta,slab,wall=3690217760,4065577688,2426825366,2055113703,1646651022
        rows={p:(air,None) for p in roles.owners}
        rows[(0,84,0)],rows[(1,84,0)]=(oak,None),(terracotta,None)
        halo=(-1,85,0)
        self.assertIs(fit(roles,rows|{halo:(slab,None)}),TerrainFit.CLEAR)
        self.assertIs(fit(roles,rows|{halo:(wall,None)}),TerrainFit.UNKNOWN)
        self.assertIs(fit(roles,rows|{(1,85,0):(oak,None)}),TerrainFit.BLOCKED)
        self.assertIs(fit(roles,rows|{(1,84,0):(slab,None)}),TerrainFit.UNKNOWN)
        sand=138639715  # Exact full-block collision does not make gravity irrelevant.
        self.assertIs(fit(roles,rows|{(1,84,0):(sand,None)}),TerrainFit.UNKNOWN)

    def test_cardinal_standing_sweep_uses_one_exact_support_plane(self):
        start,end=(0,85,0),(2,85,0)
        roles=standing_box(start,end)
        air,stone,top=(3690217760,None),(2150698529,None),(2459293329,None)
        rows=dict.fromkeys(roles.owners,air)|dict.fromkeys(roles.support,stone)
        middle=(1,84,0)
        self.assertIs(fit_standing(start,end,rows,feet_y=85.),TerrainFit.CLEAR)
        self.assertIs(fit_standing(start,end,rows,feet_y=85.5),TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(start,end,rows|{middle:air},feet_y=85.),TerrainFit.BLOCKED)
        self.assertIs(fit_standing(start,end,rows|{middle:top},feet_y=85.),TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(start,end,rows|{middle:top},feet_y=85.,admit_top_slab=True),TerrainFit.CLEAR)

    def test_shallow_top_requires_exact_dry_motion_neutral_clearance(self):
        owners=frozenset(product(range(-1,2),range(66,71),range(-1,2)))
        air,stone,torch=(3690217760,None),(2150698529,None),(4090812401,None)
        floor,body,head=(0,67,0),(0,68,0),(0,69,0)
        rows=dict.fromkeys(owners,air)|{floor:stone,body:torch}
        self.assertIsNone(prove_dry_standing_plane(floor,rows))
        self.assertEqual(prove_dry_standing_plane(floor,rows,allow_upper_torch=True),(68.,owners))
        for invalid in (rows|{head:stone},rows|{floor:(1234506994,None)},
                        rows|{floor:(1362066814,None)},rows|{floor:(2459293329,None)},
                        rows|{body:(torch[0],0x483b8b2a)},
                        {p:v for p,v in rows.items() if p!=head}):
            self.assertIsNone(prove_dry_standing_plane(floor,invalid,allow_upper_torch=True))

    def test_malformed_optional_halo_catalog_disables_all_evidence(self):
        leaves = (
            "acacia_leaves azalea_leaves azalea_leaves_flowered birch_leaves cherry_leaves "
            "dark_oak_leaves jungle_leaves mangrove_leaves oak_leaves orange_poplar_leaves "
            "pale_oak_leaves red_poplar_leaves spruce_leaves yellow_poplar_leaves"
        ).split()
        names=(["minecraft:air", "minecraft:bush", "minecraft:fern"]
               + [f"minecraft:{name}" for name in leaves for _ in range(4)]
               + ["minecraft:vine"]*16 + ["minecraft:wildflowers"]*32
               + [f"minecraft:{name}" for name in _SMALL_FLOWERS] + ["minecraft:wall"])
        valid=list(range(1,len(names)-1))
        self.assertEqual(_dry_exterior_indices(valid,names),frozenset(valid))
        malformed=(None, tuple(valid), [True]+valid[1:], [1.0]+valid[1:],
                   [0]+valid[1:], [len(names)-1]+valid[1:], [-1]+valid[1:], [len(names)]+valid[1:],
                   [2]+valid[1:], valid[:-1])
        for raw in malformed:
            with self.subTest(raw=raw):
                self.assertFalse(_dry_exterior_indices(raw,names))
        self.assertFalse(_dry_exterior_indices(valid,names+["minecraft:vine"]))
        self.assertFalse(_dry_exterior_indices(valid,names[:-2]+["minecraft:wall"]*2))

    def test_sampled_plant_states_only_clear_dry_adjacent_owners(self):
        roles=standing_box((0,85,0),(1,85,0))
        air,grass=3690217760,3727763636
        rows={p:(grass if p in roles.support else air,None) for p in roles.owners}
        halo,foot,floor=(-1,85,0),(1,85,0),(1,84,0)
        states=[("minecraft:bush",{}),("minecraft:fern",{})]+[("minecraft:vine",{"vine_direction_bits":d}) for d in range(16)]
        states.extend(("minecraft:spruce_leaves",{"persistent_bit":p,"update_bit":u})
                      for p,u in product(range(2),repeat=2))
        states.extend(("minecraft:wildflowers",{"minecraft:cardinal_direction":d,"growth":g})
                      for d,g in product(("north","south","east","west"),range(8)))
        states.extend((f"minecraft:{name}",{}) for name in _SMALL_FLOWERS)
        for name,properties in states:
            with self.subTest(name=name,properties=properties):
                _,state_id=_lookup_state_ids(name,properties)
                state=vanilla_block_state(state_id,hashed=True)
                self.assertTrue(state.dry_owner_contained)
                self.assertIsNone(state.collision_boxes)
                self.assertEqual(state.dry_collision_boxes,
                                 () if name=="minecraft:cornflower" else None)
                self.assertIs(fit(roles,rows|{halo:(state_id,None)}),TerrainFit.CLEAR)
                self.assertIs(fit(roles,rows|{halo:(state_id,air)}),TerrainFit.CLEAR)
                for pos, secondary in ((halo,0x483b8b2a),(foot,None),(floor,None)):
                    self.assertIs(fit(roles,rows|{pos:(state_id,secondary)}),TerrainFit.UNKNOWN)
        # The new family proof adds only dry, disjoint exterior roles.
        for name in (
            "acacia_leaves", "azalea_leaves", "azalea_leaves_flowered", "birch_leaves",
            "dark_oak_leaves", "jungle_leaves", "mangrove_leaves", "orange_poplar_leaves",
            "pale_oak_leaves", "yellow_poplar_leaves",
        ):
            for persistent, update in product(range(2), repeat=2):
                _,state_id=_lookup_state_ids(f"minecraft:{name}",{"persistent_bit":persistent,"update_bit":update})
                self.assertIs(fit(roles,rows|{halo:(state_id,None)}),TerrainFit.CLEAR)
                for pos, secondary in ((halo,0x483b8b2a),(foot,None),(floor,None)):
                    self.assertIs(fit(roles,rows|{pos:(state_id,secondary)}),TerrainFit.UNKNOWN)
        for name in ("minecraft:wither_rose","minecraft:torchflower"):
            _,state_id=_lookup_state_ids(name,{})
            self.assertFalse(vanilla_block_state(state_id,hashed=True).dry_owner_contained)
            self.assertIs(fit(roles,rows|{halo:(state_id,None)}),TerrainFit.UNKNOWN)

    def test_drop_checks_upper_coast_and_actual_lower_body_separately(self):
        top,bottom,transit,coast=drop_phases((1,85,0),(1,84,1),(1,84,2))
        air,grass,short=3690217760,3727763636,2827903781
        owners=top.owners|bottom.owners|transit.owners|coast.owners
        rows={p:(grass if p in top.support|bottom.support else air,None) for p in owners}
        rows[(1,84,1)]=(short,None)
        self.assertIs(fit(transit,rows,dry_body=transit.body&bottom.body),TerrainFit.CLEAR)
        self.assertIs(fit(transit,rows,dry_body=frozenset()),TerrainFit.UNKNOWN)
        self.assertIs(fit(coast,rows|{(1,86,2):(short,None)},dry_body=frozenset()),TerrainFit.UNKNOWN)
        spruce=(1404704691,None)
        overhead=(1,86,1)
        self.assertIs(fit(bottom,rows|{overhead:spruce}),TerrainFit.CLEAR)
        self.assertIs(fit(transit,rows|{overhead:spruce},dry_body=transit.body&bottom.body),TerrainFit.UNKNOWN)

    def test_only_primary_stock_water_below_and_outside_sweep_is_neutral(self):
        roles=standing_box((0,85,0),(1,85,0))
        air,grass=3690217760,3727763636
        rows={p:(grass if p in roles.support else air,None) for p in roles.owners}
        low,high,body,floor=(-1,84,1),(-1,85,1),(1,85,0),(1,84,0)
        for name in ("minecraft:water","minecraft:flowing_water"):
            for depth in range(16):
                _,water=_lookup_state_ids(name,{"liquid_depth":depth})
                for dry_extra in (None,air):
                    self.assertIs(fit(roles,rows|{low:(water,dry_extra)}),TerrainFit.CLEAR)
                for pos,row in ((high,(water,None)),(body,(water,None)),(floor,(water,None)),
                                (low,(water,water)),(low,(air,water)),(low,None)):
                    self.assertIs(fit(roles,rows|{pos:row}),TerrainFit.UNKNOWN)
                self.assertIs(fit(roles,rows|{low:(water,None),floor:None}),TerrainFit.UNKNOWN)
                self.assertIs(fit(roles,rows|{low:(water,None),floor:(air,None)}),TerrainFit.BLOCKED)
        for name,properties in (("minecraft:lava",{"liquid_depth":0}),("minecraft:bubble_column",{"drag_down":0})):
            _,kind=_lookup_state_ids(name,properties)
            self.assertIs(fit(roles,rows|{low:(kind,None)}),TerrainFit.UNKNOWN)

    def test_dry_sand_support_and_height_relative_halo_are_separate(self):
        roles=standing_box((0,69,0),(0,69,0))
        air,sand,stone,wet=(3690217760,None),(138639715,None),(2754680827,None),(138639715,0x483b8b2a)
        top,foundation,below,at_feet,body=(0,68,0),(0,64,0),(1,68,0),(1,69,0),(0,69,0)
        rows=dict.fromkeys(roles.owners,air)|{(0,y,0):sand for y in range(65,69)}|{foundation:stone}
        for replacement in (air,sand,wet,(0x11111111,None),None):
            with self.subTest(replacement=replacement):
                floors,deps=sand_foundations(rows|{foundation:replacement},roles.owners,set(),69)
                self.assertFalse(floors or deps)
        floors,deps=sand_foundations(rows,roles.owners,set(),69)
        self.assertEqual(floors,{top})
        self.assertEqual(deps,{(0,y,0) for y in range(64,68)})
        for altered, expected in (
            ({below:sand},TerrainFit.CLEAR), ({at_feet:sand},TerrainFit.UNKNOWN),
            ({body:sand},TerrainFit.BLOCKED), ({below:wet},TerrainFit.UNKNOWN), ({top:wet},TerrainFit.UNKNOWN),
        ):
            with self.subTest(altered=altered):
                self.assertIs(fit(roles,rows|altered,sand_floors=floors),expected)
        self.assertIs(fit(roles,rows),TerrainFit.UNKNOWN)
