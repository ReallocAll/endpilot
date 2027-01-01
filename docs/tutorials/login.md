# Join a Bedrock server

[Install EndPilot](../getting-started/install.md), then choose a server.
For a private local test, use a Bedrock Dedicated Server (BDS) on protocol
2259 (1.26.7x) with `online-mode=false`. Keep it isolated from public networks.
If the server requires Xbox authentication, [sign in with the CLI](#sign-in-to-xbox-with-the-cli).
The CLI prints the selected protocol on success. It uses the server's
advertisement by default. Use `--protocol 2225` to pin a known older server.
See [protocol selection](../reference/session.md#select-a-protocol-for-one-server).

## Join an offline-mode server

For NetherNet HTTP signaling, run the CLI with the server's URL. Run the CLI
from any directory using the Python environment where you installed the SDK.

```sh
python -m endpilot join http://127.0.0.1:19132 --hold 10
```

For a local offline RakNet server, use this URL.

```sh
python -m endpilot join raknet://127.0.0.1:19132 --hold 10
```

After spawning, the CLI prints `Joined.` and then `Disconnected.` after the
hold time. The default hold is two seconds. If the connection ends early, the
command stops waiting, reports the disconnect and exits with status 1.
Press Ctrl+C to cancel.
Run `python -m endpilot join --help` for all join options. To join with a PNG
skin, see [Load a skin at login](skins.md#load-a-skin-at-login).

To join as `Knight` from Python, save this as `offline_join.py`. Run
`python offline_join.py` from the directory where you saved it. The
script uses NetherNet HTTP. Omitting the credential provider selects
offline login.
If you call `Client()` without a name, it uses `EndPilot` for offline login.

```python
import asyncio

from endpilot import Client


async def main():
    bot = Client("Knight")
    try:
        await bot.join_nethernet("http://127.0.0.1:19132")
        print(f"Spawned with runtime ID {bot.player_id}")
        await asyncio.sleep(10)
    finally:
        await bot.close()


asyncio.run(main())
```

`Client.join_address(address)` accepts the same addresses as the CLI. To choose
the transport directly in Python, pass the full signaling URL to
`Client.join_nethernet(url)` or the host and integer port to
`Client.join_raknet(host, port)`.

To keep an offline player UUID and self-signed device ID stable across new
`Client` objects, pass both `offline_uuid` and `offline_self_signed_id`. Each is a
canonical nonzero UUID; supply both or neither. The private key and
`ClientRandomId` stay fresh and are not derived from the name or persisted.

```python
bot = Client(
    "Knight",
    offline_uuid="11111111-1111-4111-8111-111111111111",
    offline_self_signed_id="22222222-2222-4222-8222-222222222222",
)
```

These UUIDs are identity declarations, not credentials or secrets. Do not use
them as authentication. The online credential provider still overrides the
offline identity for an Xbox join.

## Choose a server address

Use the address provided by the server operator. The address selects the
transport for both offline and Xbox login.

| Address | Transport |
| --- | --- |
| `bedrock.example:19132` | Try NetherNet HTTPS, then NetherNet HTTP, then RakNet on the same host and port. |
| `https://bedrock.example:19132` | NetherNet signaling over HTTPS |
| `http://bedrock.example:19132` | NetherNet signaling directly over plaintext HTTP |
| `raknet://bedrock.example:19132` | RakNet |

An explicit scheme uses only the specified transport. Include a signaling base
path if the operator provides one. With a bare address, EndPilot moves to the
next candidate when the current transport is unavailable. An explicit rejection
during NetherNet signaling ends the join. Once a transport opens, EndPilot
performs Bedrock login on that connection.

## Sign in to Xbox with the CLI

Xbox login supports the 33 registered protocols from 589 (Bedrock 1.20.0)
through 2259 (1.26.70). Use the same account and provider across versions.
The SDK selects the format after protocol negotiation.

- Protocols 589–800 send the signed certificate chain. The session uses the
  player UUID in the leaf certificate for the roster, skin and commands.
- Protocols 818 and later send the chain in `Certificate` with
  `AuthenticationType=0` and the multiplayer `Token`.

The built-in provider verifies both credentials against the session key
before either format is sent. No account migration is required. Stock BDS
through 1.19.83 uses an older trust root. Those versions can reject current
Xbox credentials even with the expected packet layout. EP leaves Xbox login
disabled before 589. Offline login remains available for servers that allow it.
A server can still require a particular transport, allowlist or resource pack.

The CLI uses the Microsoft Authentication Library (MSAL) and EndPilot's
registered Microsoft application (`e7cfcfa2-c0bb-419c-bf4a-fd966b7fe716`).
Replace the example address below with your server address.

```sh
python -m endpilot join raknet://bedrock.example:19132 --xbox --hold 10
```

When device authorization is needed, run the command in an interactive terminal.
The CLI displays the cache location and a Microsoft verification address with
a one-time code. Enter the code on the official Microsoft page from any device.
If the prompt offers to open the page, press Enter to launch your default
browser. Press Ctrl+C during authorization to cancel the join. Keep the code
and credentials out of recorded logs. The first successful PlayFab sign-in
with this application may create the player's Minecraft game-side record in
PlayFab.
[Microsoft device authorization](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code)

The same command continues to the server after authorization. It saves the
verified account if Microsoft provides renewable authorization. A successful
sign-in without renewable authorization is used for the current join only.
Every Xbox join, including a silent sign-in, uses a fresh P-384 session key
and newly issued Bedrock credentials.

### Manage saved Xbox accounts

```sh
python -m endpilot account add
python -m endpilot account list
python -m endpilot join raknet://bedrock.example:19132 --xbox --name Knight
python -m endpilot join raknet://bedrock.example:19132 --xbox --xuid 2533274790000000
python -m endpilot account forget --xuid 2533274790000000
```

Run `account add` in an interactive terminal to authorize and save an account
without joining a server. `account list` shows the XUID and gamertag of each
verified account. For `join --xbox`, use either `--name` or `--xuid` with a
value from that list. `--name` matches the full saved gamertag without regard
to case. If several accounts share that gamertag, use `--xuid` to select one.
Run `python -m endpilot account --help` for the available account commands.

- With an empty cache, `join --xbox` starts device authorization.
- With one account, the join tries it silently and prompts for device
  authorization if required and a terminal is available.
- With multiple accounts, choose by number from the list of names in an
  interactive terminal. Press Enter at the chooser to cancel. In a
  non-interactive session, pass `--name` or `--xuid` to choose the account.
  The CLI tries only the selected account. Selecting a verified account uses
  silent sign-in. If it needs fresh authorization, use `account add` for that
  account and retry the join.

A legacy record with no verified XUID can be selected from the interactive
menu. The CLI can ask you to authorize the same account to verify its identity.
If the upgrade succeeds, the next account list shows its XUID and gamertag.

To use a custom skin whenever you join with a verified account, see
[Save a skin for an Xbox account](skins.md#save-a-skin-for-an-xbox-account).

The cache stores renewable credentials in plaintext. Anyone who can read the
file may reuse the authorization. The CLI shows the actual path before
displaying a device code.

| Platform | Local cache path |
| --- | --- |
| Windows | `%LOCALAPPDATA%\EndPilot\auth\<client-id>.json` |
| macOS | `~/Library/Application Support/EndPilot/auth/<client-id>.json` |
| Linux | `$XDG_STATE_HOME/endpilot/auth/<client-id>.json` for an absolute `XDG_STATE_HOME`, otherwise `~/.local/state/endpilot/auth/<client-id>.json` |

Check permissions if the CLI reports an unreadable cache. A temporary network
failure leaves the saved account available for a later retry. `account forget`
removes a selected record locally without contacting the server or Microsoft.
Without `--xuid`, it reports an empty cache, removes the only saved account,
or prompts you to choose from several. To revoke the application's
authorization with Microsoft, use your Microsoft account settings.

## Sign in to Xbox from Python

Pass an `XboxCredentialProvider` to a join method. For initial device sign-in,
supply a synchronous callback that displays the verification address and code.
Save this script as `online_join.py` to join over RakNet with the CLI's
default application.

```python
import asyncio

from endpilot import Client
from endpilot.xbox import XboxCredentialProvider


def show_device_code(address, code):
    print(f"Visit {address} and enter {code}", flush=True)


async def main():
    provider = XboxCredentialProvider(on_device_code=show_device_code)
    bot = Client("EndPilot")
    try:
        await bot.join_raknet("bedrock.example", 19132, credential_provider=provider)
        print(f"Spawned with runtime ID {bot.player_id}")
    finally:
        await bot.close()


asyncio.run(main())
```

Replace `bedrock.example` and the port, then run `python online_join.py`.
The script prints the bot's runtime ID after spawning and closes the connection.
For NetherNet, use `await bot.join_nethernet(url, credential_provider=provider)`
with the full signaling URL. For address-based transport selection, use
`await bot.join_address(address, credential_provider=provider)`.

In Python, saving a new account is opt-in. Pass `remember_account=True` to
the provider to store renewable credentials. You can use
`XboxCredentialProvider()` without a callback for silent sign-in with a single
already remembered account.

For a separate Microsoft application authorized for personal-account device
sign-in and the Xbox and Minecraft services, pass `client_id` to the provider.
Use the same ID with `account_cache_path(client_id)` to locate that application's
cache or `await forget_account(client_id)` to remove its locally saved accounts.
Both helpers are in `endpilot.xbox`.

## Accept server resource packs

The CLI refuses server resource pack offers by default. Add
`--accept-resource-packs` to accept supported packs for that join over RakNet
or NetherNet. The flag also works in a non-interactive Xbox join with silent
authorization. For NetherNet, use the signaling URL.

```sh
python -m endpilot join raknet://bedrock.example:19132 --xbox --accept-resource-packs
```

See the [session reference](../reference/session.md#accept-server-resource-packs)
for the equivalent Python callback.

## Pin a NetherNet server identity

See [Pin a NetherNet server identity](../reference/session.md#pin-a-nethernet-server-identity) in Sessions and resource packs.

## Handle a refused join

During NetherNet signaling, a server can reject the player's identity before
the transport opens. Python raises `nethernet.ConnectionFailed` for this
signaling rejection. The CLI reports
`NetherNet connection refused. The player identity was rejected.` and exits
with status `1`.

After the transport opens, a server rejection during Bedrock login raises
`LoginRefused` in Python, a subclass of `ConnectionError`. The CLI exits with
status `1` and reports the refusal. For recognized reasons, it reports a
version mismatch, rejected player identity, or allowlist denial. To check
a Bedrock login refusal on a full test server, run `python -m endpilot join`
with its address while its player limit is occupied.
