# EndPilot documentation

Start with [Bot and its domain handles](reference/bot.md). Detailed reference examples use the full `Client`.

## Getting started

1. [Install EndPilot](getting-started/install.md) and check your Python environment.
2. [Run your first bot](../README.md#quick-start) on a private local server.
3. [Connect to your server](tutorials/login.md) using its address and authentication settings.

To control a bot from an MCP client, [start the stdio server](getting-started/mcp.md).
For runnable scripts, browse the [example index](../examples/README.md).

## Tutorials

| Goal | What you will verify |
| --- | --- |
| [Use a custom skin](tutorials/skins.md) | Load a PNG or skin pack and change skins during a session. |
| [Navigate to a furnace](tutorials/navigation.md) | Plan a route around an obstacle and read the output slot. |
| [Transfer items](tutorials/containers.md) | Move items between inventory and a chest and check the contents. |

## Reference

| Topic | Look up |
| --- | --- |
| [Version coverage](reference/compatibility.md) | Protocols, tested actions and known limits |
| [Sessions](reference/session.md) | Protocol selection, joining, resource packs and disconnects |
| [Players and entities](reference/players.md) | Movement, observations and entity tracking |
| [Chat and display](reference/display.md) | Messages, titles and forms |
| [World](reference/world.md) | Chunks, block state and terrain |
| [Navigation](reference/navigation.md) | Goals, routes and movement results |
| [Gathering](reference/gathering.md) | Mining, drops and pickup evidence |
| [Items](reference/items.md) | Inventory, equipment, containers and recipes |
| [Block data](reference/block-data.md) | Versioned Bedrock tables |
| [Testing](reference/testing.md) | Packet inspection and test utilities |

[Contribute to EndPilot](../CONTRIBUTING.md) · [Architecture](../ARCHITECTURE.md)
