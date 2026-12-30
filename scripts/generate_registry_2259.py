"""Generate the hashed vanilla identity registry from pinned Bedrock Data r26_u7.

The upstream export has no native runtime palette indices. The generated
layout order is an internal indexing aid, never an unhashed network ID.
2259 physical metadata is separate from identity. Old measured metadata is
eligible only for exact typed name/state/hash agreement and matching
available static geometry, friction and mining properties.
"""
import argparse
from hashlib import sha1, sha256
from itertools import product
import json
from math import isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "src/endpilot/data/v2225"
OUTPUT = ROOT / "src/endpilot/data/v2259"
REVISION = "6a4ae4634be8e2b4e9f3889f6b7cc9dc30175855"
TREE = "f022538ce441cd6339bf2eee7d06a98f9426ec9f"
OLD_DIGESTS = {
    "harvest.json": "ae6b56ecc070daec67ac89f98cf1610c5874d34554c02f099b947ac40172f59d",
    "collision.json": "14d156079e53165f99b3600ec021046a787ba1617a8d5a18fff797868d84d856",
    "outline.json": "db495db1a0bef6a50b97469b8e52901d0dc1c95891fa3126fd8be7cf919aa914",
}
PROTOCOL = 2259
VERSION = 18168865
# Compatibility mask: ordinary shape, outline, mining-rule/drop metadata.
COLLISION, OUTLINE, MINING = 1, 2, 4


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def git_object(kind, data):
    return sha1(f"{kind} {len(data)}\0".encode()+data).digest()


def git_tree(root):
    parts = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.encode() + (b"/" if p.is_dir() else b"")):
        if child.name == ".git":
            continue
        if child.is_symlink():
            raise ValueError(f"unexpected symlink {child}")
        if child.is_dir():
            mode, digest = b"40000", git_tree(child)
        elif child.is_file():
            mode = b"100755" if child.stat().st_mode & 0o111 else b"100644"
            digest = git_object("blob", child.read_bytes())
        else:
            raise ValueError(f"unexpected source path {child}")
        parts.append(mode + b" " + child.name.encode() + b"\0" + digest)
    return git_object("tree", b"".join(parts))


def read_source(root):
    if git_tree(root).hex() != TREE:
        raise ValueError("source checkout does not match pinned upstream Git tree")
    manifest = json.loads((root / "manifest.json").read_bytes())
    if (manifest["format_version"] != "1.0.0" or manifest["game"] !=
            {"version": "1.26.71.1", "channel": "stable", "protocol": PROTOCOL}
            or manifest["palette"] != {"type": "hashed", "block_state_version": VERSION}
            or manifest["license"] != "CC-BY-4.0"):
        raise ValueError("unexpected Bedrock Data manifest")
    return manifest


def read_old():
    data = {}
    for name,digest in OLD_DIGESTS.items():
        raw=(BASE/name).read_bytes()
        if sha256(raw).hexdigest()!=digest:
            raise ValueError(f"old comparison base changed: {name}")
        data[name]=json.loads(raw)
    return data


def rows(root, directory, key):
    for p in sorted((root/directory).glob("*.json")):
        value=json.loads(p.read_bytes())
        if value["format_version"]!="1.0.0":
            raise ValueError(f"unsupported schema {p}")
        yield value[key]


def kind(value):
    if type(value) is bool:return "byte"
    if type(value) is int:return "int"
    if type(value) is str:return "string"
    raise ValueError(f"unsupported state value {value!r}")


def normalized(value):
    return int(value) if type(value) is bool else value


def typed_identity(properties):
    return tuple(sorted((k,kind(v),normalized(v)) for k,v in properties.items()))


def valid_box(value):
    if (type(value) is not list or len(value)!=6 or
            any(type(x) not in (int,float) or not isfinite(x) for x in value)
            or any(value[i]>value[i+3] for i in range(3))):
        raise ValueError(f"invalid upstream AABB {value!r}")
    return tuple(value)


def collision(value):
    if type(value) is not list:
        raise ValueError("unexpected collision shapes")
    return tuple(sorted(valid_box(list(box)) for box in value))


