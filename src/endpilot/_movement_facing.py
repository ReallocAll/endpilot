"""Facing within one Movement input owner."""

import asyncio
import math
from collections.abc import Callable

from .simulation import (
    _JUMP_BOOST_PER_LEVEL,
)


from ._movement_types import (
    _finite_rotation, _look_steps, _LookSubmission
)


class Facing:
    @property
    def rotation(self) -> tuple[float, float]:
        """Local pitch and yaw in degrees used to form subsequent input."""
        return self._rotation

    def _finish_look(self, tick: int | None = None) -> None:
        look, self._look_submission = self._look_submission, None
        if look is not None and not look.waiter.done():
            look.waiter.set_result(tick)

    def _set_facing(self, pitch: float, yaw: float) -> None:
        self._finish_look()
        self._rotation = (pitch, yaw)

    def set_rotation(self, pitch: float, yaw: float) -> None:
        if self._owned_dry is not None:
            self._require_input()
        self._set_facing(*_finite_rotation(pitch, yaw))

    async def set_rotation_and_wait(
        self, pitch: float, yaw: float, *, max_step: tuple[float, float] | None = None,
        timeout: float | None = 15,
    ) -> int | None:
        target = _finite_rotation(pitch, yaw)
        return await self._wait_for_facing(lambda: target, max_step, timeout)

    async def look_at(
        self, target: tuple[float, float, float], *, origin: tuple[float, float, float] | None = None,
    ) -> tuple[float, float]:
        """Set the facing direction for subsequent input; return (pitch, yaw)."""
        await self._ensure_input_origin()
        return self._aim_at(target, origin)

    async def look_at_and_wait(
        self, target: tuple[float, float, float], *, timeout: float | None = 15,
        origin: tuple[float, float, float] | None = None,
        max_step: tuple[float, float] | None = None,
    ) -> int | None:
        """Return the submitted input tick, or None if another action superseded the aim."""
        return await self._wait_for_facing(lambda: self._rotation_towards(target, origin), max_step, timeout)

    async def _wait_for_facing(
        self, resolve: Callable[[], tuple[float, float]], max_step: tuple[float, float] | None, timeout: float | None,
    ) -> int | None:
        ticker = self._ticker
        if ticker is None:
            raise RuntimeError("movement has not started")
        limits = _look_steps(max_step)
        async with asyncio.timeout(timeout):
            self._require_input()
            if self._positions.input_origin is None:
                await self.wait_for_position_sync(timeout=None)
            self._require_input()
            target = _finite_rotation(*resolve())
            waiter = asyncio.get_running_loop().create_future()
            look = _LookSubmission(waiter, target, limits)
            if limits is None:
                self._set_facing(*target)
            else:
                start = self._last_submitted_rotation or self._rotation
                if self._sending_rotation is None:
                    look.step(start)
                else:
                    # The next frame will use the in-flight facing only if the send succeeds.
                    try:
                        look.step(self._sending_rotation)
                    except ValueError:
                        look.step(start)
                self._finish_look()
            self._look_submission = look
            try:
                await asyncio.wait((waiter, ticker), return_when=asyncio.FIRST_COMPLETED)
                if waiter.done():
                    return waiter.result()
                if not ticker.cancelled():
                    ticker.result()
                raise ConnectionError("movement input stopped")
            finally:
                if self._look_submission is look:
                    self._look_submission = None
                if waiter.done() and not waiter.cancelled():
                    waiter.exception()  # A precision failure can race with caller cancellation.
                else:
                    waiter.cancel()

    def _aim_at(
        self, target: tuple[float, float, float], origin: tuple[float, float, float] | None = None,
    ) -> tuple[float, float]:
        self.set_rotation(*self._rotation_towards(target, origin))
        return self._rotation

    def _rotation_towards(
        self, target: tuple[float, float, float], origin: tuple[float, float, float] | None,
    ) -> tuple[float, float]:
        x, y, z = self._positions.input_origin if origin is None else origin
        dx, dy, dz = (target[0] - x, target[1] - y, target[2] - z)
        yaw = math.degrees(math.atan2(-dx, dz))
        pitch = math.degrees(-math.atan2(dy, math.hypot(dx, dz)))
        return pitch, yaw

    def _manual_jump_boost(self) -> float:
        if (self._reports.observed_ground is True and self._reports.teleport_pending is None
                and self.observed_feet_position is not None and not self._swimming
                and not self._incompatible_pose() and not self._gliding_or_crawling()
                and self._jump_boost_level is not None):
            level = self._jump_boost_level()
            if level is not None:
                return _JUMP_BOOST_PER_LEVEL * level
        return 0.0
