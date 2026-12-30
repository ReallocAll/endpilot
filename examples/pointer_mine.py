"""Use a completed tap in an application's perspective viewport to mine a block.

The application supplies normalized tap coordinates, its vertical FOV and
width/height ratio. The displayed view must share the SDK's current input eye
and facing. This is ordinary target selection followed by normal automatic aim;
it does not change the reported device, interaction rules or control mode.
"""


async def mine_tapped_block(bot, x: float, y: float, *, vertical_fov: float, aspect_ratio: float):
    """Return the selection and, if a valid action was attempted, its block update."""
    hit = bot.raycast_mining_screen(x, y, vertical_fov=vertical_fov, aspect_ratio=aspect_ratio)
    if hit.status != "hit" or bot.can_mine_block(hit.position) is not True:
        return hit, None
    # The standard API rechecks the legal mining face and aims before breaking.
    update = await bot.mine_block(hit.position, face=None)
    return hit, update
