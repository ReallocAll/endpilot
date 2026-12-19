"""The exact shape of one signed terrain request and its atomic reply.

This module decodes data, not provenance. The action must bind the request
and reply to its original live reader, world and owner before using rows.
"""

from dataclasses import dataclass
from struct import iter_unpack
from types import MappingProxyType

from bedrock_protocol import DecodeError

from ._navigation_terrain import Cell, Rows, _dry_states, section_group, signed_section
from .protocol import RawPacket
from .subchunks import SubChunk, parse_sub_chunk_prefix


class UnusableSectionReply(ValueError):
    """The reply cannot establish all registered owner cells."""


def _xyz(v) -> Cell:
    return v.x, v.y, v.z


@dataclass(frozen=True, slots=True)
class SectionQuery:
    owners: frozenset[Cell]

    def __post_init__(self):
        if (type(self.owners) is not frozenset or not 0<len(self.owners)<=4096
                or any(type(p) is not tuple or len(p)!=3 or
                       any(type(v) is not int or not -2**31<=v<2**31 for v in p)
                       for p in self.owners)
                or section_group(self.owners) is None):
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
        return (x,0,z) if len(self.keys)==1 else (x,y,z)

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

    def decode(self, protocol, raw: RawPacket) -> Rows:
        if (protocol.number!=2225 or raw.header!=protocol.binding.SubChunkPacket.ID
                or not 0<len(raw.body)<=4*32768+4096):
            raise UnusableSectionReply("not one original terrain reply payload")
        try:
            reply=protocol.decode(raw)
        except (DecodeError,ValueError,TypeError) as error:
            raise UnusableSectionReply("invalid terrain reply") from error
        if (type(reply) is not protocol.binding.SubChunkPacket or protocol.encode(reply)!=raw
                or reply.cache_enabled or int(reply.dimension_type)!=0 or _xyz(reply.center_pos)!=self.center):
            raise UnusableSectionReply("wrong signed terrain reply")
        keys_by_offset=dict(zip(self.offsets,self.keys,strict=True))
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
                chunks[key]=_inline(key,data)
            else:
                raise UnusableSectionReply("terrain reply has no inline layer proof")
        air=_dry_states().air
        rows={}
        for p in self.owners:
            c=chunks[signed_section(p)]
            if c is None:
                rows[p]=(air,None)
            else:
                x,y,z=(v&15 for v in p)
                rows[p]=(c.get_block(x,y,z),c.get_block(x,y,z,layer=1))
        return MappingProxyType(rows)


def _inline(key: Cell, data: bytes) -> SubChunk:
    if (type(data) is not bytes or not 4<=len(data)<=32768 or data[0]!=9 or data[1] not in (1,2)
            or int.from_bytes(data[2:3],signed=True)!=key[1]):
        raise UnusableSectionReply("invalid signed inline section")
    try:
        chunk,end=parse_sub_chunk_prefix(data)
    except ValueError as error:
        raise UnusableSectionReply("invalid inline block palette") from error
    # The first bounded lane accepts complete block-only sections. Do not
    # interpret or silently discard a block-actor payload as navigation data.
    if end!=len(data):
        raise UnusableSectionReply("inline block actor tail is unsupported")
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
    return chunk
