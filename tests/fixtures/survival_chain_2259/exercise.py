"""Run a deterministic ordinary survival chain against a prepared private BDS."""

import argparse
import asyncio
import json
import math
from pathlib import Path
from uuid import uuid4

from endpilot import BlockPlacementGoal, Bot, NavigationRules, NearGoal
from endpilot.qa import PacketTimeline

LOGS=[(2,-60,0),(0,-60,2),(-2,-60,0)]
STONES=[(4,-60,0),(4,-60,2),(4,-60,-2),(-4,-60,0),(-4,-60,2),(-4,-60,-2),(0,-60,-4),(2,-60,-4)]
def report(event, **fields):
    print(json.dumps({"event":event,**fields},default=str),flush=True)

async def main(url, identity, *, stop_after_table=False, resume=False):
    bot=Bot("EP40Check", protocol=2259, **identity)
    timeline=PacketTimeline(max_kept=2000)
    def inventory():
        return {idx:(bot.item_registry.name_for_id(item.id),int(item.stack_size),item.net_id_variant) for idx,item in bot.inventory_slots.items() if item.id}
    def name_at(pos):
        b=bot.observed_block_state(pos)
        return None if b is None else b.name
    async def collect(pos, expected):
        before=name_at(pos)
        result=await bot.collect_block(pos,ticks=200,search_radius=8,timeout=20)
        report("collect",target=pos,block_before=before,block_after=name_at(pos),status=result.status,own_id=bot.player_id,
               collector=result.collector_id,pickup=result.pickup_confirmed,delta=result.inventory_delta,
               drops=[(d.runtime_id,d.actor_type) for d in result.drops],
               inventory=inventory(),approach=str(result.approach))
        assert result.pickup_confirmed and result.collector_id==bot.player_id and result.inventory_delta>=1 and name_at(pos)=="minecraft:air"
        assert any(name==expected for name,*_ in inventory().values())
    async def craft(name,grid,destination,times=1):
        choices=bot.recipes_for(name,grid_size=grid)
        report("recipe-candidates",name=name,ids=[(r.recipe_id,r.net_id) for r in choices])
        assert choices, f"no eligible recipe for {name}"
        recipe=next((r for r in choices if r.results[0].name==name),choices[0])
        response=await bot.craft_recipe_auto(recipe.net_id,destination,times=times,timeout=10)
        report("craft",name=name,recipe=recipe.recipe_id,result=response.result.name,dest=destination,inventory=inventory())
        assert response.result.name=="SUCCESS" and inventory()[destination][0]==name
    async def place(slot,block):
        pos=bot.movement_state.feet_position
        x,z=math.floor(pos[0]),math.floor(pos[2]); y=round(pos[1])
        target=(-3,-60,1) if block=="minecraft:crafting_table" else (x+1,y,z)
        await bot.select_hotbar(slot)
        route=await bot.navigate(BlockPlacementGoal(target),rules=NavigationRules(max_digs=0,max_placements=0),ticks=160,timeout=15)
        report("placement-route",target=target,result=str(route))
        assert route.status=="reached"
        hit,=route.matches
        point=tuple(axis+offset for axis,offset in zip(hit.position,hit.click_pos))
        await bot.look_at_and_wait(point)
        ray=bot.raycast_block(max_distance=5)
        report("placement-ray",target=target,support=hit.position,face=hit.face,click=hit.click_pos,ray=str(ray),feet=bot.movement_state.feet_position)
        assert ray.status=="hit" and ray.position==hit.position and ray.face==hit.face
        result=await bot.place_block(hit.position,face=hit.face,click_pos=hit.click_pos,expected_block_name=block,timeout=10)
        report("place",block=block,target=target,submitted=result.submitted,reason=result.reason,after=name_at(target),
               world_change=str(result.world_change),inventory_change=str(result.inventory_change),inventory=inventory())
        assert name_at(target)==block and result.world_change is not None and result.inventory_change is not None
        return target
    try:
        await bot.join_nethernet(url,timeout=25,chunk_radius=4,timeline=timeline)
        await bot.wait_for_recipes()
        for x,z in {(p[0]//16,p[2]//16) for p in LOGS+STONES}:
            await bot.request_sub_chunk((16*x,-60,16*z))
        cols={(p[0]//16,p[2]//16):range(-4,-3) for p in LOGS+STONES}
        await bot.wait_for_terrain_coverage(cols,timeout=15)
        await bot.walk_forward(ticks=1)
        await asyncio.sleep(2)
        if not resume:
            report("spawn-settle",feet=bot.movement_state.feet_position,on_ground=bot.movement_state.on_ground)
            assert abs(bot.movement_state.feet_position[1]+60)<.05 and bot.can_see_block(LOGS[0]) is True
            report("start",protocol=bot.protocol.number,version=bot.reported_server_version,player=bot.player_id,feet=bot.movement_state.feet_position,
                   inventory=inventory(),log_blocks=[(p,name_at(p)) for p in LOGS],stone_blocks=[(p,name_at(p)) for p in STONES])
            assert not inventory() and len(bot.inventory_slots)==36
            assert all(name_at(p)=="minecraft:oak_log" for p in LOGS)
            assert all(name_at(p)=="minecraft:stone" for p in STONES)
            for pos in LOGS: await collect(pos,"minecraft:oak_log")
            window=await bot.open_inventory_screen(timeout=10)
            await craft("minecraft:oak_planks",2,3,times=3)
            await craft("minecraft:stick",2,4)
            await craft("minecraft:crafting_table",2,5)
            active=bot.open_window
            assert active==window
            assert await bot.close_container(expected_window=active,timeout=8) is active
            if stop_after_table:
                return
        else:
            report("resume", inventory=inventory(), logs=[(p,name_at(p)) for p in LOGS])
            assert all(name_at(p)=="minecraft:air" for p in LOGS)
            assert all(name_at(p)=="minecraft:stone" for p in STONES)
            assert inventory()[3][:2]==("minecraft:oak_planks",6)
            assert inventory()[4][:2]==("minecraft:stick",4)
            assert inventory()[5][:2]==("minecraft:crafting_table",1)
        table=await place(5,"minecraft:crafting_table")
        window=await bot.open_container(table,expected_type="WORKBENCH",timeout=10)
        await craft("minecraft:wooden_pickaxe",3,6)
        active=bot.open_window
        assert active==window
        assert await bot.close_container(expected_window=active,timeout=8) is active
        for pos in STONES: await collect(pos,"minecraft:cobblestone")
        assert sum(count for name,count,_ in inventory().values() if name=="minecraft:cobblestone")>=8
        # Reopen the previously placed table through normal SDK movement/opening.
        result=await bot.navigate(NearGoal(table,radius=2.0),ticks=300)
        report("return-table",result=str(result))
        window=await bot.open_container(table,expected_type="WORKBENCH",timeout=12)
        await craft("minecraft:furnace",3,7)
        active=bot.open_window
        assert active==window
        assert await bot.close_container(expected_window=active,timeout=8) is active
        furnace=await place(7,"minecraft:furnace")
        report("complete",furnace=furnace,inventory=inventory())
    except BaseException as e:
        report("first-failure",type=type(e).__name__,message=str(e))
        raise
    finally:
        report("wire",command_requests=timeline.sent_count("CommandRequestPacket"),
               stack_responses=timeline.received_count("ItemStackResponsePacket"),
               own_pickup_packets=timeline.received_count("TakeItemActorPacket"),
               updates=timeline.received_count("UpdateBlockPacket"))
        await bot.close()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Private NetherNet HTTP address of the prepared local BDS")
    parser.add_argument("--identity-file", type=Path, required=True,
                        help="Local file for a dedicated test identity; do not commit it")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stop-after-table", action="store_true")
    mode.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.identity_file.exists():
        identity = json.loads(args.identity_file.read_text())
    else:
        if args.resume:
            parser.error("--resume requires the original test identity")
        identity = {key: str(uuid4()) for key in ("offline_uuid", "offline_self_signed_id")}
        args.identity_file.write_text(json.dumps(identity))
    asyncio.run(main(args.url, identity, stop_after_table=args.stop_after_table, resume=args.resume))
