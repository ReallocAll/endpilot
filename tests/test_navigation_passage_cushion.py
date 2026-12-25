"""Only a proven horizontal separation can suppress a cushion door-cell fallback."""
from types import SimpleNamespace as NS
from unittest import TestCase
from endpilot.entities import EntityMetadataValue
from endpilot.movement import Movement
from endpilot.protocol import Protocol

class PassageCushion(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)
        self.entity = NS(runtime_id=2, actor_type="minecraft:cushion",
                         position=(1.5,64.,0.5), reported_velocity=(0.,0.,0.))
        self.geometry = NS(bounding_box=None, reported_scale=1., reported_width=.999,
                           reported_height=.249)
        self.metadata = {0: EntityMetadataValue(7,0), 92: EntityMetadataValue(7,0)}
        entities = NS(snapshot=lambda:(self.entity,), _player_views={},
                      observed_entity_geometry=lambda *_:self.geometry,
                      observed_entity_metadata=lambda *_:self.metadata)
        self.movement = NS(_entities=entities, packets=NS(protocol=self.protocol), player_id=1)
        self.sweep = ((-.81,64.,2.199),(.015,65.8,2.8))
        self.cell = (0,64,2)
        self.fallback = [(self.cell,(1,65,3))]

    def boxes(self, *, swept=True):
        return list(Movement._navigation_placement_boxes(self.movement, None,
                    unresolved_near=self.cell, players=False,
                    passage_sweep=self.sweep if swept else None))

    def test_actual_grid_separation_only_for_walk_sweep(self):
        self.assertEqual(self.boxes(), [])
        self.assertEqual(self.boxes(swept=False), self.fallback)

    def test_touching_or_overlapping_horizontal_cell_remains_blocked(self):
        self.entity.position=(0.5,64.,2.5)
        self.assertEqual(self.boxes(), self.fallback)

    def test_missing_invalid_or_conflicting_observations_remain_blocked(self):
        for attr, val in (("reported_width",None),("reported_width",1.01),
                          ("reported_height",None),("reported_scale",.5)):
            old=getattr(self.geometry,attr); setattr(self.geometry,attr,val)
            self.assertEqual(self.boxes(),self.fallback)
            setattr(self.geometry,attr,old)
        for position, velocity in (((1.51,64.,0.5),(0.,0.,0.)),
                                    ((1.5,64.,0.5),None),
                                    ((1.5,64.,0.5),(.1,0.,0.))):
            self.entity.position=position; self.entity.reported_velocity=velocity
            self.assertEqual(self.boxes(),self.fallback)
        self.entity.position=(1.5,64.,0.5); self.entity.reported_velocity=(0.,0.,0.)
        self.metadata={0:EntityMetadataValue(7,0)}
        self.assertEqual(self.boxes(),self.fallback)
        self.metadata[92]=EntityMetadataValue(7,0)
        for flag in (self.protocol.binding.ActorFlags.HAS_COLLISION,
                     self.protocol.binding.ActorFlags.HAS_GRAVITY,
                     self.protocol.binding.ActorFlags.RIDING):
            i=int(flag); key=0 if i<64 else 92
            self.metadata[key]=EntityMetadataValue(7,1<<(i%64))
            self.assertEqual(self.boxes(),self.fallback)
            self.metadata[key]=EntityMetadataValue(7,0)

    def test_other_actors_and_known_boxes_unchanged(self):
        self.entity.actor_type="minecraft:armor_stand"
        self.assertEqual(self.boxes(),self.fallback)
        self.entity.actor_type="minecraft:cushion"
        self.geometry.bounding_box=((0.,64.,2.),(1.,65.,3.))
        self.assertEqual(self.boxes(),self.fallback)
        self.assertEqual(self.boxes(swept=False),self.fallback)
        self.entity.actor_type="minecraft:player"
        self.assertEqual(self.boxes(),[])
        self.assertEqual(list(Movement._navigation_placement_boxes(self.movement,None,
                         unresolved_near=self.cell, players=True,passage_sweep=self.sweep)),self.fallback)

    def test_protocol_scope(self):
        self.movement.packets.protocol=NS(number=2224,binding=self.protocol.binding)
        self.assertEqual(self.boxes(),self.fallback)