def outline(value):
    box=valid_box(list(value))
    return () if all(box[i]==box[i+3] for i in range(3)) else box


def old_comparison(data):
    a=data["harvest.json"];c=data["collision.json"];o=data["outline.json"]
    old={}
    first=0
    for ((last,name),layout_id,hardness) in zip(a["block_names"],a["state_lookup"]["layout_ids"],
                                                   a["block_catalog"]["hardness"],strict=True):
        layout=a["state_lookup"]["layouts"][layout_id]
        for index,values in zip(range(first,last+1),product(*(r[2] for r in layout)),strict=True):
            identity=tuple(sorted((key,kind,value) for (key,kind,_),value in zip(layout,values,strict=True)))
            old[name,identity]=(index,hardness)
        first=last+1
    return old,a,c,o


def registry(root,manifest,old_data, *, base_shapes=None):
    old,a,c,o=old_comparison(old_data)
    hashes=set(); names=set();blocks=[]; shapes=[];shape_ids={};outlines=[];outline_ids={}
    if base_shapes is not None:
        shapes = [tuple(tuple(box) for box in shape) for shape in base_shapes["collision"]]
        outlines = [tuple(box) for box in base_shapes["outline"]]
        shape_ids = {shape: i for i, shape in enumerate(shapes)}
        outline_ids = {box: i for i, box in enumerate(outlines)}
    old_friction=dict(a["terrain"]["friction_overrides"])
    counts={"blocks":0,"states":0,"exact_identity":0,"collision_compatible":0,
            "outline_compatible":0,"mining_compatible":0}
    def intern(value,table,index):
        if value not in index:index[value]=len(table);table.append(value)
        return index[value]
    for block in rows(root,"blocks","block"):
        name=block["identifier"]
        if name in names or not name.startswith("minecraft:"):raise ValueError(f"duplicate block {name}")
        names.add(name)
        layout=[]
        for key,values in sorted(block["states"].items()):
            kinds={kind(value) for value in values}
            if len(kinds)!=1 or len(set(values))!=len(values):raise ValueError(f"mixed/duplicate state {name} {key}")
            layout.append([key,kinds.pop(),[normalized(value) for value in values]])
        by_identity={}
        for part in block["permutations"]:
            identity=typed_identity(part["states"])
            if identity in by_identity:raise ValueError(f"duplicate permutation {name} {identity}")
            by_identity[identity]=part
        entries=[]
        for values in product(*(r[2] for r in layout)):
            identity=tuple((key,kind,value) for (key,kind,_),value in zip(layout,values,strict=True))
            part=by_identity.pop(identity)
            raw=part["network_id"]
            if type(raw) is not int or not -(1<<31)<=raw<=(1<<32)-1:
                raise ValueError(f"invalid hash {raw}")
            network=raw&0xffffffff
            if network in hashes:raise ValueError(f"duplicate network hash {network}")
            hashes.add(network)
            geometry=collision(part.get("collision_shapes",block.get("collision_shapes")))
            ray=outline(part.get("outline",block.get("outline")))
            friction=part.get("friction",block["friction"])
            emission=part.get("light_emission",block.get("light_emission"))
            dampening=part.get("light_dampening",block.get("light_dampening"))
            hardness=part.get("destroy_speed",block["destroy_speed"])
            required=part.get("requires_correct_tool_for_drops",block.get("requires_correct_tool_for_drops"))
            if (type(friction) not in (int,float) or not isfinite(friction)
                or type(hardness) not in (int,float) or not isfinite(hardness)
                or type(required) is not bool or any(type(v) is not int or not 0<=v<=15 for v in (emission,dampening))):
                raise ValueError(f"invalid state metadata {name}")
            previous=-1;flags=0
            match=old.get((name,identity))
            if match is not None and a["palette"][match[0]][0]==network:
                previous,old_hardness=match;counts["exact_identity"]+=1
                shape=c["shapes"][c["shape_ids"][previous]]
                if shape is not None and collision(shape)==geometry and friction==old_friction.get(previous,.6):
                    flags|=COLLISION;counts["collision_compatible"]+=1
                old_ray=o["boxes"][o["shape_ids"][previous]]
                if old_ray is not None and (outline(old_ray) if old_ray else ())==ray:
                    flags|=OUTLINE;counts["outline_compatible"]+=1
                rule=a["rules"][a["palette"][previous][1]]
                # An existing rule and unchanged hardness/tool qualification,
                # with the same ray geometry, can carry the old measured
                # mining metadata. Never infer a new material's speed/drop.
                if (rule is not None and hardness==old_hardness and
                        required==(rule[0] is not None) and flags&OUTLINE and
                        (shape is None or flags&COLLISION)):
                    flags|=MINING;counts["mining_compatible"]+=1
            entries.append([network,previous,flags,intern(geometry,shapes,shape_ids),
                            intern(ray,outlines,outline_ids),friction,emission,dampening,hardness])
        if by_identity:raise ValueError(f"extra state permutations {name}")
        blocks.append([name,layout,entries]);counts["blocks"]+=1;counts["states"]+=len(entries)
    if manifest["game"]["protocol"] == PROTOCOL and (counts["blocks"],counts["states"])!=(1507,25047):
        raise ValueError(f"unexpected upstream block count {counts}")
    out={"shapes.json":encode({"collision":shapes,"outline":outlines})}
    # Keep individually reviewable deterministic shards; no fake runtime IDs.
    for i in range(0,len(blocks),200):
        out[f"blocks-{i//200:02d}.json"]=encode(blocks[i:i+200])
    return out,counts


