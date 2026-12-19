"""One exact signed reply or no geometry, independently of the transport."""
from unittest import TestCase

from endpilot._navigation_sections import SectionQuery, UnusableSectionReply
from endpilot._navigation_terrain import standing_box
from endpilot.protocol import Protocol


class NavigationSectionsCore(TestCase):
    def test_exact_offset_ownership_and_read_only_layers(self):
        p=Protocol(2225)
        b=p.binding
        query=SectionQuery(standing_box((0,85,0),(1,85,2)).owners)
        req=query.packet(p)
        self.assertEqual(query.center,(-1,5,-1))
        response=b.SubChunkPacket(center_pos=req.center_pos,dimension_type=0,sub_chunk_data=[
            b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=offset,result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)
            for offset in reversed(req.sub_chunk_pos_offsets)
        ])
        rows=query.decode(p,p.encode(response))
        self.assertEqual(set(rows),query.owners)
        self.assertEqual(rows[(0,85,0)],(3690217760,None))
        with self.assertRaises(TypeError):
            rows[(0,85,0)]=(0,None)
        data=response.sub_chunk_data
        for bad in (data[:-1],data[:-1]+data[1:2]):
            response.sub_chunk_data=bad
            with self.assertRaises(UnusableSectionReply):
                query.decode(p,p.encode(response))
