"""One exact signed reply or no geometry, independently of the transport."""
from itertools import product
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

    def test_vertical_face_uses_the_same_signed_atomic_request(self):
        p=Protocol(2225)
        b=p.binding
        for cells, center, offsets in (
            (((63,63,615),(63,64,615),(64,63,615),(64,64,615)),
             (3,3,38),((0,0,0),(0,1,0),(1,0,0),(1,1,0))),
            (((-33,-1,-17),(-33,-1,-16),(-33,0,-17),(-33,0,-16)),
             (-3,-1,-2),((0,0,0),(0,0,1),(0,1,0),(0,1,1))),
        ):
            with self.subTest(center=center):
                query=SectionQuery(frozenset(cells))
                request=query.packet(p)
                self.assertEqual(query.center,center)
                self.assertEqual(query.offsets,offsets)
                parts=[b.SubChunkPacket.SubChunkPacketData(
                    sub_chunk_pos_offset=offset, result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)
                    for offset in request.sub_chunk_pos_offsets]
                reply=b.SubChunkPacket(center_pos=request.center_pos, sub_chunk_data=list(reversed(parts)))
                self.assertEqual(set(query.decode(p,p.encode(reply))),set(cells))
                reply.sub_chunk_data=parts[:-1]
                with self.assertRaises(UnusableSectionReply):
                    query.decode(p,p.encode(reply))
                with self.assertRaises(ValueError):  # Diagonal only.
                    SectionQuery(frozenset((cells[0],cells[-1])))
        with self.assertRaises(ValueError):  # Even only four sections cannot span three axes.
            SectionQuery(frozenset(((0,63,0),(16,63,0),(16,64,0),(16,64,16))))

    def test_three_axis_request_needs_every_adjacent_section(self):
        p=Protocol(2225)
        b=p.binding
        owners=frozenset(product((-1,0),repeat=3))
        query=SectionQuery(owners)
        request=query.packet(p)
        self.assertEqual(query.center,(-1,-1,-1))
        self.assertEqual(query.offsets,tuple(product((0,1),repeat=3)))
        entries=[b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=offset,result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)
            for offset in reversed(request.sub_chunk_pos_offsets)]
        reply=b.SubChunkPacket(center_pos=request.center_pos,sub_chunk_data=entries)
        self.assertEqual(dict(query.decode(p,p.encode(reply))),dict.fromkeys(owners,(3690217760,None)))
        with self.assertRaises(ValueError):
            SectionQuery(owners-{(0,0,0)})
        reply.sub_chunk_data=entries[:-1]
        with self.assertRaises(UnusableSectionReply):
            query.decode(p,p.encode(reply))

    def test_actor_tail_does_not_supply_a_navigation_row(self):
        from bedrock_protocol import nbt

        p=Protocol(2225)
        b=p.binding
        a,plain=(1,65,1),(2,65,1)
        query=SectionQuery(frozenset((a,plain)))
        request=query.packet(p)
        actor=b.BlockActorDataPacket(pos=b.BlockPos(x=0,y=0,z=0),data=nbt.CompoundTag({
            "id":nbt.StringTag("FlowerPot"),
            **{axis:nbt.IntTag(value) for axis,value in zip("xyz",a,strict=True)},
        }))
        root=b.encode(actor)[3:]
        uniform=b"\x09\x01\x04\x01\x00"
        item=b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=request.sub_chunk_pos_offsets[0],
            result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
            serialized_sub_chunk=uniform+root,
        )
        reply=b.SubChunkPacket(center_pos=request.center_pos,dimension_type=0,sub_chunk_data=[item])
        self.assertEqual(dict(query.decode(p,p.encode(reply))),{plain:(0,None)})