def generate(source):
    source=Path(source)
    upstream=read_source(source)
    out,counts=registry(source,upstream,read_old())
    items=[];tags={};names=set();ids=set()
    for item in rows(source,"items","item"):
        name,item_id,capacity=item["identifier"],item["id"],item["max_stack_size"]
        if name in names or item_id in ids or type(item_id) is not int or type(capacity) is not int or capacity<=0:
            raise ValueError(f"duplicate/invalid item {name}")
        names.add(name);ids.add(item_id)
        items.append([name,item_id,capacity,item["armor_value"]])
        for tag in item.get("tags",[]):
            tags.setdefault(tag,[]).append(name)
    biomes=[];ids=set()
    for row in rows(source,"biomes","biome"):
        i=row["id"]
        if i in ids or type(i) is not int:raise ValueError(f"duplicate/invalid biome {i}")
        ids.add(i);biomes.append([i,row["identifier"],row["temperature"],row["downfall"],row["rain"],row["tags"]])
    entities=[];ids=set()
    for row in rows(source,"entities","entity"):
        rid=row["rid"]
        if rid in ids or type(rid) is not int:raise ValueError(f"duplicate/invalid entity {rid}")
        ids.add(rid);entities.append([row["identifier"],rid,row["bid"],row["has_spawn_egg"],row["summonable"]])
    if (len(items),len(biomes),len(entities))!=(2109,90,139):raise ValueError("unexpected registry counts")
    out["items.json"]=encode(sorted(items))
    out["recipe-tags.json"]=encode({tag:sorted(set(v)) for tag,v in sorted(tags.items())})
    out["biomes.json"]=encode({"protocol":PROTOCOL,"biomes":sorted(biomes)})
    out["entities.json"]=encode(sorted(entities))
    counts.update(items=len(items),biomes=len(biomes),entities=len(entities))
    out["manifest.json"]=encode({"source":f"EndstoneMC/bedrock-data@{REVISION}","source_tree":TREE,
        "upstream":upstream,"license_text":(source/"LICENSE").read_text(encoding="utf-8"),"old_source_digests":OLD_DIGESTS,"counts":counts,
        "sha256":{name:sha256(raw).hexdigest() for name,raw in sorted(out.items())}})
    return out


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path);p.add_argument("--check",action="store_true")
    a=p.parse_args();expected=generate(a.source)
    OUTPUT.mkdir(exist_ok=True)
    for name,raw in expected.items():
        path=OUTPUT/name
        if a.check:
            if path.read_bytes()!=raw:raise SystemExit(f"registry output differs: {name}")
        else:path.write_bytes(raw)
    print(json.loads(expected["manifest.json"])["counts"])


if __name__=="__main__":
    main()
