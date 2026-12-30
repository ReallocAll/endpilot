# EndPilot

Build headless Minecraft Bedrock players in Python. A bot can join a server,
observe players and terrain, move, mine, craft and manage inventory.
Use Python for bots and automated tests, or inspect a session interactively
with a trusted MCP client. Your application chooses goals and recovery rules.

[Documentation](docs/README.md) · [Examples](examples/README.md) · [Contributing](CONTRIBUTING.md)

## Quick start

Use standard CPython 3.12+ on x86-64 Windows or Linux (glibc 2.27+).
On Windows, we recommend CPython 3.15.2 for NetherNet.
[Set up a virtual environment](docs/getting-started/install.md).

### Install

Until the first PyPI release, install the complete SDK from GitHub.

```sh
python -m pip install https://github.com/ReallocAll/endpilot/archive/refs/heads/main.zip
```

### Join a server

For a private local server running Bedrock 1.26.7x (protocol 2259) with
`online-mode=false`, run this command. Keep offline servers off public networks.

```sh
python -m endpilot join 127.0.0.1:19132 --hold 10
```

EndPilot reads the server's protocol each time you join. If the server
hides its version, offline negotiation starts at 2259. To skip discovery
for a known server, use `--protocol 2225` or pass `protocol=2225` to
`Bot` or `Client`. [Check version coverage](docs/reference/compatibility.md).

Look for `Joined.` in the terminal and `EndPilot` in the player list.
After ten seconds the client prints `Disconnected.` and exits.
If your server requires an account, [sign in with Xbox](docs/tutorials/login.md#sign-in-to-xbox-with-the-cli).

### Write your first bot

Save this as `first_bot.py` and run `python first_bot.py` against the same server.
The bot prints its runtime ID after spawning and leaves after ten seconds.

```python
import asyncio

from endpilot import Bot


async def main():
    async with Bot("Knight") as bot:
        await bot.join("127.0.0.1:19132")
        print(f"Spawned with runtime ID {bot.player_id}")
        await asyncio.sleep(10)


asyncio.run(main())
```

Use [Bot](docs/reference/bot.md) for common actions. Its `bot.client` provides
the full `Client` API for plugins, protocol extensions and detailed receipts.

## Next steps

- [Choose a server address or sign in](docs/tutorials/login.md)
- [Connect an MCP client](docs/getting-started/mcp.md)
- [Change a player's skin](docs/tutorials/skins.md)
- [Navigate to a furnace](docs/tutorials/navigation.md)
- [Transfer items into a chest](docs/tutorials/containers.md)

[License](LICENSE) · [NetherNet license](LICENSE.nethernet)
