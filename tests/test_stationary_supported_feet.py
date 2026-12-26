"""Two observed 2259 floor/body columns; owner transport and motion are models.
No test claims a server ground report, mining, or placement receipt.
"""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot import Bot,FootGoal,NavigationRules
from endpilot.blocks import Blocks
from endpilot.block_data import _hashes_for_name
from endpilot.movement import Movement,PositionObservation
from endpilot.protocol import Protocol
import test_navigation_contact_ascent as contact

# Actual terrain capture: initial grass site (-5,68,-7) and adjacent dirt
# site (-5,68,-8), with both observed air layers in the player's body.
AIR=3690217760;DIRT=2186211206;GRASS=3727763636
ORIGIN=(-4.495779037475586,70.62001037597656,-6.494083881378174)
MINING_FEET=(-4.4999719423152245,69.00001037597656,-7.494702182929003)
TABLE_FEET=(-4.4999998174692815,69.00001037597656,-6.50513545570786)
RULES=NavigationRules(search_radius=2,vertical_radius=2,max_digs=0,max_placements=0,
                     allow_swimming=False,allow_parkour=False,allow_sprinting=False)

class StationarySupportedFeet(IsolatedAsyncioTestCase):
    def fixture(self):
        p=Protocol(2259)
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,subscribe_reader_end=lambda _:lambda:None,
                             _reader_end_result=lambda:(False,None))
        owner=Movement(wire,1,_gap_jump_allowed=lambda:True,movement_speed=.1)
        blocks=Blocks(wire,owner,None,hashed_runtime_ids=True,player_game_type='SURVIVAL',_verified_vanilla_palette_protocol=2259)
        owner.position=owner._input_position=ORIGIN
        owner._position_observation=PositionObservation(ORIGIN,'Respawn',1);owner._position_sequence=1
        owner._ray_pose_current=True;owner._observed_feet_ride_epoch=0;owner._actor_flag_words={0:0,92:0}
        owner._observed_ground=None;owner._swimming=False;owner._predicted_jump_blocks=blocks
        for z,floor in ((-8,DIRT),(-7,GRASS)):
            for y in (68,69,70):
                blocks._updates[-5,y,z,0]=floor if y==68 else AIR
                blocks._updates[-5,y,z,1]=AIR
        bot=Bot('Stance',protocol=2259);bot._movement,bot._blocks=owner,blocks
        return bot,owner,blocks

    def move_model_to(self,owner,feet):
        owner._set_input_origin((feet[0],feet[1]+1.62,feet[2]))

    def test_observed_ordinary_sites_do_not_need_old_eye_to_equal_input_eye(self):
        for expected in (MINING_FEET,TABLE_FEET):
            with self.subTest(feet=expected):
                bot,owner,blocks=self.fixture();self.move_model_to(owner,expected)
                self.assertNotEqual(owner.position,owner.input_position)
                actual=bot.stationary_supported_feet()
                self.assertEqual(actual,owner.state.feet_position)
                self.assertAlmostEqual(actual[1],expected[1],places=6)
                self.assertEqual(owner._fixed_mining_stance(blocks,survival=True)[2],actual)
                self.assertIsNone(owner.state.on_ground)
                self.assertIsNone(owner.state.predicted_support_contact)
                self.assertEqual(owner.position_observation.sequence,1)
                self.assertEqual(owner.position_observation.position,ORIGIN)

    async def test_native_ordinary_navigation_on_same_columns_proves_both_current_sites(self):
        bot,owner,blocks=self.fixture();sent=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            sent.append(packet)
        with patch.object(owner,'_send_typed_input',side_effect=send):
            for stand in ((-5,69,-8),(-5,69,-7)):
                result=await owner.navigate(blocks,FootGoal(stand),RULES,ticks=80,timeout=5)
                self.assertEqual((result.status,result.stand_position),('reached',stand),result)
                actual=bot.stationary_supported_feet()
                self.assertEqual(actual,owner.state.feet_position)
                self.assertEqual(owner._fixed_mining_stance(blocks,survival=True)[2],actual)
                self.assertIsNone(owner.state.on_ground)
                self.assertIsNone(owner.state.predicted_support_contact)
                self.assertEqual(owner.position_observation.sequence,1)
        self.assertTrue(sent)

    def test_unknown_floor_aux_air_hanging_moving_or_invalidated_pose_is_not_support(self):
        for fault in ('unknown_floor','air_floor','unknown_aux','wet_aux','blocked','elevated','offcenter',
                      'moving','force','release','server_false','no_anchor','old_sequence','different_report',
                      'no_ray','teleport','cancel'):
            with self.subTest(fault=fault):
                bot,owner,blocks=self.fixture();self.move_model_to(owner,TABLE_FEET)
                floor=(-5,68,-7)
                if fault=='unknown_floor':del blocks._updates[*floor,0]
                elif fault=='air_floor':blocks._updates[*floor,0]=AIR
                elif fault=='unknown_aux':del blocks._updates[*floor,1]
                elif fault=='wet_aux':blocks._updates[*floor,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
                elif fault=='blocked':blocks._updates[-5,70,-7,0]=DIRT
                elif fault=='elevated':self.move_model_to(owner,(TABLE_FEET[0],69.0788678,TABLE_FEET[2]))
                elif fault=='offcenter':self.move_model_to(owner,(-4.2,TABLE_FEET[1],TABLE_FEET[2]))
                elif fault=='moving':owner._velocity=(.01,0.,0.)
                elif fault=='force':owner._external_motion_position_sequence=1
                elif fault=='release':owner._unconfirmed_ground_release_tick=owner._tick
                elif fault=='server_false':owner._observed_ground=False
                elif fault=='no_anchor':owner._position_observation=None
                elif fault=='old_sequence':owner._position_sequence=2
                elif fault=='different_report':owner.position=(-4.2,70.62,-6.5)
                elif fault=='no_ray':owner._ray_pose_current=False
                elif fault=='teleport':owner._teleport_pending=1
                elif fault=='cancel':owner._stop_requested=True
                self.assertIsNone(bot.stationary_supported_feet())
                self.assertIsNone(owner._fixed_mining_stance(blocks,survival=True))

    def test_epoch_or_current_pose_cannot_change_during_witness(self):
        for fault in ('epoch','pose','input','force','terrain','ground'):
            with self.subTest(fault=fault):
                bot,owner,blocks=self.fixture();self.move_model_to(owner,TABLE_FEET)
                original=blocks._level_walk_clearance
                def change(*a,**k):
                    result=original(*a,**k)
                    if fault=='epoch':owner._dimension_epoch+=1
                    elif fault=='pose':owner._prediction_pose_revision+=1
                    elif fault=='input':self.move_model_to(owner,(-4.5,69.,-6.52))
                    elif fault=='force':owner._external_motion_position_sequence=1
                    elif fault=='terrain':blocks._navigation_revision+=1
                    elif fault=='ground':owner._observed_ground=False
                    return result
                with patch.object(blocks,'_level_walk_clearance',side_effect=change):
                    self.assertIsNone(bot.stationary_supported_feet())

    async def test_owned_mining_recheck_does_not_relax_public_input_lock(self):
        bot,owner,blocks=self.fixture();self.move_model_to(owner,TABLE_FEET)
        self.assertIsNone(owner._fixed_mining_stance(blocks,survival=True,input_owned=True))
        self.assertIsNotNone(bot.stationary_supported_feet())
        async with owner._action_lock:
            self.assertIsNone(bot.stationary_supported_feet())
            self.assertIsNone(owner._fixed_mining_stance(blocks,survival=True))
            self.assertEqual(owner._fixed_mining_stance(blocks,survival=True,input_owned=True)[2],
                             owner.state.feet_position)
            owner._external_motion_position_sequence=owner._position_sequence
            self.assertIsNone(owner._fixed_mining_stance(blocks,survival=True,input_owned=True))

    def test_explicit_airborne_report_requires_original_bound_contact(self):
        owner,blocks=contact.ContactAscent().fixture()
        bot=Bot('Stance',protocol=2259);bot._movement,bot._blocks=owner,blocks
        self.assertIs(owner.state.on_ground,False)
        self.assertIs(owner.state.predicted_support_contact,True)
        self.assertEqual(bot.stationary_supported_feet(),owner.state.feet_position)
        owner._idle_fall_contact=None
        self.assertIsNone(bot.stationary_supported_feet())
