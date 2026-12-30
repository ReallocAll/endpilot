"""Player Status for the joined player."""

import asyncio
from collections.abc import Callable
from typing import Literal


from .entity_state import EntityState
from .player_state import (
    DeathEvent, ExperienceBalance, GlideBoostEvent, PlayerAbilities, PlayerEffect, PlayerVitals,
    _experience_balance,
)


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class PlayerStatus:
    @property
    def vitals(self) -> PlayerVitals:
        """Return server-reported health, food, air and experience bar values."""
        return joined(self._live.player_state).vitals()

    @property
    def experience_balance(self) -> ExperienceBalance | None:
        """Derive the current protocol 2225 experience balance from observed vitals."""
        player_state, state = self._live.player_state, self._session_end_state
        if (self.protocol.number != 2225 or player_state is None or (state is not None and state.result is not None)
                or player_state.packets._reader_end_result()[0]):
            return None
        return _experience_balance(player_state.vitals())

    @_scope_subscription
    def subscribe_experience(self, callback: Callable[[PlayerVitals], None]) -> Callable[[], None]:
        """Observe each future local experience attributes packet in the joined session.

        The synchronous callback receives vitals after the entire packet is
        applied, including repeated reports. The returned function unsubscribes.
        """
        player_state = self._live.player_state
        state = self._get_session_end_state()
        joined(player_state, state)
        if state.result is not None:
            raise ConnectionError("experience subscription stream is closed")
        return player_state.subscribe_experience(callback)

    async def wait_for_vitals_update(self, *, timeout: float = 15) -> PlayerVitals:
        """Wait for the next change in local-player vitals."""
        return await joined(self._live.player_state).wait_for_vitals_update(timeout)

    @property
    def abilities(self) -> PlayerAbilities:
        """Latest ability snapshot reported by the server for this player."""
        return joined(self._live.player_state).abilities

    async def wait_for_abilities(self, *, timeout: float = 15) -> PlayerAbilities:
        """Wait for the next server ability packet addressed to this player."""
        return await joined(self._live.player_state).wait_for_abilities(timeout)

    @property
    def estimated_glide_boost_ticks_remaining(self) -> int | None:
        """Estimate the latest local glide boost in executed client ticks (protocol 2225)."""
        state = self._live.player_state
        return None if state is None else state.estimated_glide_boost_ticks_remaining

    async def wait_for_glide_boost(self, *, timeout: float | None = 15) -> GlideBoostEvent:
        """Wait for the next glide boost reported by the server for this player."""
        return await joined(self._live.player_state).wait_for_glide_boost(timeout)

    @_scope_subscription
    def subscribe_attached_fireworks(self, callback: Callable[[EntityState], None]) -> Callable[[], None]:
        """Observe future sightings of fireworks attached to this player."""
        return joined(self._live.entities).attached_firework_events.subscribe(callback)

    async def wait_for_attached_firework(self, *, timeout: float | None = 15) -> EntityState:
        """Wait for the next visible firework sighting attached to this player."""
        return await joined(self._live.entities).attached_firework_events.wait(timeout=timeout)

    @property
    def status_effects(self) -> tuple[PlayerEffect, ...]:
        """Return the observed active effects and their last announced durations."""
        return joined(self._live.player_state).status_effects()

    async def wait_for_status_effects_update(self, *, timeout: float = 15) -> tuple[PlayerEffect, ...]:
        """Wait for the next change in local-player status effects."""
        return await joined(self._live.player_state).wait_for_status_effects_update(timeout)

    async def wait_for_hunger_update(self, timeout: float = 15) -> float:
        return await joined(self._live.player_state).wait_for_hunger_update(timeout)

    @_scope_subscription
    def subscribe_spawns(self, callback: Callable[[Literal["initial", "respawn"]], None]) -> Callable[[], None]:
        """Observe future local spawns synchronously, including across joins on this Client.

        Register before joining to receive "initial" after the session is ready.
        "respawn" follows the server's first spawn-alive event after a local death.
        The returned function removes this individual registration.
        """
        observers = self._spawn_observers
        token = object()
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)

        return unsubscribe

    def _publish_spawn(self, kind: Literal["initial", "respawn"]) -> None:
        for callback in tuple(self._spawn_observers.values()):
            try:
                callback(kind)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "spawn observer failed", "exception": error, "callback": callback,
                })

    async def respawn(self, *, timeout: float = 15) -> tuple[float, float, float]:
        """Request respawn and acknowledge the server-provided spawn position."""
        return await joined(self._live.player_state).respawn(timeout=timeout)

    @property
    def is_dead(self) -> bool:
        """Whether the server has reported zero or lower health for this player."""
        return joined(self._live.player_state).is_dead

    async def wait_for_death(self, *, timeout: float = 15) -> DeathEvent:
        """Wait for the next death message sent directly to this player."""
        return await joined(self._live.player_state).wait_for_death(timeout)

    async def wait_for_respawn(self, *, timeout: float = 15) -> tuple[float, float, float]:
        """Wait for the next server-reported respawn position after a death."""
        return await joined(self._live.player_state).wait_for_respawn(timeout)

    async def submit_respawn(self, *, timeout: float = 15) -> None:
        """Submit the Respawn input and leave acknowledgment to the session."""
        await joined(self._live.player_state).submit_respawn(timeout=timeout)
