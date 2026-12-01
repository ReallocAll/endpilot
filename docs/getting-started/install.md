# Install EndPilot

Use a standard CPython 3.12 or later build. The SDK requires the
`bedrock-protocol==0.5.1` native wheel. Wheels are available for Windows x86-64
and Linux x86-64 with glibc 2.27 or later.
[Codec release files](https://pypi.org/project/bedrock-protocol/0.5.1/#files)

## Create a virtual environment

From the checkout root, or from a directory where you want to install a wheel,
create an environment and activate it before running the other commands.

```sh
python -m venv .venv
```

On Linux, run `source .venv/bin/activate`. In Windows PowerShell, run
`.\.venv\Scripts\Activate.ps1`. You can also run `.venv/bin/python` or
`.\.venv\Scripts\python.exe` directly wherever the instructions say `python`.

## Install from a source checkout

Run this from the checkout root for the SDK and the offline codec example.

```sh
python -m pip install --only-binary=bedrock-protocol -e .
```

For a server or client, replace `.` with the extras you need, such as
`".[raknet,mcp]"`. Quotes keep the brackets intact in the shell.

| Extra | Use it for |
| --- | --- |
| `nethernet` | NetherNet signaling at `https://host:port` or `http://host:port`. Git is required on `PATH` for the pinned dependency. |
| `raknet` | RakNet at `raknet://host:port`. |
| `mcp` | The stdio server and client examples. |
| `skin` | Pillow for loading custom skins and skin packs. |
| `xbox` | Xbox sign-in and account management. |

Install both transport extras to enable all candidates when you join a bare
`host:port`. The server must support the selected Bedrock protocol, which
defaults to 2225. [Server addresses](../tutorials/login.md#choose-a-server-address) · [Protocol selection](../reference/session.md#select-a-protocol-for-one-server)

### NetherNet on Windows

We recommend standard CPython 3.15.2 for NetherNet on Windows. CPython 3.12.13
can hang while closing the UDP connection.
[CPython issue #156920](https://github.com/python/cpython/issues/156920)

When installing any combination of extras that includes `nethernet`, add
these dependency pins.

```powershell
python -m pip install --only-binary=bedrock-protocol -e ".[nethernet]" "aiortc==1.16.0" "aioice==0.14.1"
```

On Linux, run `python -m pip install --only-binary=bedrock-protocol -e ".[nethernet]"`.

## Install from a wheel

Use the local wheel path in place of `./endpilot-VERSION-TAGS.whl`. Append any
extras you need in brackets. For example, to use RakNet and MCP, run the
following command where you downloaded the wheel.

```sh
python -m pip install --only-binary=bedrock-protocol "./endpilot-VERSION-TAGS.whl[raknet,mcp]"
```

Apply the same dependency pins for NetherNet on Windows. The runnable examples
are available from the corresponding source checkout or unpacked source
distribution. Use the same Python environment for the install and the examples.
[Public repository](https://github.com/ReallocAll/endpilot) · [Example index](../../examples/README.md)

[Try the codec offline](../../README.md#try-it-offline) · [Join a Bedrock server](../tutorials/login.md) · [Start MCP](mcp.md)
