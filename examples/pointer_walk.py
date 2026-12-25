"""Translate a completed application pointer gesture into ordinary walking.

The UI supplies the semantic direction from its own gesture recognition.
Run without a server to see the intent produced by a simulated event sequence.
"""


class ForwardGesture:
    """Recognize one active pointer and emit one intent on successful release."""

    def __init__(self):
        self._active = None
        self._forward = False

    def feed(self, kind: str, pointer_id: int, direction: str | None = None) -> bool:
        """Return True only when this event completes a forward gesture."""
        if kind == "pointerdown":
            if self._active is None:
                self._active = pointer_id
                self._forward = False
        elif self._active == pointer_id:
            if kind == "pointermove":
                self._forward = direction == "forward"
            elif kind in ("pointerup", "pointercancel", "lostpointercapture"):
                completed = kind == "pointerup" and self._forward
                self._active = None
                self._forward = False
                return completed
        return False


async def submit_event(bot, gesture: ForwardGesture, kind: str, pointer_id: int,
                       direction: str | None = None) -> int | None:
    """Submit a bounded walk for a completed gesture; return submitted frames."""
    if gesture.feed(kind, pointer_id, direction):
        return await bot.walk_forward(20)
    return None


if __name__ == "__main__":
    gesture = ForwardGesture()
    for event in (
        ("pointerdown", 1),
        ("pointermove", 1, "forward"),
        ("pointermove", 1, "forward"),
        ("pointerup", 1),
        ("lostpointercapture", 1),
    ):
        if gesture.feed(*event):
            print("forward intent: 20 frames")
