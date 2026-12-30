"""Jump once while walking diagonally backward-left or backward-right through EndPilot."""

import asyncio
import sys

from endpilot import Client


async def run(url: str, direction: str) -> None:
    bot = Client("Knight")
    try:
        if url.startswith("raknet://"):
            host, sep, port = url.removeprefix("raknet://").rpartition(":")
            if not sep:
                host, port = port, "19132"
            await bot.join_raknet(host, int(port))
        else:
            await bot.join_nethernet(url)
        print("spawned Knight", flush=True)
        await bot.wait_for_position_sync()
        # Set up solid, level ground around the bot before starting.
        await asyncio.to_thread(sys.stdin.readline)
        print(f"jump_backward_{direction}_started", flush=True)
        action = bot.jump_backward_left if direction == "left" else bot.jump_backward_right
        print(f"jump_backward_{direction}_ticks={await action(18)}", flush=True)
        await asyncio.sleep(0.4)
        print("jump_finished", flush=True)
        await asyncio.to_thread(sys.stdin.readline)
    finally:
        await bot.close()
    print("disconnected Knight", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[2] not in ("left", "right"):
        raise SystemExit(
            "usage: python examples/jump_backward_diagonal.py "
            "<nethernet-url|raknet://host:port> <left|right>"
        )
    asyncio.run(run(sys.argv[1], sys.argv[2]))
