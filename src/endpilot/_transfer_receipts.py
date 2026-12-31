"""Collect server evidence for range transfers, including interrupted requests."""

import asyncio
from dataclasses import dataclass, field, replace


@dataclass(frozen=True, slots=True)
class RangeTransferStep:
    """Requested movement and its matching server evidence, when available.

    After a wait times out or is cancelled, a request ID without a verdict
    identifies a request that may still complete. It does not confirm a write.
    """

    source_slot: int
    destination_slot: int
    requested: int
    confirmed: int | None
    request_id: int | None
    verdict: str | None


@dataclass(frozen=True, slots=True)
class RangeTransferResult:
    """Attempted steps through completion or the first terminal outcome."""

    requested: int
    steps: tuple[RangeTransferStep, ...]
    stop_reason: str

    @property
    def confirmed_count(self) -> int:
        """Total quantity established by the matching server verdicts."""
        return sum(step.confirmed for step in self.steps if step.confirmed is not None)

    @property
    def effect_unconfirmed(self) -> bool:
        """A submitted request lacks a verdict or a confirmed success quantity."""
        return any(step.request_id is not None and
                   (step.verdict is None or step.verdict == "SUCCESS" and step.confirmed is None)
                   for step in self.steps)


@dataclass(slots=True)
class _TransferProgress:
    """Build immutable results from the steps attempted by one transfer."""

    requested: int
    steps: list[RangeTransferStep] = field(default_factory=list)

    def add_step(self, source: int, destination: int, amount: int) -> None:
        self.steps.append(RangeTransferStep(source, destination, amount, None, None, None))

    def record_request(self, request_id: int) -> None:
        self.steps[-1] = replace(self.steps[-1], request_id=request_id)

    def record_reply(self, reply, verdict: str, confirmed: int | None = None) -> None:
        self.steps[-1] = replace(
            self.steps[-1], request_id=int(reply.client_request_id.raw_id), verdict=verdict, confirmed=confirmed,
        )

    def result(self, reason: str) -> RangeTransferResult:
        return RangeTransferResult(self.requested, tuple(self.steps), reason)

    def settle(self, step, reply, current, *, exact):
        verdict = reply.result.name
        self.record_reply(reply, verdict, step.confirmed if verdict == "SUCCESS" else 0)
        if current is not None and not current():
            return "window_changed"
        if verdict != "SUCCESS":
            return "rejected"
        if step.confirmed is None or (exact and step.confirmed != step.amount):
            return "unconfirmed"

    def attach_to(self, error: BaseException) -> None:
        error.transfer_progress = self.result("cancelled" if isinstance(error, asyncio.CancelledError) else "unconfirmed")
