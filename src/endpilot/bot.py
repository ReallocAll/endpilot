"""Small player API. Domain handles share a single Client across reconnects."""

from .client import Client
from .navigation import EditPolicy, FootGoal, NavigationResult, NavigationRules
from .skin import Skin


class World:
    def __init__(self, client: Client):
        self.get_block = client.observed_block
        self.observe_blocks = client.observe_blocks
        self.get_block_name = client.observed_block_name
        self.find_block = client.find_block
        self.find_blocks = client.find_blocks
        self.find_vein = client.find_block_vein
        self.raycast = client.raycast_block
        self.request_sub_chunk = client.request_sub_chunk
        self.wait_for_update = client.wait_for_block_update
        self.placement_ray = client.placement_ray
        self.place = client.place_block
        self.collect = client.collect_block
        self.collect_by_count = client.collect_by_count


class Inventory:
    def __init__(self, client: Client):
        self._client = client
        self.count = client.inventory_count
        self.wait_for_count = client.wait_for_inventory_item_count
        self.select_hotbar = client.select_hotbar
        self.select_hotbar_item = client.select_hotbar_item
        self.move = client.move_inventory_item
        self.move_stack = client.move_inventory_stack
        self.drop = client.drop_inventory_item
        self.open_container = client.open_container
        self.close_container = client.close_container
        self.wait_for_container_slots = client.wait_for_container_slots
        self.wait_for_container_item = client.wait_for_container_item
        self.deposit = client.put_into_container
        self.withdraw = client.take_from_container

    @property
    def slots(self):
        return self._client.inventory_slots


class Equipment:
    def __init__(self, client: Client):
        self._client = client
        self.equip_armor = client.equip_armor
        self.equip_offhand = client.equip_offhand
        self.equip_tool = client.equip_harvest_tool

    @property
    def held(self):
        return self._client.held_item

    @property
    def armor(self):
        return self._client.armor_slots


class Entities:
    def __init__(self, client: Client):
        self._client = client
        self.nearest = client.nearest_entity
        self.interact = client.interact_entity
        self.follow = client.follow_entity
        self.collect_drop = client.collect_drop

    @property
    def observed(self):
        return self._client.observed_entities


class Navigation:
    def __init__(self, client: Client):
        self.plan = client.plan_navigation
        self.navigate = client.navigate
        self.approach = client.approach_block
        self.attempt = client.navigation_attempt


class Movement:
    def __init__(self, client: Client):
        self.move_to = client.move_to
        self.move_to_and_wait = client.move_to_and_wait
        self.wait_for_stationary_support = client.wait_for_stationary_support
        self.walk_forward = client.walk_forward
        self.walk_backward = client.walk_backward
        self.look_at = client.look_at
        self.jump = client.jump
        self.stop = client.stop_moving


class Crafting:
    def __init__(self, client: Client):
        self.get_recipe = client.get_recipe
        self.recipes_for = client.recipes_for
        self.plan = client.plan_recipe_delta
        self.craft = client.craft_recipe_auto


class Combat:
    def __init__(self, client: Client):
        self.attack = client.attack_entity
        self.swing = client.swing


class Events:
    def __init__(self, client: Client):
        self.on_chat = client.subscribe_chat
        self.on_block_change = client.subscribe_block_changes
        self.on_inventory_change = client.subscribe_inventory_changes
        self.on_error = client.subscribe_error
        self.wait_for_chat = client.wait_for_chat
        self.wait_for_disconnect = client.wait_for_server_disconnect


async def goto(client: Client, x: int, y: int, z: int, *, timeout: float = 15,
               ticks: int = 160, allow_dig: bool = False, allow_place: bool = False,
               edit_heuristic_weight: float = 1.0, detour_heuristic_weight: float = 3.0,
               edit_policy: EditPolicy = "avoid") -> NavigationResult:
    """Target a feet cell. Terrain edits require explicit permission."""
    if type(allow_dig) is not bool or type(allow_place) is not bool:
        raise TypeError("terrain permissions must be bool")
    rules = NavigationRules(max_digs=None if allow_dig else 0, max_placements=None if allow_place else 0,
                            prefer_feasible_ordinary=not (allow_dig or allow_place),
                            edit_heuristic_weight=edit_heuristic_weight,
                            detour_heuristic_weight=detour_heuristic_weight, edit_policy=edit_policy)
    return await client.navigate(FootGoal((x, y, z)), rules=rules, ticks=ticks, timeout=timeout)


class Bot:
    """One player. Use client for custom transports, plugins and packet access."""

    def __init__(self, name: str = "EndPilot", *, protocol: int | None = None,
                 skin: Skin | None = None, auto_respawn: bool = False,
                 offline_uuid: str | None = None, offline_self_signed_id: str | None = None):
        self._client = client = Client(name, protocol, skin=skin, auto_respawn=auto_respawn,
                                       offline_uuid=offline_uuid, offline_self_signed_id=offline_self_signed_id)
        self.world = World(client)
        self.entities = Entities(client)
        self.inventory = Inventory(client)
        self.equipment = Equipment(client)
        self.navigation = Navigation(client)
        self.movement = Movement(client)
        self.crafting = Crafting(client)
        self.combat = Combat(client)
        self.events = Events(client)
        self.chat = client.send_chat
        self.command = client.send_command
        self.mine = client.mine_block
        self.close = client.close

    @property
    def client(self) -> Client:
        return self._client

    @property
    def position(self):
        return self.client.position

    @property
    def input_position(self):
        return self.client.input_position

    @property
    def feet_position(self):
        return self.client.feet_position

    @property
    def last_server_position(self):
        return self.client.last_server_position

    @property
    def player_id(self):
        return self.client.player_id

    @property
    def health(self):
        return self.client.health

    @property
    def hunger(self):
        return self.client.hunger

    async def join(self, address: str, *, timeout: float = 30, server_key_sha256: str | None = None) -> None:
        """Join and load announced terrain for world queries and navigation."""
        await self.client.join_address(address, timeout=timeout, server_key_sha256=server_key_sha256,
                                       load_announced_terrain=True)

    async def goto(self, x: int, y: int, z: int, *, timeout: float = 15, ticks: int = 160,
                   allow_dig: bool = False, allow_place: bool = False,
                   edit_heuristic_weight: float = 1.0, detour_heuristic_weight: float = 3.0,
                   edit_policy: EditPolicy = "avoid") -> NavigationResult:
        """Inspect status and input_release_unconfirmed before starting another action."""
        return await goto(self.client, x, y, z, timeout=timeout, ticks=ticks,
                          allow_dig=allow_dig, allow_place=allow_place, edit_heuristic_weight=edit_heuristic_weight,
                          detour_heuristic_weight=detour_heuristic_weight, edit_policy=edit_policy)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
