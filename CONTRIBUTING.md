# Contributing

Use the same Python environment for the editable install and all tests.
[Installation guide](docs/getting-started/install.md)

```sh
python -m pip install -e .
```

EndPilot ships the MIT-licensed [NetherNet sources](https://github.com/EndstoneMC/nethernet-python/tree/374a9255a5732b34b577aedad573a2ae73384d24/src/nethernet)
under `src/_endpilot_nethernet` with internal imports renamed to avoid collisions
and the upstream version recorded locally for the bundled installation.
Keep `LICENSE.nethernet` with the distribution. When updating the snapshot,
check the HTTP adapter against upstream and run both transport smoke tests.

Run the small offline suite from the checkout. Its transport smoke tests connect
only to localhost. Keep tests that detect meaningful user-facing failures; test
gameplay changes against a compatible server separately.

```sh
python -m unittest discover -s tests -v
```

For a first packet change, follow the [offline example](examples/network_settings.py) into [protocol.py](src/endpilot/protocol.py).

In your PR, describe what the user can do and how you checked it. For server behavior, include the BDS version, transport and observed result.
