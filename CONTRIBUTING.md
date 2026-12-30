# Contributing

Use the same Python environment for the editable install and all tests. Install
the transport and MCP extras used in CI from the checkout root.
[Installation guide](docs/getting-started/install.md)

```sh
python -m pip install --only-binary=bedrock-protocol -e ".[nethernet,raknet,mcp]"
```

On Windows, use the NetherNet pins from the installation guide.

Run the small offline suite from the checkout. Its transport smoke tests connect
only to localhost. Keep tests that detect meaningful user-facing failures; test
gameplay changes against a compatible server separately.

```sh
python -m unittest discover -s tests -v
```

For a first packet change, follow the [offline example](examples/network_settings.py) into [protocol.py](src/endpilot/protocol.py).

In your PR, describe what the user can do and how you checked it. For server behavior, include the BDS version, transport and observed result.
