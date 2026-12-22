"""The exact shape of one signed terrain request and its atomic reply.

This module decodes data, not provenance. The action must bind the request
and reply to its original live reader, world and owner before using rows.
"""

from dataclasses import dataclass
from struct import iter_unpack
from types import MappingProxyType

from bedrock_protocol import DecodeError, nbt

from ._navigation_terrain import Cell, Rows, _dry_states, section_group, signed_section
from .protocol import RawPacket
from .subchunks import SubChunk, _decode_sub_chunk_actor, parse_sub_chunk_prefix


class UnusableSectionReply(ValueError):
    """The reply cannot establish all registered owner cells."""


def _xyz(v) -> Cell:
    return v.x, v.y, v.z


@dataclass(frozen=True, slots=True)
class SectionQuery:
    owners: frozenset[Cell]
    center_at_key: bool = False

    def __post_init__(self):
        if (type(self.owners) is not frozenset or not 0<len(self.owners)<=4096
                or any(type(p) is not tuple or len(p)!=3 or
                       any(type(v) is not int or not -2**31<=v<2**31 for v in p)
                       for p in self.owners)
                or section_group(self.owners) is None
                or type(self.center_at_key) is not bool
                or self.center_at_key and len(self.keys)!=1):
            raise ValueError("invalid original terrain scope")

    @property
    def keys(self) -> tuple[Cell, ...]:
        keys=section_group(self.owners)
        assert keys is not None
        return keys

    @property
    def center(self) -> Cell:
        x,y,z=self.keys[0]
        # In a one-section request Y is an offset from the column origin.
        return (x,0,z) if len(self.keys)==1 and not self.center_at_key else (x,y,z)

    @property
    def offsets(self) -> tuple[Cell, ...]:
        x,y,z=self.center
        return tuple((a-x,b-y,c-z) for a,b,c in self.keys)

    def packet(self, protocol):
        if protocol.number!=2225:
            raise ValueError("unsupported signed terrain protocol")
        b=protocol.binding
        x,y,z=self.center
        return b.SubChunkRequestPacket(dimension_type=0,center_pos=b.SubChunkPos(x=x,y=y,z=z),
            sub_chunk_pos_offsets=[b.SubChunkPacket.SubChunkPosOffset(x=dx,y=dy,z=dz)
                                   for dx,dy,dz in self.offsets])

    def decode(self, protocol, raw: RawPacket, *, extend=None, retain_projector=None,
               retain_inline_actor=None) -> Rows:
        keys=self.keys
        if (protocol.number!=2225 or raw.header!=protocol.binding.SubChunkPacket.ID
                or not 0<len(raw.body)<=len(keys)*32768+4096):
            raise UnusableSectionReply("not one original terrain reply payload")
        try:
            reply=protocol.decode(raw)
        except (DecodeError,ValueError,TypeError) as error:
            raise UnusableSectionReply("invalid terrain reply") from error
        if (type(reply) is not protocol.binding.SubChunkPacket or protocol.encode(reply)!=raw
                or reply.cache_enabled or int(reply.dimension_type)!=0 or _xyz(reply.center_pos)!=self.center):
            raise UnusableSectionReply("wrong signed terrain reply")
        keys_by_offset=dict(zip(self.offsets,keys,strict=True))
        entries=reply.sub_chunk_data
        if len(entries)!=len(keys_by_offset):
            raise UnusableSectionReply("partial terrain reply")
        chunks={}
        for entry in entries:
            key=keys_by_offset.pop(_xyz(entry.sub_chunk_pos_offset),None)
            if key is None or entry.blob_id is not None:
                raise UnusableSectionReply("foreign, duplicate or blob-backed terrain")
            data=entry.serialized_sub_chunk
            if entry.result.name=="SUCCESS_ALL_AIR" and data in (None,b""):
                chunks[key]=None
            elif entry.result.name=="SUCCESS":
                chunks[key]=_inline(protocol.binding,key,data)
            else:
                raise UnusableSectionReply("terrain reply has no inline layer proof")
        air=_dry_states().air
        rows={}
        def lookup(p, *, capture_actor=False):
            key=signed_section(p)
            if key not in chunks:
                return None
            c=chunks[key]
            if c is None:
                return air,None
            chunk,actor_cells=c
            x,y,z=(v&15 for v in p)
            # Inline actors stay unavailable to ordinary navigation. The
            # private diagnostic can inspect their owner row and exact kind.
            if p in actor_cells:
                if capture_actor and retain_inline_actor is not None:
                    retain_inline_actor(p, (actor_cells[p], (chunk.get_block(x,y,z),
                                                            chunk.get_block(x,y,z,layer=1))))
                return None
            return chunk.get_block(x,y,z),chunk.get_block(x,y,z,layer=1)

        def project(owners, *, capture_actor=False):
            for p in owners:
                row=lookup(p, capture_actor=capture_actor)
                if row is not None:
                    rows[p]=row
        project(self.owners, capture_actor=True)
        view=MappingProxyType(rows)
        if extend is not None:
            extra=extend(view)
            if len(extra)+len(self.owners)>4096 or not all(signed_section(p) in chunks for p in extra):
                raise UnusableSectionReply("extended owner outside signed reply")
            project(extra)
        if retain_projector is not None:
            retain_projector(lookup)
        return view


def _inline(binding, key: Cell, data: bytes) -> tuple[SubChunk, dict[Cell, str]]:
    if (type(data) is not bytes or not 4<=len(data)<=32768 or data[0]!=9 or data[1] not in (1,2)
            or int.from_bytes(data[2:3],signed=True)!=key[1]):
        raise UnusableSectionReply("invalid signed inline section")
    try:
        chunk,end=parse_sub_chunk_prefix(data)
    except ValueError as error:
        raise UnusableSectionReply("invalid inline block palette") from error
    for layer in chunk.storages:
        bits,size=layer.bits,len(layer.palette)
        if bits not in (0,1,2,3,4,5,6,8,16) or not 0<size<=1<<bits:
            raise UnusableSectionReply("invalid runtime palette width")
        if size==1<<bits:
            continue
        mask,slots,remaining=(1<<bits)-1,32//bits,4096
        for word, in iter_unpack("<I",layer.words):
            for _ in range(min(slots,remaining)):
                if (word & mask)>=size:
                    raise UnusableSectionReply("palette index outside the runtime storage")
                word >>= bits
            remaining -= slots
    actor_cells={}
    while end<len(data):
        if len(actor_cells)==256:
            raise UnusableSectionReply("too many inline block actors")
        try:
            packet, next_end=_decode_sub_chunk_actor(binding,data,end)
            root=packet.data
            if (not end<next_end<=len(data)
                    or not all(axis in root and isinstance(root[axis],nbt.IntTag) for axis in "xyz")
                    or "id" not in root or not isinstance(root["id"],nbt.StringTag) or not root["id"].value
                    or binding.encode(packet)!=b"\0\0\0"+data[end:next_end]):
                raise ValueError("incomplete actor root")
            pos=tuple(root[axis].value for axis in "xyz")
        except (DecodeError,ValueError,TypeError,OverflowError) as error:
            raise UnusableSectionReply("invalid inline block actor") from error
        if signed_section(pos)!=key or pos in actor_cells:
            raise UnusableSectionReply("foreign or duplicate inline block actor")
        actor_cells[pos]=root["id"].value
        end=next_end
    return chunk,actor_cells
