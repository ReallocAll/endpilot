# Install EndPilot

One installation includes NetherNet, RakNet, Xbox sign-in, custom skins
and the MCP server. You can check the installation without a game server.

## Requirements

Use standard CPython 3.12 or later, Git, Python development headers and a
C++23 compiler. The [pinned native codec](https://github.com/EndstoneMC/bedrock-protocol/commit/aaaa1b6d86ed2c7e20cc5fe4abff04903f927516)
includes ten older protocols missing from the 0.5.2 wheels. Pip builds
it from source on first installation. Use a Visual Studio developer shell
on Windows. On Linux, GCC 14 was tested. Set `CMAKE_BUILD_PARALLEL_LEVEL=2`
if the compiler runs out of memory.

[RakNet](https://pypi.org/project/raknet/0.4.0/#files) provides wheels for
Windows x86-64 and Linux x86-64 with glibc 2.27 or later.
The installation includes [pyrak](https://pypi.org/project/pyrak/0.1.0/)
for RakNet revisions 9 and 10. See the
[protocol matrix](../reference/compatibility.md) for verified operations.

On Windows, use CPython 3.15.2 for NetherNet if possible. CPython 3.12.13
can [hang when closing UDP connections](https://github.com/python/cpython/issues/156920).

## Create a virtual environment

```sh
python -m venv .venv
```

Activate it in your terminal.

| Shell | Command |
| --- | --- |
| Linux bash | `source .venv/bin/activate` |
| Windows PowerShell | `.\.venv\Scripts\Activate.ps1` |

You can also replace `python` in each command with `.venv/bin/python`
or `.\.venv\Scripts\python.exe` to skip activation.

## Install the SDK

Until EndPilot is published on PyPI, install the current source archive.

```sh
python -m pip install https://github.com/ReallocAll/endpilot/archive/refs/heads/main.zip
```

If you already have a source checkout, run `python -m pip install .` in its root.
For a local wheel, pass the wheel's path to `python -m pip install`.
See [Contributing](../../CONTRIBUTING.md) for editable installs.

## Check the installation

```sh
python -m pip check
python -m endpilot join --help
```

The first command checks the environment for incompatible or missing packages.
The second prints the join options without connecting.
If pip cannot find a compatible native wheel, check the Python build and
platform with `python -c "import platform, sys; print(sys.version, platform.platform())"`.

[Join a server](../tutorials/login.md) · [Start MCP](mcp.md) · [Run offline examples](../../examples/README.md#run-without-a-server)
