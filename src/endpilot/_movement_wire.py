"""Encode a chosen input frame, independently of prediction and transport."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .navigation import Point

if TYPE_CHECKING:
    from .entity_state import EntityState


@dataclass(frozen=True, slots=True)
class InputKeys:
    strafe: float = 0.
    forward_axis: float = 0.
    scale: float = 1.
    forward: bool = False
    backward: bool = False
    analog: bool = False
    sneaking: bool = False
    sneak_changed: bool = False
    sprinting: bool = False
    sprint_key: bool = False
    changes_sprint: bool = False
    jump_down: bool = False
    jump_edge: bool = False
    starts_jump: bool = False
    was_jumping: bool = False
    swim_change: bool | None = None
    pose_action: str | None = None
    missed_swing: bool = False
    flight_switch: bool | None = None
    flight_vertical: int = 0
    handled_teleport: bool = False
    supplied: bool = False


def encode_player_input(
    b,
    *,
    tick: int,
    rotation: tuple[float, float],
    next_pos: Point,
    delta: Point,
    keys: InputKeys,
    item_use_transaction=None,
    block_actions=(),
    boat: "EntityState | None" = None,
):
    input_data = b.PlayerAuthInputPacket.InputData
    pitch, yaw = rotation
    p_rad, y_rad = math.radians(pitch), math.radians(yaw)
    strafe, direction, scale = keys.strafe, keys.forward_axis, keys.scale
    movement = b.Vec2(x=scale * strafe, y=scale * direction)
    flags = (
        [input_data.UP] if keys.forward else [input_data.DOWN] if keys.backward else []
    )
    side_threshold = 0 if not keys.analog else 0.01
    if scale * strafe > side_threshold:
        flags.append(input_data.LEFT)
    elif scale * strafe < -side_threshold:
        flags.append(input_data.RIGHT)
    if keys.sneaking:
        flags.extend(
            (
                input_data.SNEAKING,
                input_data.SNEAK_DOWN,
                input_data.SNEAK_CURRENT_RAW,
                input_data.WANT_DOWN,
            )
        )
    if keys.sprinting:
        flags.append(input_data.SPRINTING)
    if keys.sprint_key and boat is None:
        flags.append(input_data.SPRINT_DOWN)
    if keys.changes_sprint:
        flags.append(
            input_data.START_SPRINTING if keys.sprinting else input_data.STOP_SPRINTING
        )
    if keys.swim_change is not None:
        flags.append(
            input_data.START_SWIMMING if keys.swim_change else input_data.STOP_SWIMMING
        )
    if keys.jump_down:
        flags.extend(
            (
                input_data.JUMPING,
                input_data.JUMP_CURRENT_RAW,
                input_data.JUMP_DOWN,
            )
        )
        if keys.jump_edge:
            flags.append(input_data.JUMP_PRESSED_RAW)
        if keys.starts_jump:
            flags.append(input_data.START_JUMPING)
        flags.append(input_data.WANT_UP)
    elif keys.was_jumping:
        flags.append(input_data.JUMP_RELEASED_RAW)
    if keys.pose_action is not None:
        flags.append(getattr(input_data, keys.pose_action))
    if keys.sneak_changed:
        flags.extend(
            (
                (input_data.START_SNEAKING, input_data.SNEAK_PRESSED_RAW)
                if keys.sneaking
                else (input_data.STOP_SNEAKING, input_data.SNEAK_RELEASED_RAW)
            )
        )
    if item_use_transaction is not None:
        flags.append(input_data.PERFORM_ITEM_INTERACTION)
    if block_actions:
        flags.append(input_data.PERFORM_BLOCK_ACTIONS)
    if keys.missed_swing:
        flags.append(input_data.MISSED_SWING)
    if keys.flight_switch is not None:
        flags.append(
            input_data.START_FLYING if keys.flight_switch else input_data.STOP_FLYING
        )
    if keys.flight_vertical:
        flags.append(
            input_data.ASCEND if keys.flight_vertical > 0 else input_data.DESCEND
        )
    if keys.handled_teleport:
        flags.append(input_data.HANDLED_TELEPORT)
    if keys.supplied:
        flags.append(input_data.VERTICAL_COLLISION)
    if boat is not None:
        flags.append(input_data.IS_IN_CLIENT_PREDICTED_VEHICLE)
    delta_x, delta_y, delta_z = delta
    version = b.VERSION
    if version < 2168:
        # Legacy codecs represent the bitset as an integer, and only expose
        # fields introduced by their schema version.
        limits = ((766, 65), (748, 58), (729, 53), (685, 49),
                  (662, 48), (649, 46), (622, 45), (618, 44),
                  (594, 42), (575, 39), (567, 38), (428, 37))
        limit = next((bit for since, bit in limits if version >= since), 25)
        raw_only = {input_data.JUMP_RELEASED_RAW, input_data.JUMP_PRESSED_RAW,
                    input_data.JUMP_CURRENT_RAW, input_data.SNEAK_RELEASED_RAW,
                    input_data.SNEAK_PRESSED_RAW, input_data.SNEAK_CURRENT_RAW,
                    input_data.VERTICAL_COLLISION, input_data.HANDLED_TELEPORT}
        unsupported = [flag for flag in flags if int(flag) >= limit and flag not in raw_only]
        if unsupported:
            raise ValueError(f"input flags unavailable in protocol {version}: {unsupported}")
        flags = sum(1 << int(flag) for flag in set(flags) if int(flag) < limit)
    packet_fields = dict(
        rot=b.Vec2(x=pitch, y=yaw),
        pos=b.Vec3(x=next_pos[0], y=next_pos[1], z=next_pos[2]),
        move=movement,
        y_head_rot=yaw,
        input_data=flags,
        input_mode=b.InputMode.TOUCH,
        play_mode=b.ClientPlayMode.NORMAL,
        client_tick=tick,
        pos_delta=b.Vec3(x=delta_x, y=delta_y, z=delta_z),
        item_use_transaction=item_use_transaction,
        item_stack_request=None,
        player_block_actions=[
            b.PlayerBlockActionData(
                player_action_type=getattr(b.PlayerActionType, action),
                pos=b.BlockPos(x=pos[0], y=pos[1], z=pos[2]),
                facing=face,
            )
            for action, pos, face in block_actions
        ]
        or None,
    )
    if version < 2168:
        packet_fields = {k: v for k, v in packet_fields.items() if v is not None}
    if version < 419:
        del packet_fields["client_tick"], packet_fields["pos_delta"]
    if version >= 527:
        packet_fields["new_interaction_model"] = b.NewInteractionModel.TOUCH
    if version >= 748:
        packet_fields["interact_rotation"] = b.Vec2(x=pitch, y=yaw)
        packet_fields["camera_orientation"] = b.Vec3(
            x=-math.sin(y_rad) * math.cos(p_rad),
            y=-math.sin(p_rad),
            z=math.cos(y_rad) * math.cos(p_rad),
        )
    if version >= 575:
        packet_fields["analog_move_vector"] = movement
    if version >= 766:
        packet_fields["raw_move_vector"] = movement
    if version >= 649 and boat is not None:
        packet_fields["client_predicted_vehicle"] = boat.entity_id
        if version >= 662:
            packet_fields["vehicle_rot"] = b.Vec2(x=boat.boat_rotation[0], y=boat.boat_rotation[1])
    elif version >= 2168:
        packet_fields["vehicle_rot"] = None
        packet_fields["client_predicted_vehicle"] = None
    packet = b.PlayerAuthInputPacket(**packet_fields)
    return packet, movement


@dataclass(slots=True)
class InputReceipt:
    """Actual transport boundary evidence, also available when the await fails."""

    tick: int | None = None
    pose: tuple[int, int | None] | None = None
    confirmed: bool = False

    def current(self, reports) -> bool:
        return self.pose == (reports.pose_generation, reports.teleport_pending)

    def mark(self, tick, pose, displaced, submission):
        """Publish only after the final guard, before transport can suspend."""
        self.tick, self.pose = tick, pose
        if submission is not None:
            submission.account(tick, displaced)

    def complete(self, submission):
        if self.tick is not None and not self.confirmed:
            self.confirmed = True
            if submission is not None:
                submission.confirm(self.tick)


@dataclass(frozen=True, slots=True)
class InputSubmission:
    """Separate a synchronous edge check from accounting at actual link entry."""

    check: Callable[[int], None] | None
    account: Callable[[int, bool], None]
    confirm: Callable[[int], None]
    receipt: InputReceipt | None = None
