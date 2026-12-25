# EndPilot

EndPilot is a Python SDK for running headless Minecraft Bedrock players. Use
`Bot` to join servers over NetherNet or RakNet, observe world and player state,
and perform player actions from an async Python script. The SDK defaults to
Bedrock protocol 2225. Select protocol 2259 explicitly for a server
using that protocol; the native codec and gameplay coverage are versioned.

## Try it offline

From the checkout root, use standard CPython 3.12 or later on a supported
platform. Install the SDK and run the codec example with the same Python
environment. The example needs no server or transport extra.

```sh
python -m pip install --only-binary=bedrock-protocol -e .
python examples/network_settings.py
```

Expected output

```text
RequestNetworkSettingsPacket 2225 06c101000008b1
```

If you installed an EndPilot wheel, run the same example with that Python
environment from the corresponding source checkout or unpacked source
distribution. Select the matching tag or commit in the public repository.
[Public repository](https://github.com/ReallocAll/endpilot) · [Example index](examples/README.md)

## Install

Set up Python and install the codec and any extras for your transport or client.
[Installation guide](docs/getting-started/install.md)

## Run your first bot

Join a local server from the CLI or Python, or launch EndPilot as a stdio MCP
server. [Join a Bedrock server](docs/tutorials/login.md) · [Start MCP](docs/getting-started/mcp.md)

## Tutorials

- [Connect to a server and sign in to Xbox](docs/tutorials/login.md)
- [Use and change a custom skin](docs/tutorials/skins.md)
- [Navigate to a furnace and read its output slot](docs/tutorials/navigation.md)
- [Transfer items and verify the chest contents](docs/tutorials/containers.md)

## Reference

- [Sessions and resource packs](docs/reference/session.md)
- [Players and entities](docs/reference/players.md)
- [Chat, display, and forms](docs/reference/display.md)
- [World and terrain](docs/reference/world.md)
- [Navigation](docs/reference/navigation.md)
- [Mining and gathering](docs/reference/gathering.md)
- [Inventory and items](docs/reference/items.md)
- [Testing and packet inspection](docs/reference/testing.md)
- [Bedrock data tables](docs/reference/block-data.md)

[Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE)
