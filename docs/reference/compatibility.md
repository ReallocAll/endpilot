# Bedrock protocol coverage

Use [automatic selection](session.md#select-a-protocol-for-one-server) for
ordinary connections. To repeat a test on a specific release, pin the
**protocol** column. The binding column names the packet schema used by the
[pinned codec](https://github.com/EndstoneMC/bedrock-protocol/commit/2430c9ddf216c90f41264f75a5395e9db1a30ec3). For example, 2169 uses the 2168 codec but still
announces 2169 on the network.

## Support levels

Each level includes the previous one. The ranges cover listed protocols
through 2259. Individual operations can require newer packets or game data.

| Level | First protocol | Releases | What to expect |
|---|---|---:|---|
| L1 Session | 282 (1.6.0) | 67 | Join, initialize a player, maintain the session and rejoin |
| L2 Interaction | 407 (1.16.0) | 57 | Chat, send commands, walk, select a hotbar slot and drop items |
| L3 Automation | 776 (1.21.60) | 19 | Observe terrain, navigate, gather, craft and place blocks |

[Xbox login](#xbox-login) starts at 589 independently of these levels.
The offline suite checks all 67 protocols, including simulated joins,
inventory layouts and item names where the server supplies a registry.
It exercises basic interactions across all 57 protocols from 407.
Run live checks at the lower bounds and the newest release. Intermediate
builds share implementations but can differ in behavior.

## Reading the results

The binding column records offline checks. The remaining test columns
record individual observations from isolated Linux BDS sessions with
offline identities. A dash means no passing live test is claimed for that
cell. The results do not cover every hotfix, proxy, pack or operation.

- **Codec regression testing** covers 12,386 release and packet combinations. Each registered
  packet was constructed with its default fields, encoded, framed,
  decoded and re-encoded byte-for-byte. Login and SetTime also have
  non-default golden bytes. Simulated joins exercise the login sequence.
  Optional fields and non-default variants are not exhaustively covered.
- **L1** records an unpinned join to spawn, normal close, and another
  automatic join with the same Client. The inventory again contained three
  cobblestone. Servers through 2169 used RakNet. The 2193, 2225 and 2259
  runs used NetherNet HTTP. This does not test recovery from a network
  outage. Some older servers need time to release an identity. The 422
  and 428 probes used a four-chunk radius, a 60-second join timeout and a
  six-second pause. Both subsequently joined using the adaptive radius
  and the normal 30-second timeout. Immediate reconnects could fail on 428 and 544.
- **L2** exercises player actions. Each exchanged chat and a command
  announcement, walked for eight input ticks, selected cobblestone in the
  hotbar and observed one dropped item. Distance comes from two BDS
  `querytarget` positions. BDS `testfor` checked the main hand where available.
  The drop uses `drop_selected_item()`. Arbitrary inventory slot requests
  require newer protocols. On 407, 408 and 582 a second client observed
  the empty hand and the selected stack via MobEquipment. BDS confirmed
  the dropped item.
- **L3** separates a short foot goal from a survival task. Reached means
  the planner reported arrival and BDS confirmed the displacement. The
  survival client gathered wood, crafted tools, mined cobblestone and
  placed a furnace. Each listed furnace was checked with BDS
  `testforblock`, reloading the saved world when needed. These runs used
  peaceful survival, a fixed seed and starting area, hashed block IDs
  and permission to excavate shallow soil. The harness positioned the
  player before the task. No materials were granted during it.
  An asterisk marks a separately prepared level plot. Partial means
  an attempt stopped before a confirmed furnace.

## Tested builds

| Protocol | Codec release | Binding / packets | L1 auto + rejoin BDS | L2 walk (blocks) | L3 route | L3 first furnace BDS |
|---:|---|---:|---|---:|---|---|
| 2259 | 1.26.70 | 2259 / 244 | 1.26.71.1 | 1.442 | reached | 1.26.71.1 |
| 2225 | 1.26.60 | 2225 / 239 | 1.26.63.1 | 1.442 | reached | 1.26.66.1 |
| 2193 | 1.26.50 | 2193 / 231 | 1.26.52.3 | 1.442 | reached | 1.26.52.3 |
| 2169 | 1.26.45 | 2168 / 229 | 1.26.45.1 | 1.441 | reached | 1.26.45.1 |
| 2168 | 1.26.40 | 2168 / 229 | 1.26.44.3 | 1.442 | reached | 1.26.44.3 |
| 1001 | 1.26.30 | 1001 / 229 | 1.26.36.1 | 1.442 | reached | 1.26.36.1 |
| 975 | 1.26.20 | 975 / 226 | 1.26.23.1 | 1.441 | reached | 1.26.23.1 |
| 944 | 1.26.10 | 944 / 224 | 1.26.14.1 | 1.441 | reached | 1.26.14.1 |
| 924 | 1.26.0 | 924 / 218 | 1.26.3.1 | 1.441 | reached | 1.26.3.1 |
| 898 | 1.21.130 | 898 / 211 | 1.21.132.3 | 1.441 | reached | 1.21.132.3 |
| 860 | 1.21.124 | 859 / 210 | 1.21.124.2 | 1.441 | reached | 1.21.124.2 |
| 859 | 1.21.120 | 859 / 210 | 1.21.120.4 | 1.442 | reached | 1.21.120.4 |
| 844 | 1.21.111 | 844 / 208 | 1.21.114.1 | 1.441 | reached | 1.21.114.1 |
| 827 | 1.21.100 | 827 / 207 | 1.21.102.1 | 1.438 | reached | 1.21.102.1 |
| 819 | 1.21.93 | 819 / 207 | 1.21.93.1 | 1.441 | reached | 1.21.93.1 |
| 818 | 1.21.90 | 818 / 207 | 1.21.90.3 | 1.441 | reached | 1.21.90.3 |
| 800 | 1.21.80 | 800 / 207 | 1.21.84.1 | 1.442 | reached | 1.21.84.1 |
| 786 | 1.21.70 | 786 / 208 | 1.21.73.01 | 1.442 | reached | 1.21.73.01 |
| 776 | 1.21.60 | 776 / 207 | 1.21.62.01 | 0.72 | reached | 1.21.62.01 |
| 766 | 1.21.50 | 766 / 205 | 1.21.51.02 | 0.72 | — | — |
| 748 | 1.21.40 | 748 / 204 | 1.21.40.03 | 0.72 | — | — |
| 729 | 1.21.30 | 729 / 202 | 1.21.30.03 | 0.72 | — | — |
| 712 | 1.21.20 | 712 / 200 | 1.21.20.03 | 0.72 | — | — |
| 686 | 1.21.2 | 686 / 196 | 1.21.2.02 | 0.718 | — | — |
| 685 | 1.21.0 | 685 / 195 | 1.21.0.03 | 1.646 | — | — |
| 671 | 1.20.80 | 671 / 195 | 1.20.80.05 | 0.716 | — | — |
| 662 | 1.20.70 | 662 / 196 | 1.20.70.05 | 0.72 | — | — |
| 649 | 1.20.60 | 649 / 197 | 1.20.61.01 | 0.718 | — | — |
| 630 | 1.20.50 | 630 / 198 | 1.20.51.01 | 0.72 | — | — |
| 622 | 1.20.40 | 622 / 196 | 1.20.40.01 | 0.729 | — | — |
| 618 | 1.20.30 | 618 / 196 | 1.20.30.02 | 0.725 | — | — |
| 594 | 1.20.10 | 594 / 195 | 1.20.10.01 | 0.736 | — | — |
| 589 | 1.20.0 | 589 / 196 | 1.20.0.01 | 0.724 | — | — |
| 582 | 1.19.80 | 582 / 196 | 1.19.80.02 | 0.724 | — | — |
| 575 | 1.19.70 | 575 / 193 | 1.19.70.02 | — | — | — |
| 568 | 1.19.63 | 568 / 190 | 1.19.63.01 | — | — | — |
| 567 | 1.19.60 | 567 / 190 | 1.19.60.04 | — | — | — |
| 560 | 1.19.50 | 560 / 189 | 1.19.50.02 | — | — | — |
| 557 | 1.19.40 | 557 / 188 | 1.19.40.02 | — | — | — |
| 554 | 1.19.30 | 554 / 188 | 1.19.30.04 | — | — | — |
| 545 | 1.19.21 | 544 / 185 | 1.19.21.01 | — | — | — |
| 544 | 1.19.20 | 544 / 185 | 1.19.20.02 | — | — | — |
| 534 | 1.19.10 | 534 / 184 | 1.19.10.03 | — | — | — |
| 527 | 1.19.0 | 527 / 180 | 1.19.2.02 | — | — | — |
| 503 | 1.18.30 | 503 / 176 | 1.18.33.02 | — | — | — |
| 486 | 1.18.10 | 486 / 172 | 1.18.12.01 | — | — | — |
| 475 | 1.18.0 | 475 / 169 | 1.18.0.02 | — | — | — |
| 471 | 1.17.40 | 471 / 169 | 1.17.40.06 | — | — | — |
| 465 | 1.17.30 | 465 / 167 | 1.17.30.04 | — | — | — |
| 448 | 1.17.10 | 448 / 164 | 1.17.10.04 | — | — | — |
| 440 | 1.17.0 | 440 / 162 | 1.17.0.03 | — | — | — |
| 431 | 1.16.220 | 431 / 159 | 1.16.220.02 | — | — | — |
| 428 | 1.16.210 | 428 / 159 | 1.16.210.06 | — | — | — |
| 422 | 1.16.200 | 422 / 158 | 1.16.201.02 | — | — | — |
| 419 | 1.16.100 | 419 / 157 | 1.16.100.04 | — | — | — |
| 408 | 1.16.20 | 408 / 153 | 1.16.40.02 | 0.727 | — | — |
| 407 | 1.16.0 | 407 / 153 | 1.16.0.2 | 0.724 | — | — |
| 390 | 1.14.60 | 390 / 142 | 1.14.60.5 | — | — | — |
| 389 | 1.14.0 | 389 / 142 | — | — | — | — |
| 388 | 1.13.0 | 388 / 142 | — | — | — | — |
| 361 | 1.12.0 | 361 / 134 | — | — | — | — |
| 354 | 1.11.0 | 354 / 125 | — | — | — | — |
| 340 | 1.10.0 | 340 / 123 | — | — | — | — |
| 332 | 1.9.0 | 332 / 121 | — | — | — | — |
| 313 | 1.8.0 | 313 / 120 | — | — | — | — |
| 291 | 1.7.0 | 291 / 115 | — | — | — | — |
| 282 | 1.6.0 | 282 / 114 | 1.6.1.0 | — | — | — |

### Boundary checks

- On 282 and 390, RakNet 9 and zlib framing reached spawn twice. These
  and the 407 and 408 rejoin checks used a four-chunk radius, 55-second
  timeout and six-second pause. On 282, BDS 1.6.1.0 reported the expected
  position. The restored stack was numeric item 4 with count 3. Before 361
  StartGame supplies no item name registry. On 390 the returned UUID matched
  but the roster showed Steve despite the configured offline name.
- Before 388 there is no PlayerAuthInput stream. The early Respawn packet
  provides a position without a state or tick. Before 419 relative actor
  deltas are not treated as absolute positions. On 407 and 408 the client
  tracks local input order, but the wire carries no client tick or velocity
  delta for a ticked input receipt.
- With codec `2430c9dd`, 282, 407 and 589 restored the same three items.
  On 407, StartGame provided 807 item names. On 589, BDS confirmed
  both hand changes with `testfor`. A separate Xbox join on 1.20.0.01
  verified the server XUID, roster identity, skin and two given items.
  The earlier 582 walk used 1.19.83.01.
- On 776 (RakNet) and 2259 (NetherNet HTTP) the boundary rerun used a
  prepared stone platform with oak logs, no granted items and a target two
  blocks away. BDS confirmed 1.96 and 2.00 blocks of travel respectively.
  On 776 navigation initially returned `unknown` after teleport. Requesting
  the supporting sub-chunk and observing the floor before navigation worked.
  Both servers independently confirmed the furnace with `testforblock`
  after reloading their respective worlds.

## Xbox login

With `online-mode=true`, each build below accepted a fresh session for the
same Xbox account. After spawn, the server log contained the expected XUID,
the player list matched the session UUID and XUID and included skin data,
and the client observed two cobblestone given from the console. Tests used
local RakNet except for 2259, which used NetherNet. A second login after
restarting the worlds for 589, 800 and 2193 recovered the two items without
another give command.

| Protocol | BDS | Protocol | BDS | Protocol | BDS |
|---:|---|---:|---|---:|---|
| 589 | 1.20.0.01 | 729 | 1.21.30.03 | 860 | 1.21.124.2 |
| 594 | 1.20.10.01 | 748 | 1.21.40.03 | 898 | 1.21.130.4 |
| 618 | 1.20.30.02 | 766 | 1.21.51.02 | 924 | 1.26.0.2 |
| 622 | 1.20.40.01 | 776 | 1.21.62.01 | 944 | 1.26.14.1 |
| 630 | 1.20.51.01 | 786 | 1.21.70.03 | 975 | 1.26.20.4 |
| 649 | 1.20.61.01 | 800 | 1.21.80.3 | 1001 | 1.26.36.1 |
| 662 | 1.20.71.01 | 818 | 1.21.90.3 | 2168 | 1.26.43.1 |
| 671 | 1.20.81.01 | 819 | 1.21.95.1 | 2169 | 1.26.45.1 |
| 685 | 1.21.0.03 | 827 | 1.21.100.6 | 2193 | 1.26.51.1 |
| 686 | 1.21.2.02 | 844 | 1.21.111.1 | 2225 | 1.26.66.1 |
| 712 | 1.21.20.03 | 859 | 1.21.120.4 | 2259 | 1.26.71.1 |

Earlier stock servers returned `disconnectionScreen.notAuthenticated`
with current credentials in trials on 1.16.0.2, 1.16.200.02, 1.16.221.01,
1.18.12.01, 1.19.30.04 and 1.19.83.01. The SDK declines Xbox login
below protocol 589. See [login formats](../tutorials/login.md#sign-in-to-xbox-with-the-cli)
and [offline checks](../../tests/test_xbox_protocols.py).

## Feedback across protocol families

Run `python -m unittest discover -s tests -p test_feedback_protocols.py`
for non-default command, experience, block, sound, container and dimension
exchanges across the release list. These checks are separate from L1–L3.

Isolated stock BDS checks used the builds above and offline login. The
feedback runs used RakNet through 1001, RakNet and NetherNet HTTP on
2193 and 2259, and NetherNet HTTP on 2225.

- On 422, 630, 766, 776, 898, 924, 944, 975, 1001, 2193, 2225 and 2259,
  two player commands returned matching outputs with success counts 1 and 0.
  Granting 20 XP produced a balance of 20 points. Each reported note sound.
- On those builds from 630 onward, a powered note block reported its tuning.
  On 422 the sequential ID alone left the block event unclassified. A native
  legacy click produced a sound and a separate chest click produced a lid
  event. The normal close API confirmed the 422 window close. The standard
  item-use helper still requires a compatible transaction schema.
- On 924 and 944, six heads produced different instrument IDs in the two
  builds. A skeleton head gave 17 and 21 respectively, both with pitch 9.
  A jukebox produced `RecordStarted` on 2193, 2225 and 2259.
- On 630, 766, 776, 898, 924, 944, 975, 2193, 2225 and 2259, entering an
  End exit portal produced a local credits start and a return to the Overworld.
- On 766, 776 and 2193, requesting a sub-chunk restored both sides of a
  standing sign after clearing its cached block entity.

## Limits and reproducibility

- The [registry generator](block-data.md) uses EndstoneMC/bedrock-data.
  Protocols 2168 and 2169 share the verified 2169 tables. Protocol 818
  uses the 819 block registry and name-based item metadata without the
  later Lava Chicken disc. The item IDs used on the wire come from BDS.
  Protocol 859 has a separate BDS checksum. There is no exact upstream
  export for this release. Of the 1,321 blocks in both 844 and 860,
  the SDK uses only the 1,313 with identical records. The eight copper
  golem statue variants remain unknown. Capacity and tag tables agree
  across the two exports. Numeric item IDs are never borrowed from them.
- Ordinary survival packet support covers all versions with route tests.
  Check [individual feature gates](session.md#check-sdk-features-for-a-protocol)
  before using specialized operations. Most historical tables require
  hashed block IDs and matching stock declarations.
- Some RakNet trials on 844, 859 and 860 ended on a batch checksum
  error when loading terrain. The SDK still rejects the affected session.
  Clean sessions completed the same probe. The cause remains open.
- Survival success on one world does not establish a success rate.
  Other attempts stopped at unproved terrain, an interaction stance,
  a workbench or a stone descent. Even 2259 could exhaust exploration
  on a prepared flat plot. A successful rerun does not convert those
  earlier outcomes to successes.
- Run `python -m unittest discover -s tests -p test_protocol_families.py`
  to check the codec matrix offline. To compare live servers, use
  [the first bot](../../examples/first_bot.py) on isolated copies, record
  the selected protocol and test the actions you depend on. Never infer
  success solely from a submitted input or a predicted inventory count.
