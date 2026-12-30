"""Inspect a player and optionally walk to a feet cell on a private server."""
import argparse
import asyncio

from endpilot import Bot


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address")
    parser.add_argument("--goto", type=int, nargs=3, metavar=("X", "Y", "Z"))
    parser.add_argument("--protocol", type=int, help="pin a known server protocol instead of discovery")
    args = parser.parse_args()
    async with Bot("Knight", protocol=args.protocol) as bot:
        await bot.join(args.address)
        print("Joined protocol", bot.client.protocol.number, "build", bot.client.reported_server_version)
        print("Spawned", bot.player_id, bot.position)
        print("Observed slots", len(bot.inventory.slots))
        if args.goto:
            result = await bot.goto(*args.goto)
            print(result.status, result.reason, "release uncertain", result.input_release_unconfirmed)
            return int(result.status != "reached" or result.input_release_unconfirmed)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
