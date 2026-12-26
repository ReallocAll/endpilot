# Stock BDS virtual container check

Run on a disposable Bedrock Dedicated Server 1.26.71.1 world (protocol 2259)
with the **Beta APIs** experiment enabled. Copy `behavior_pack` into the
server's behavior packs and attach its manifest header UUID/version to the
world, then start BDS. The pack depends on `@minecraft/server` 2.13.0-beta.
It automatically opens the test window for the first spawning player, sets the
test items, then reopens and asks the server to close after the client closes.
Do not install this pack in a normal world: it resets slots 4 and 5 of the test player.

Use a private NetherNet endpoint for the test. With the server configured for
ordinary local offline login and the EndPilot NetherNet extra installed,
run from the repo root:

```sh
python tests/fixtures/virtual_container/exercise.py http://TEST_HOST:19132
```

The client asserts seeded contents, the result and both sides of each direct
transfer, a script-driven slot update, fresh session identity and persisted
contents on reopen, and server and client closure. The BDS log lines prefixed
`EP37` record actual container changes and close snapshots separately from
the client's observation. The test uses 10 slots, including the last slot of a
partial row. The codec test also covers full 54-slot capacity.

Protocol and Script API references:
[VirtualContainerOpenPacket](https://mojang.github.io/bedrock-protocol-docs/1.26.70/packets/virtual-container-open-packet/),
[VirtualContainerClosePacket](https://mojang.github.io/bedrock-protocol-docs/1.26.70/packets/virtual-container-close-packet/),
[VirtualContainer](https://learn.microsoft.com/en-us/minecraft/creator/scriptapi/minecraft/server/virtualcontainer?view=minecraft-bedrock-experimental).
