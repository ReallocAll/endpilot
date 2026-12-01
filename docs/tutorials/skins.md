# Use custom skins and skin packs

Join a local offline-mode BDS on protocol 2225 with a custom PNG skin.
The example then switches to a second PNG without reconnecting. Install the
`skin` and `nethernet` extras in the Python environment where you run the
script. For RakNet, use the `skin` and `raknet` extras instead.
[Installation guide](../getting-started/install.md)

## Change the skin after joining

Save the following as `skin_demo.py`, then run `python skin_demo.py` in the
directory containing the script. The script creates
a blue PNG in a temporary directory and loads it for login. After the bot
spawns, it overwrites the PNG with an orange texture, loads a new snapshot, and
then restores the original snapshot. The temporary file is removed at exit.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from endpilot import Bot, Skin


async def main():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "demo.png"
        Image.new("RGBA", (64, 64), (40, 110, 220, 255)).save(path)
        original = Skin.from_png(path)
        bot = Bot("Knight", skin=original)
        try:
            await bot.join_nethernet("http://127.0.0.1:19132")
            print(f"Spawned with runtime ID {bot.player_id}")
            await asyncio.to_thread(input, "Press Enter to switch to orange. ")
            Image.new("RGBA", (128, 128), (235, 125, 40, 255)).save(path)
            await bot.change_skin(Skin.from_png(path))
            await asyncio.to_thread(input, "Press Enter to switch back to blue. ")
            await bot.change_skin(original)
            await asyncio.to_thread(input, "Press Enter to leave. ")
        finally:
            await bot.close()


asyncio.run(main())
```

For an offline RakNet listener at `127.0.0.1:19132`, replace the join call with
`await bot.join_raknet("127.0.0.1", 19132)`. For a server that requires Xbox
authentication, follow the [login tutorial](login.md) to pass a credential
provider.

Each `change_skin()` call returns after sending the update for the active
session. Watch from a second client on a server that relays skin updates to see
the bot go from blue to orange and back to blue. Overwriting the PNG leaves the
earlier in-memory snapshot intact, so the last update can reuse `original`.

Pass a skin pack entry to the same method with
`await bot.change_skin(Skin.from_pack("outfits.mcpack", entry="ForestKnight"))`.
The `change_skin(skin_id, rgba)` form also submits a solid-color 64×32 skin.

## Load a skin at login

Use a classic static PNG texture at 64×32, 64×64, or 128×128 pixels, with up
to 8 bits per color sample. Choose `wide` for four-pixel arms (the default)
or `slim` for three-pixel arms. Classic 64×32 Steve textures typically use
`wide`.

Use the `skin` extra with the extra for the endpoint below. Add `xbox` for
the Xbox example. Pass `--skin` to use a PNG, `.mcpack` file, or unpacked
skin-pack directory for one join.
`--skin-model` chooses the arm width for a standalone PNG. A pack
entry supplies its texture and geometry. These options work with both offline
and Xbox login.

```sh
python -m endpilot join http://127.0.0.1:19132 --skin knight.png --skin-model slim
python -m endpilot join raknet://bedrock.example:19132 --xbox --name Knight --skin outfits.mcpack --skin-entry ForestKnight
python -m endpilot join raknet://127.0.0.1:19132 --skin ./unpacked-outfits --skin-entry ForestKnight
```

For a pack with multiple entries, use the exact `localization_name` from its
`skins.json`. For a single-entry pack, the selector is optional. Pass the pack
directory that contains `skins.json`, or use a `.mcpack` with `skins.json` at
the root. Custom geometry is read from `geometry.json`.

In Python, `Skin.from_png("knight.png", model="slim")` loads a standalone
texture, and `Skin.from_pack("outfits.mcpack", entry="ForestKnight")` loads a
pack entry. Both return immutable snapshots that you can pass as `skin=` when
you create the bot. The constructor skin is used for each login, including
RakNet and joins that use a credential provider.

For Bedrock compatibility, EndPilot loads the selected geometry as `1.12.0`
when it declares `1.11.0`, uses the modern `minecraft:geometry` array, and
contains no selected legacy definitions. The adaptation changes only the
version in the loaded snapshot and emits a Python `UserWarning`. The CLI
shows the warning on standard error, and an MCP server emits it on the host's
standard error. The source files and other declared geometry versions stay intact.

Use `--preserve-geometry-version` with `join --skin` to keep the pack's
declared version for one login. In Python, call
`Skin.from_pack(path, entry="ForestKnight", preserve_geometry_version=True)`.

## Save a skin for an Xbox account

With the `xbox` and `skin` extras installed, use `account skin set` to attach
a PNG or skin pack to a saved Xbox account
with a verified XUID. Use `account skin clear` to remove the binding. The
join command below also needs the `raknet` extra and your server's host and port.

```sh
python -m endpilot account skin set knight.png --name Knight --model slim
python -m endpilot account skin set outfits.mcpack --name Knight --entry ForestKnight
python -m endpilot join raknet://bedrock.example:19132 --xbox --name Knight
python -m endpilot account skin clear --name Knight
```

Either skin command accepts `--name` or `--xuid`. With one eligible account,
the CLI selects it automatically. With several, choose by number from the
list of names in an interactive terminal or pass a selector for unattended
use. A legacy account needs a verified XUID before you can bind a skin to it.
See [Manage saved Xbox accounts](login.md#manage-saved-xbox-accounts) for
gamertag matching and account verification.

`account skin set` validates the source before replacing the current binding.
It saves the absolute path and the PNG arm model or the pack entry selector
locally. The source stays in its original location and is read at each join
that uses the binding. Add `--preserve-geometry-version` to `account skin set`
to keep the pack's declared version on later joins. Saving the binding again
with the flag omitted restores the default adaptation.

Earlier versions with skin-pack support can still read the account and its
pack binding. A cache rewrite in those versions drops the preservation setting.
Versions from before skin-pack support can read the account and may drop the
pack binding when they rewrite the cache.

The CLI first uses the source passed with `--skin`, even when the bound source
is missing or invalid. Otherwise, it uses the binding for the signed-in Xbox
account if present, or the SDK default. A missing or invalid skin selected for
login fails the join. Restore the source, update the binding, clear it, or
use `--skin` for a one-time override.

In MCP, use `account_skin_set` with a host-local `path`, an optional `entry`
for a pack or `model` for a standalone PNG, and the account's `xuid` or
`gamertag`. To keep the pack's declared version, set `preserve_geometry_version`
to `true`. Use `account_skin_clear` to remove the saved binding. The CLI and
MCP share the same account cache. The saved skin is applied on the next MCP
join with that account, including `connect` and `switch_account`.
