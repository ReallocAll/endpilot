"""Vehicle input claims are tied to observed driver links and entity identity."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass

from .entities import Entities
from .entity_state import EntityLifecycleEvent, EntityState, VehicleLinkChange


@dataclass(slots=True)
class _BoatInput:
    entity_id: int
    runtime_id: int
    directions: tuple[float, float]
    correction_tick: int
    player_pose_anchor: EntityState | None = None


@dataclass(slots=True)
class _HorseInput:
    entity_id: int
    runtime_id: int
    directions: tuple[int, int]
    unsubscribe: Callable[[], None]


class VehicleInput:
    """Ride observation and control subscriptions; Movement still owns input."""

    def __init__(
        self,
        entities: Entities | None,
        actor_flags: Callable[[], object],
        invalidate_player_pose: Callable[[int], None],
    ) -> None:
        self._entities = entities
        self._actor_flags = actor_flags
        self._invalidate_player_pose = invalidate_player_pose
        self._boat_input: _BoatInput | None = None
        self._unsubscribe_boat: Callable[[], None] | None = None
        self._horse_input: _HorseInput | None = None

    @property
    def controls_boat(self) -> bool:
        return self._boat_input is not None

    @property
    def controls_horse(self) -> bool:
        return self._horse_input is not None

    def clear_boat(self, change: VehicleLinkChange | None = None) -> None:
        controls, self._boat_input = self._boat_input, None
        if self._unsubscribe_boat is not None:
            self._unsubscribe_boat()
            self._unsubscribe_boat = None
        if controls is None:
            return
        anchor = controls.player_pose_anchor
        boat = self._entities.get(controls.runtime_id)
        # Vanilla can send the local PLAYER correction just before the NONE link.
        if (
            change is not None
            and change.reason == "link"
            and change.after is None
            and anchor is not None
            and boat is not None
            and boat.entity_id == controls.entity_id
            and (boat.position, boat.boat_rotation)
            == (anchor.position, anchor.boat_rotation)
        ):
            return
        self._invalidate_player_pose(controls.correction_tick)

    def begin_boat(
        self, boat: EntityState, directions: tuple[float, float], correction_tick: int
    ) -> None:
        self._unsubscribe_boat = self._entities.subscribe_vehicle_links(
            self.clear_boat,
            rider_entity_id=self._entities.actors.own_entity_id,
            vehicle_entity_id=None,
        )
        self._boat_input = _BoatInput(
            boat.entity_id, boat.runtime_id, directions, correction_tick
        )

    def set_boat_directions(self, directions: tuple[float, float]) -> None:
        self._boat_input.directions = directions

    @property
    def boat_directions(self) -> tuple[float, float]:
        return self._boat_input.directions

    def neutralize_boat(self) -> None:
        if self._boat_input is not None:
            self.set_boat_directions((0.0, 0.0))

    def observe_boat_correction(self, packet, *, next_input_tick: int) -> None:
        tick = int(packet.tick)
        boat = self.active_boat()
        if (
            boat is not None
            and self._boat_input.correction_tick < tick < next_input_tick
        ):
            self._boat_input.correction_tick = tick
            self._entities._apply_boat_correction(boat, packet)

    def player_correction_current(self, tick: int) -> bool:
        return self._boat_input is None or tick >= self._boat_input.correction_tick

    def observe_player_pose(self, *, unmounted: bool) -> None:
        if self._boat_input is not None:
            boat = self.active_boat()
            if boat is not None:
                self._boat_input.player_pose_anchor = boat if unmounted else None

    def set_horse_directions(self, directions: tuple[int, int]) -> None:
        self._horse_input.directions = directions

    def begin_horse(self, horse: EntityState, directions: tuple[int, int]) -> None:
        with ExitStack() as watches:
            watches.callback(
                self._entities.metadata_events.subscribe(
                    lambda _update: self.horse_directions(),
                    runtime_id=horse.runtime_id,
                )
            )
            watches.callback(
                self._entities.subscribe_vehicle_links(
                    self.clear_horse,
                    rider_entity_id=self._entities.actors.own_entity_id,
                    vehicle_entity_id=None,
                )
            )
            watches.callback(
                self._entities.subscribe_entity_lifecycle(self._on_horse_lifecycle)
            )
            self._horse_input = _HorseInput(
                horse.entity_id, horse.runtime_id, directions, watches.pop_all().close
            )

    def observed_driver_boat(self) -> EntityState | None:
        if self._entities is None:
            return None
        link = self._entities.vehicle()
        if link is None or link.role != "RIDING" or link.vehicle_runtime_id is None:
            return None
        state = self._entities.get(link.vehicle_runtime_id)
        if (
            state is not None
            and state.entity_id == link.vehicle_entity_id
            and state.boat_rotation is not None
        ):
            return state
        return None

    def active_boat(self) -> EntityState | None:
        controls = self._boat_input
        if controls is None:
            return None
        boat = self.observed_driver_boat()
        if boat is None or (boat.entity_id, boat.runtime_id) != (
            controls.entity_id,
            controls.runtime_id,
        ):
            self.clear_boat()
            return None
        return boat

    def observed_driver_horse(self) -> EntityState | None:
        if self._entities is None:
            return None
        link = self._entities.vehicle()
        if link is None or link.role != "RIDING" or link.vehicle_runtime_id is None:
            return None
        horse = self._entities.get(link.vehicle_runtime_id)
        if (
            horse is None
            or horse.entity_id != link.vehicle_entity_id
            or horse.actor_type
            not in ("minecraft:horse", "minecraft:donkey", "minecraft:mule")
        ):
            return None
        metadata = self._entities.actors.observed_entity_metadata(horse.runtime_id)
        flags = None if metadata is None else metadata.get(0)
        if (
            flags is None or flags.type_id != 7
        ):  # The actor's low flag word is a wire int64.
            return None
        bits = flags.value
        b = self._actor_flags()
        required = (1 << b.TAMED) | (1 << b.SADDLED)
        if bits & required == required and not bits & (1 << b.BABY):
            return horse
        return None

    def clear_horse(self, _change: VehicleLinkChange | None = None) -> None:
        controls, self._horse_input = self._horse_input, None
        if controls is not None:
            controls.unsubscribe()

    def horse_directions(self) -> tuple[int, int] | None:
        controls = self._horse_input
        if controls is None:
            return None
        horse = self.observed_driver_horse()
        if horse is None or (horse.entity_id, horse.runtime_id) != (
            controls.entity_id,
            controls.runtime_id,
        ):
            self.clear_horse()
            return None
        return controls.directions

    def _on_horse_lifecycle(self, event: EntityLifecycleEvent) -> None:
        controls = self._horse_input
        if (
            controls is not None
            and event.kind == "left"
            and (event.entity.entity_id, event.entity.runtime_id)
            == (controls.entity_id, controls.runtime_id)
        ):
            self.clear_horse()
