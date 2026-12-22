"""One signed dry route produces typed inputs, not evidence of an effect."""

from math import hypot
from struct import pack
from unittest import IsolatedAsyncioTestCase

from bedrock_protocol import nbt

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_sections import UnusableSectionReply
from endpilot.block_data import _lookup_state_ids
from endpilot.compression import PacketConnection
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol, read_batch

_AIR=3690217760


def signed_varint(value):
    value=value if value<2**31 else value-2**32
    value=(value<<1)^(value>>31)
    result=[]
    while value>=128:
        result.append((value&127)|128)
        value>>=7
    return bytes(result+[value])


def dry_reply(protocol, plan, *, missing_floor=None, obstacle=None, actor=None):
    b=protocol.binding
    stone=_lookup_state_ids("minecraft:stone",{})[1]
    entries=[]
    for key,offset in zip(plan.query.keys,plan.query.packet(protocol).sub_chunk_pos_offsets,strict=True):
        words=[]
        for i in range(0,4096,32):
            word=0
            for bit in range(32):
                j=i+bit
                pos=((key[0]<<4)+(j>>8),(key[1]<<4)+(j&15),(key[2]<<4)+((j>>4)&15))
                if (pos[1]==plan.start[1]-1 and pos!=missing_floor) or pos==obstacle:
                    word|=1<<bit
            words.append(word)
        data=bytes((9,1,key[1]&255,3))+pack('<128I',*words)
        data+=signed_varint(2)+signed_varint(_AIR)+signed_varint(stone)
        if actor is not None and tuple(v>>4 for v in actor)==key:
            packet=b.BlockActorDataPacket(pos=b.BlockPos(x=0,y=0,z=0),data=nbt.CompoundTag({
                "id":nbt.StringTag("FlowerPot"),
                **{axis:nbt.IntTag(value) for axis,value in zip("xyz",actor,strict=True)},
            }))
            data+=b.encode(packet)[3:]
        entries.append(b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=offset,result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
            serialized_sub_chunk=data))
    return b.SubChunkPacket(center_pos=plan.query.packet(protocol).center_pos,
                            sub_chunk_data=list(reversed(entries)))


class DryNavigationContracts(IsolatedAsyncioTestCase):
    def setUp(self):
        self.protocol=Protocol(2225)
        self.plan=DryActionPlan.from_opening((-2.5,85.62001037597656,-2.5),(0.,0.),XZGoal((1,-1)))

    async def test_signed_route_and_typed_owned_writer(self):
        p=self.protocol
        b=p.binding
        request=self.plan.query.packet(p)
        self.assertEqual((request.center_pos.x,request.center_pos.y,request.center_pos.z),(-1,5,-1))
        self.assertEqual(tuple((q.x,q.y,q.z) for q in request.sub_chunk_pos_offsets),
                         ((0,0,0),(0,0,1),(1,0,0),(1,0,1)))
        reply=p.encode(dry_reply(p,self.plan))
        route,frames=self.plan.compile(p,reply)
        self.assertEqual(route.cells[0],self.plan.start)
        self.assertEqual(route.cells[-1],self.plan.target)
        self.assertEqual(len(route.spans),2)
        self.assertEqual(len(frames),40)
        self.assertTrue(all(frame.position==self.plan.ready and not frame.effort for frame in frames[:4]))
        self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
        self.assertLess(hypot(frames[-1].position[0]-1.5,frames[-1].position[2]+.5),.12)
        packets=[frame.packet(p,tick) for tick,frame in enumerate(frames,1)]
        self.assertTrue(all(type(packet) is b.PlayerAuthInputPacket for packet in packets))

        # This is only the existing typed ownership gate, not a new live driver.
        class Link:
            def __init__(self):
                self.sent=[]
            async def send(self,data):
                self.sent.extend(read_batch(data))

        link=Link()
        connection=PacketConnection(link,p,b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        owner=connection._claim_player_input()
        with self.assertRaises(PermissionError):
            await connection.send(packets[0])
        with self.assertRaises(PermissionError):
            await connection.send(p.encode(packets[0]),_input_owner=owner)
        self.assertEqual(link.sent,[])
        await connection.send(request)
        for packet in packets:
            await connection.send(packet,_input_owner=owner)
        self.assertEqual(link.sent,[p.encode(request),*map(p.encode,packets)])
        connection._revoke_player_input(owner)
        with self.assertRaises(PermissionError):
            await connection.send(packets[-1],_input_owner=owner)

    def test_partial_foreign_or_unknown_geometry_cannot_compile(self):
        p=self.protocol
        reply=dry_reply(p,self.plan)
        entries=reply.sub_chunk_data
        for bad in (entries[:-1],entries[:-1]+entries[:1]):
            reply.sub_chunk_data=bad
            with self.assertRaises(UnusableSectionReply):
                self.plan.compile(p,p.encode(reply))
        goal=self.plan.target
        floor=(goal[0],goal[1]-1,goal[2])
        for changes in ({"missing_floor":floor},{"obstacle":goal},{"actor":goal}):
            with self.subTest(changes=changes), self.assertRaises(NoDryRoute):
                self.plan.compile(p,p.encode(dry_reply(p,self.plan,**changes)))

        with self.assertRaises(NoDryMotion):
            self.plan.compile(p,p.encode(dry_reply(p,self.plan)),max_frames=5)
        with self.assertRaises(NoDryRoute):
            DryActionPlan.from_opening((-2.4,85.62,-2.5),(0.,0.),XZGoal((1,-1)))
