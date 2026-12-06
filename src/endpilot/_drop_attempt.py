"""Own the motion and input release for one selected-item pickup attempt."""

import asyncio


class _DropAttempt:
    def __init__(self):
        self.release_idle = asyncio.Event()
        self.release_idle.set()
        self.release_wait_started = False
        self._motion: asyncio.Task | None = None

    def start(self, motion, *, changed: asyncio.Event | None = None) -> None:
        self._motion = asyncio.create_task(motion)
        if changed is not None:
            self._motion.add_done_callback(lambda _: changed.set())

    async def check_motion(self) -> None:
        if self._motion is not None and self._motion.done():
            await self._motion

    async def wait_for_receipt[T](self, receipt: asyncio.Task[T]) -> T:
        motion = self._motion
        assert motion is not None
        done, _ = await asyncio.wait((receipt, motion), return_when=asyncio.FIRST_COMPLETED)
        if motion in done:
            await motion
        return await receipt

    async def after_own_receipt(self) -> bool:
        # A Take must not cancel this attempt's release once it has started.
        # Before that point even a passive Take while waiting for motion can finish.
        motion = self._motion
        if motion is None or self.release_idle.is_set():
            return False
        self.release_wait_started = True
        await asyncio.shield(motion)
        return True

    async def close(self, *observers: asyncio.Task) -> None:
        tasks = observers if self._motion is None else (*observers, self._motion)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
