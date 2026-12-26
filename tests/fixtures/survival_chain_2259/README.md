# Ordinary survival action chain (protocol 2259)

Use a disposable private stock BDS 1.26.71.1, protocol 2259, a new flat world
(seed 37), Survival, peaceful difficulty, member permission and no custom
packs. Use an isolated network with only your authorized test player and
NetherNet HTTP configured. With no player joined, temporarily enable cheats
and issue the commands in prepare.txt from the server console. Wait for the
ticking area to load before changing blocks. Stop the server, disable cheats,
and restart. Do not grant items, teleport, or issue gameplay commands during
the run. The script requests sections, checks initial contents, and uses only
ordinary SDK methods on the carried items and the observed world.

Run with EndPilot installed including the NetherNet extra:

    python tests/fixtures/survival_chain_2259/exercise.py http://TEST_HOST:19132 --identity-file /tmp/ep40-test-identity.json

Use a new local identity file with a new world. To reproduce a normal
disconnect and restart at a validated checkpoint, add --stop-after-table on
the first run and --resume on the next run, retaining the same world and
identity file. This file contains just locally generated test identity IDs.

## Recorded acceptance

Actual 2259 test of EP 1ee3568c08cb4a68393170f858b628b254b59eec with
bedrock-protocol 0.5.2, in a private isolated BDS 1.26.71.1 world:

- Started with a confirmed empty 36-slot inventory.
- Harvested 3 oak logs (3 confirmed own pickups, each target became air).
- Crafted 12 planks, 4 sticks and 1 table; all 3 returned SUCCESS, with
  observed inventory updates.
- An initial un-aimed placement clicked but timed out without either receipt.
  A normal reconnect with the same fixed test identity preserved 6 planks,
  4 sticks, and the table; the three logs remained gone and eight stones
  were still present. Correct placement used BlockPlacementGoal, matched
  support ray/face and explicit aim submission. The same target
  (-3,-60,1) then became a table and the inventory item decreased by one.
- The wooden pickaxe recipe returned SUCCESS and the eight stone blocks
  each became air with confirmed own cobblestone pickups (inventory 8).
- Navigated back to the original placed table, crafted the furnace with
  SUCCESS (cobblestone 8 to 0) and placed it at (-1,-60,0). Both world change
  and selected-slot 1 to 0 were independently observed.
- 11 matching own pickups and 5 successful recipe replies across the two
  phases; zero client CommandRequestPackets in either. Normal server stop.

This script combines the verified normal actions and supports a deliberate
checkpoint reconnect. The recorded result is the same-world two-phase test,
not a claim that this consolidated file was itself rerun end to end.
This is a controlled SDK action-composability test, not an autonomous AP
exploration or survival acceptance.

SHA-256 of the retained lab evidence (client logs / server logs, respectively):

- Phase 1 client: 05b55269d887cb6a7487658ee1b14dc55f071e51c58d8f426bed0b0a44eb96c7
- Phase 1 server: 433b1a4bb1131cf1d8c29032bd08716e783b006390ff2fd9bcebdc008f66c409
- Phase 2 client: 7126f1e615b4e0a00e6a3eae9f19732aea66f5d4d762777908346fcd6a69420b
- Phase 2 server: 315cda2e9023f48f82adf5690e8112a20c6130da762cb2d9d5cda310d9ce6681
- Combined 24-event JSONL: 75c5ec560755c75b0c7962140f83813a2af274d48924826860e2b62c269194be
