"""Session membership outlives actor visibility and dimension changes."""

from dataclasses import replace
from uuid import UUID

from bedrock_protocol import PlayerListPacketType

from .entity_events import _ActorEvents
from .entity_state import PlayerListChange, PlayerListEntry, PlayerMembershipEvent
from .skin import _player_skin_snapshot


def _player_list_color(color) -> int:
    if isinstance(color, int):
        return color
    # The native decoder exposes normalized RGBA in newer bindings. On the
    # wire the old signed packed int was little-endian BGRA (0xAARRGGBB).
    # Round the decoded normalized bytes to undo float32 representation error.
    return int.from_bytes(bytes(round(channel * 255) for channel in (
        color.b, color.g, color.r, color.a,
    )), "little", signed=True)


def player_changes(packet) -> tuple[PlayerListChange, ...]:
    if getattr(packet, "action", None) == PlayerListPacketType.REMOVE:
        return tuple(PlayerListChange("remove", uuid) for uuid in packet.removed_entries)
    return tuple(
        PlayerListChange("remove", entry.uuid) if getattr(entry, "action", None) == PlayerListPacketType.REMOVE
        else _player_added(entry)
        for entry in packet.entries
    )


def _player_added(entry) -> PlayerListChange:
    return PlayerListChange("add", entry.uuid, PlayerListEntry(
        uuid=entry.uuid,
        name=entry.name if isinstance(entry.name, str) else entry.name.primary_name or entry.name.third_party_name,
        entity_id=int(entry.id),
        xuid=entry.xuid or None,
        play_fab_id=getattr(entry, "play_fab_id", None) or None,
        platform_online_id=entry.platform_online_id or None,
        build_platform=int(getattr(entry, "build_platform", getattr(entry.name, "platform", -1))),
        is_teacher=getattr(entry, "is_teacher", False),
        is_host=getattr(entry, "is_host", False),
        is_sub_client=getattr(entry, "is_sub_client", False),
        color=_player_list_color(getattr(entry, "color", 0)),
        skin=_player_skin_snapshot(getattr(entry, "skin", None)),
    ))


def _select(changes, action, uuid):
    return tuple(change for change in changes if (action is None or change.action == action)
                 and (uuid is None or change.uuid == uuid))


class PlayerRoster:
    def __init__(self, require_live):
        self.members: dict[UUID, PlayerListEntry] = {}

        def stream():
            return _ActorEvents(lambda *_: require_live(), None)

        self.updates = stream()
        self.membership = stream()
        self.skins = stream()
        self.changes = stream()

    def end(self, cause):
        for stream in (self.updates, self.membership, self.skins, self.changes):
            stream.end(ConnectionError, "player session is closed", cause)

    def add(self, player, actor):
        previous = self.members.get(player.uuid)
        pending = None
        if actor is not None:
            # An earlier spawn may seed this first listing exactly once.
            pending, actor.unlisted_game_mode = actor.unlisted_game_mode, None
        if previous is not None and previous.entity_id == player.entity_id:
            player = replace(player, game_mode=previous.game_mode)
        elif previous is None and pending is not None and pending[0] == player.entity_id:
            player = replace(player, game_mode=pending[1])
        self.members[player.uuid] = player
        return player

    def applied(self, previous, player, *, removed=False):
        if removed or previous is None:
            event = PlayerMembershipEvent("left" if removed else "joined", player)
            self.membership.publish(event, None, "membership observer failed", kind=player.uuid)
        elif player != previous:
            self.changes.publish(player, None, "player observer failed", kind=player.uuid)

    def mode(self, player, mode, *, startup):
        if player.game_mode != mode:
            updated = self.members[player.uuid] = replace(player, game_mode=mode)
            if not startup:
                self.applied(player, updated)

    def skin(self, packet, *, startup):
        previous = self.members.get(packet.uuid)
        if previous is None:
            return
        skin = _player_skin_snapshot(getattr(packet, "skin", None))
        updated = self.members[packet.uuid] = replace(previous, skin=skin)
        audience = self.changes.audience()
        self.skins.publish(updated, None, "skin observer failed", kind=packet.uuid)
        if not startup and updated != previous:
            self.changes.publish(updated, None, "player observer failed", kind=packet.uuid, audience=audience)

    async def wait_for_update(self, *, action, player_uuid, timeout):
        changes = await self.updates.wait(timeout=timeout, predicate=lambda batch: _select(batch, action, player_uuid))
        return _select(changes, action, player_uuid)

    def subscribe(self, callback, *, action, player_uuid):
        def observe(batch):
            if changes := _select(batch, action, player_uuid):
                callback(changes)

        return self.updates.subscribe(observe)
