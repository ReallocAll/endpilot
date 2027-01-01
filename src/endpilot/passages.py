"""Observed vanilla doors and fence gates that navigation may operate."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .block_raycast import _block_interaction_probe
from .blocks import _ORDINARY_MINING_REACH
from .block_view import _WOOD_DOOR_OUTLINE_NAMES, vanilla_block_state_from_properties

if TYPE_CHECKING:
    from .navigation import NavigationPassage


class _PassageClickUnavailable(RuntimeError):
    pass


def _observed_empty_passage_hand(inventory, *, selection=None) -> bool:
    """Prove the selected hand empty without selecting or sending anything.

    Inventory owns the current observed-slot proof (equipment agreement
    and pending requests). With a default selection, every possible hotbar
    slot must be known empty. An optional selection stamp binds a later check
    to the original slot revision.
    """
    if (inventory._selection_writes or (selection is not None
            and (inventory.selected_slot, inventory.selection_revision) != selection)):
        return False
    slots = range(9) if inventory.held_item.selection_source == "default" else (inventory.selected_slot,)
    return all((item := inventory._confirmed_action_slot(slot)) is not None
               and item.id == 0 and item.stack_size == 0 for slot in slots)


def _fence_gate(name):
    return name.startswith("minecraft:") and (name == "minecraft:fence_gate" or name.endswith("_fence_gate"))


def _direct_passage_target(blocks, position):
    observed = blocks.observed_block_state(position)
    if observed is not None:
        if observed.name in _WOOD_DOOR_OUTLINE_NAMES:
            x, y, z = position
            return (x, y - int(observed.properties["upper_block_bit"]), z), 2
        if _fence_gate(observed.name):
            return position, 1
    return None


@dataclass(frozen=True, slots=True)
class _PassageState:
    name: str
    parts: tuple[int, ...]
    facing: str
    opened: bool
    toggled_id: int
    reversed_open_id: int | None = None
    toggled_upper_id: int | None = None

    @property
    def travel_axis(self) -> int:
        east_west = self.facing in ("east", "west")
        if len(self.parts) == 1:
            return 0 if east_west else 2
        return 2 if east_west else 0

    def matches_toggle(self, other):
        upper = self.parts[1:] if self.toggled_upper_id is None else (self.toggled_upper_id,)
        return (other is not None and other.name == self.name and other.parts[1:] == upper
                and other.parts[0] in (self.toggled_id, self.reversed_open_id))

    def same_passage(self, other):
        return other is not None and (self == other or self.matches_toggle(other) or other.matches_toggle(self))


def _read_passage(blocks, position, *, direct=False) -> _PassageState | None:
    if blocks._custom_blocks or not (blocks._protocol == 2225 or direct and blocks._protocol == 2259):
        return None
    lower = blocks.observed_block_state(position)
    if lower is None or lower.runtime_id is None:
        return None
    properties = lower.properties
    name = lower.name
    if blocks._protocol == 2259 and name != "minecraft:wooden_door":
        return None
    toggled_upper = None
    parts = (lower.runtime_id,)
    extra = blocks.observed_block(position, layer=1)
    if extra is None or extra.is_air is not True:
        return None
    if name in _WOOD_DOOR_OUTLINE_NAMES:
        if properties["upper_block_bit"]:
            return None
        x, y, z = position
        upper_position = (x, y + 1, z)
        upper = blocks.observed_block_state(upper_position)
        if (upper is None or upper.runtime_id is None or upper.name != name
                or not upper.properties["upper_block_bit"]
                or blocks._paired_wood_door_box(position, name, lower.runtime_id, require_dry=True, selection=direct) is None):
            return None
        parts += (upper.runtime_id,)
        if blocks._protocol == 2259:
            toggled_upper = vanilla_block_state_from_properties(
                name, {**upper.properties, "open_bit": not upper.properties["open_bit"]},
                hashed=blocks.hashed_runtime_ids, protocol=blocks._protocol)
            if toggled_upper is None:
                return None
    elif not _fence_gate(name):
        return None
    opened = bool(properties["open_bit"])
    facing = properties["minecraft:cardinal_direction"]
    updated = {**properties, "open_bit": not opened}
    toggled = vanilla_block_state_from_properties(name, updated, hashed=blocks.hashed_runtime_ids, protocol=blocks._protocol)
    if toggled is None:
        return None
    reversed_open = None
    if len(parts) == 1 and not opened:
        # Stock gates can open away from the player and keep that direction when closed.
        opposite = {"east": "west", "west": "east", "north": "south", "south": "north"}
        updated["minecraft:cardinal_direction"] = opposite[facing]
        reversed_open = vanilla_block_state_from_properties(name, updated, hashed=blocks.hashed_runtime_ids)
    return _PassageState(name, parts, facing, opened, toggled.runtime_id,
                         None if reversed_open is None else reversed_open.runtime_id,
                         None if toggled_upper is None else toggled_upper.runtime_id)


def _passage_hit(blocks, position, state: _PassageState, eye, *, include_unknown=False):
    x, y, z = position
    unknown = None
    reach = blocks.ordinary_block_use_selection_range if blocks._survival_touch else _ORDINARY_MINING_REACH
    for dy in reversed(range(len(state.parts))):
        cell = (x, y + dy, z)
        if not blocks._use_position_in_range(eye, cell):
            continue
        probe = _block_interaction_probe(cell, dimension_id=blocks.dimension_id,
                                         max_distance=reach,
                                         outline_at=blocks._public_raycast_outline_at)
        hit = probe(eye)
        if hit.status == "hit":
            return hit
        if include_unknown and hit.status == "unknown":
            unknown = hit
    return unknown


class _PassageObservation:
    """Observe complete click receipts and retain the order of later changes."""

    def __init__(self, blocks, position, parts: int, permission=None, *, pressure_plates=()):
        self.blocks = blocks
        self.position = position
        self.dimension = blocks.dimension_id
        x, y, z = position
        self.cells = frozenset((x, y + dy, z) for dy in range(parts))
        self.pressure_plates = frozenset(pressure_plates)
        self._last_pressure_change = None
        self.sections = frozenset((px >> 4, level >> 4, pz >> 4)
                                  for px, level, pz in self.cells | self.pressure_plates)
        self.revision = 0
        self.receipt = None
        self.before = None
        self.submitted = False
        self._armed_revision = 0
        self._observed_opening = None
        self.permission = permission
        self._allowed = None if permission is None else permission()
        self._game_type = blocks._player_game_type
        b = blocks.packets.protocol.binding
        self._publication = b.packet_id("NetworkChunkPublisherUpdatePacket")
        self._end_packets = (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID)
        self._abilities_packet = b.packet_id("UpdateAbilitiesPacket")
        self._game_type_packets = (b.SetPlayerGameTypePacket.ID, b.packet_id("UpdatePlayerGameTypePacket"))
        self._terrain_packets = (b.UpdateBlockPacket.ID, b.packet_id("UpdateSubChunkBlocksPacket"),
                                 b.packet_id("SubChunkPacket"), b.packet_id("LevelChunkPacket"), self._publication)
        keys = tuple((self.dimension, cell) for cell in self.cells)
        claims = blocks._passage_clicks
        if any(key in claims for key in keys):
            raise _PassageClickUnavailable("this passage already has an unresolved click")
        for key in keys:
            claims[key] = self
        self._cleanup = ExitStack()
        with ExitStack() as cleanup:
            cleanup.callback(self._unclaim, keys)
            cleanup.callback(blocks.subscribe_block_changes(self._change, dimension_id=self.dimension))
            cleanup.callback(blocks._subscribe_section_replacements(self._replace))
            cleanup.callback(blocks.packets.subscribe_raw(self._observe))
            cleanup.callback(blocks.packets.subscribe_reader_end(lambda _: self._invalidate()))
            self._cleanup = cleanup.pop_all()

    def _unclaim(self, keys):
        for key in keys:
            if self.blocks._passage_clicks.get(key) is self:
                del self.blocks._passage_clicks[key]

    def release(self):
        if self.submitted and self.receipt is not None and not self.receipt.done():
            self.receipt.add_done_callback(lambda _: self._cleanup.close())
        else:
            self._cleanup.close()

    def current(self):
        return _read_passage(self.blocks, self.position, direct=True) if self.blocks.dimension_id == self.dimension else None

    def opening_still_known(self):
        if self._observed_opening is None:
            return False
        current = self.current()
        return any(state.same_passage(current) for state in self._observed_opening)

    def _change(self, change):
        if change.after.position in self.pressure_plates:
            self._last_pressure_change = change, self.revision
            plate = self.blocks._wood_pressure_plate(change.after.position)
            previous = None if change.before is None else self.blocks._vanilla_state(change.before.runtime_id)
            self._invalidate(passage_known=change.after.layer == 0 and plate is not None
                             and previous is not None and previous.name == plate.name)
        elif change.after.position in self.cells:
            self.revision += 1
            if not self.opening_still_known():
                self._observed_opening = None

    def pressure_changed_from(self, change, revision):
        previous = self._last_pressure_change
        return previous is not None and previous[0] is change and previous[1] == revision

    def _replace(self, dimension, section):
        if dimension == self.dimension and section in self.sections:
            self._invalidate()

    def _invalidate(self, *, passage_known=False):
        self.revision += 1
        if not passage_known:
            self._observed_opening = None
        if self.receipt is not None and not self.receipt.done():
            self.receipt.set_result(None)

    def _observe(self, raw):
        if raw.packet_id in self._end_packets:
            self._invalidate()
        if raw.packet_id == self._abilities_packet and self.permission is not None:
            allowed = self.permission()
            if (self._allowed is not None and allowed != self._allowed) or allowed is False:
                self._invalidate()
            self._allowed = allowed
        if raw.packet_id in self._game_type_packets and self.blocks._player_game_type != self._game_type:
            self._invalidate()
        if raw.packet_id not in self._terrain_packets:
            return
        if raw.packet_id == self._publication and not self.blocks._column_is_published(
                self.position[0] >> 4, self.position[2] >> 4):
            self._invalidate()
        if self.receipt is None or self.receipt.done() or not self.submitted:
            return
        state = self.current()
        if state is not None and state != self.before and (self.before is not None or self.revision != self._armed_revision):
            if self.before is not None and self.before.matches_toggle(state):
                self._observed_opening = self.before, state
            self.receipt.set_result((state, self.revision))
        elif (state is None and self.revision != self._armed_revision
              and self.blocks.observed_block_state(self.position) is not None
              and _direct_passage_target(self.blocks, self.position) is None):
            self.receipt.set_result(None)

    def arm(self, before):
        self.before = before
        self.receipt = asyncio.get_running_loop().create_future()
        self.submitted = False
        self._armed_revision = self.revision
        self._observed_opening = (before,) if before is not None else None

    def disarm(self):
        self.receipt.cancel()
        self.receipt = None
        self.before = None


@dataclass(slots=True)
class _PassageProgress:
    """Monotonic crossing evidence, separate from opening or restoration.

    Movement supplies the actual footprint and directional clearance checks.
    A successful transition to passed is reported once by the current owner.
    """

    entered: bool = False
    passed: bool = False

    def observe(self, *, entered: bool, cleared: bool) -> bool:
        self.entered |= entered
        if self.entered and cleared and not self.passed:
            self.passed = True
            return True
        return False

    def inherit(self, other: "_PassageProgress") -> None:
        self.entered |= other.entered
        self.passed |= other.passed


@dataclass(slots=True)
class _OpenedPassage:
    """The opening receipt retained by a click owner until restoration or transfer."""

    action: "NavigationPassage"
    observation: _PassageObservation
    original: _PassageState
    opened: _PassageState
    revision: int
    progress: _PassageProgress = field(default_factory=_PassageProgress)
    restoring: bool = False

    def unchanged(self) -> bool:
        return self.observation.revision == self.revision and self.observation.current() == self.opened


class _PressurePassageObservation:
    """Record a plate cycle from the first submitted supporting footprint."""

    def __init__(self, blocks, action, plate, door, generation, actor_present, plate_contact, *,
                 click=None, transfer_click=None):
        self.blocks = blocks
        self.generation = generation
        self.actor_present = actor_present
        self.plate_contact = plate_contact
        self.proposal = None
        self.pending_click = click
        self.transfer_click = transfer_click
        self.action = action
        self.plate = plate
        self.original = door if click is None else click.original
        self.opened = door if door.opened else None
        self.open_notice = False
        self.pressed = self.released = False
        self.external = bool(plate.properties["redstone_signal"])
        self.unsafe = False
        self.progress = _PassageProgress()
        if click is not None:
            # Independent until the pressure receipt genuinely transfers ownership.
            self.progress.inherit(click.progress)
        self.reports_reset = not door.opened or click is not None
        self.current = door
        self.dimension = blocks.dimension_id
        self.cells = (plate.position, action.position, (action.position[0], action.position[1] + 1, action.position[2]))
        self.sections = {tuple(value >> 4 for value in cell) for cell in self.cells}
        with ExitStack() as cleanup:
            if click is None:
                claim = _PassageObservation(blocks, action.position, 2)
                cleanup.callback(claim.release)
            cleanup.callback(blocks.subscribe_block_changes(self._change, dimension_id=self.dimension))
            cleanup.callback(blocks._subscribe_section_replacements(self._replace))
            self._cleanup = cleanup.pop_all()

    def close(self):
        self._cleanup.close()

    def _replace(self, dimension, section):
        if dimension == self.dimension and section in self.sections:
            self.external = self.unsafe = True

    def observe_actors(self):
        actor = self.actor_present()
        self.external |= actor is not None
        self.unsafe |= actor == "actor"

    def usable_opening(self):
        return (not self.unsafe and self.current.opened and (self.external or self.current == self.opened)
                and _read_passage(self.blocks, self.action.position) == self.current)

    def _change(self, change):
        if change.after.position not in self.cells:
            return
        self.observe_actors()
        plate = self.blocks._wood_pressure_plate(self.plate.position)
        door = _read_passage(self.blocks, self.action.position)
        if plate is None or plate.name != self.plate.name or not self.original.same_passage(door):
            self.external = self.unsafe = True
            return
        if change.after.position == self.plate.position:
            on = bool(plate.properties["redstone_signal"])
            if on:
                if self.released or not self.plate_contact(self):
                    self.external = True
                if self.pending_click is not None and not self.external:
                    click = self.pending_click
                    if (change.after.layer != 0 or door != click.opened
                            or not self.transfer_click(click, change)):
                        self.external = True
                    else:
                        self.progress.inherit(click.progress)
                        self.pending_click = None
                        self._cleanup.callback(click.observation.release)
                self.pressed = True
            elif self.pressed:
                self.released = True
        if door == self.current:
            return
        if door.opened and self.opened is None and self.pressed and self.original.matches_toggle(door):
            self.opened = door
        elif door != self.original or not self.released or self.opened is None:
            self.external = True
        self.current = door

    def reset(self):
        return (self.blocks.dimension_id == self.dimension and not self.external and self.released
                and self.current == self.original and _read_passage(self.blocks, self.action.position) == self.original
                and self.blocks._wood_pressure_plate(self.plate.position) == self.plate)
