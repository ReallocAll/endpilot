# EndPilot ownership map

Follow a public action from a script or MCP through Client to its owner. The transport carries messages, protocol decodes packets and login establishes the session. Client reports, predictions and observed effects have distinct lifetimes. A caller decides what to do next.

| Fact | Write or invalidate here | Consumers |
| --- | --- | --- |
| Player input | Movement claims one stream from compression. `_movement_frame` records tick and handoff using the movement receipt. | Navigation and direct player controls use this stream. Cancellation after handoff retains the release obligation. |
| Neutral input | `_route_input.release_and_recheck` returns the budget result or sends dispatch back for a fresh observation. | Sharp turns and ordinary departures discard the old edge. Axial drops revalidate their partial route after release. `IdleMotion._release_step` simulates subsequent coast from the retained landing or tread pose. |
| Pose | `_movement_position` distinguishes accepted reports from predicted input origins. Equal coordinates may have a newer sequence. | `_movement_idle` and `_movement_stationary_input` evaluate support under the footprint and operation-specific readiness. Unknown support cannot establish readiness. |
| Terrain | `blocks` applies observations. Terrain readers derive geometry from the observed cells. | Invalidate a route on relevant changes. For live and prepared routes, `_terrain_proof` separates launch observations from discarded branches. `_route_execution.selected_walk_reads` verifies the selected level walk and cell goal before narrowing the terrain checks for departure. Completed dry forecasts can use the same check from their future stance. Crossing admission remains live. Cost-ranked edits can narrow their terrain checks after exact replay. Other edit policies keep the full search dependencies. An unrelated update alone must not spend another search budget. |
| Window ownership | `interaction` binds requests to one connection, deadline and exact opening. `hotbar` owns its personal window. `furnace` borrows an open furnace for one batch. | Check the current opening across awaits. A new window with the same ID is a replacement. Only the opener closes. Preserve transfer evidence separately from cleanup. |
| Goal evidence | `NavigationPlan` owns selection, partial-walk eligibility and the static edit replay contract. `_GoalState` checks the resolved target. | A prepared proposal and live reuse must agree on the goal. Repricing requires a graph witness without interaction faces. At an edit approach the current goal checks the endpoint while the execution owner checks stance and resources. |
| Local geometry | `navigation_terrain_facts` derives bounded stand and obstruction facts. | An assumed opening can project headroom. It cannot prove a landing, reach or edit permission. |
| Route | `_navigation_attempt` associates proposals with one attempt. `_movement_route_admission` controls entry. `_route_execution` tracks the adopted route and suffix. | Search charges expansions. Recheck relevant pose, terrain, cancellation and deadline through the first input. Replacing a cursor preserves the action budget. |
| Movement candidates | `MoveSet` prices steps for a launch. Search passes add eligible strides and the graph checks collision, support and entry. | Share prices with route rechecks. A strict ordinary search skips compound moves and excludes ladder discounts from its lower bound. Water may introduce longer spans from current terrain. |
| Search passes | `StandingSearch` owns the edge memo for one plan. Verified walks and the empty edit state can share definite non-launch edges on the same graph, terrain collector and revision. | Bypass the memo for projected terrain, missing-section probes and new origins. Each state spends its own dig and placement allowances. Keep the ordinary walk available after the last edit. |
| Window proposals | `_GoalBounds.axial_exits` ranks outward directions for a distant cell or region. `StandingSearch` verifies dry edges and the exit in both windows. | Each probe shares the search allowance. Prefer a known exit over a terrain request. Preserve the original goal and let ordinary search handle failed proposals. |
| Window preview | A route cursor owns one forecast on a separate graph. The walk clock advances its SearchJob one slice between inputs. At the crossing, claim that same job or retire it before replanning. | Model a centered future launch. Recheck actual departure or rolling clearance at adoption. Close the iterator on retirement or cancellation and before starting a new search against the same expansion budget. |
| Post-edit routing | After a confirmed edit, `EditState` retains a one-use route hint. `RouteSearch.route_after_edit` builds a fresh launch. `StandingSearch.recheck_route` verifies the same edges and ordered edits using current resources and terrain. | Never reuse edit authorization or projected blocks. Keep receipts and the shared budget. Publish the new plan through normal adoption and guard checks. |
| Route continuation | `_route_search` retains terrain reads for the next segment and `_route_execution.DetourPath` slices a full detour at its window exits. | `_route_action` consumes a continuation once. Check the origin, goal, capabilities and live departure before normal adoption. Rolling exits require a clear, level crossing and braking area. Charge only new search work. |
| Local movement failure | `_route_recovery` remembers refused launches within one action. Terrain reads, player reports, pose and movement capabilities determine when a refusal expires. | Search can prefer another edge. A refusal never authorizes movement or confirms an effect. |
| Placement | `placement` checks the target and correlates the click with independent block and selected-slot observations. | `Client.place_block` returns these observations separately from navigation arrival and input release. |
| Moving drops | `PickupTarget` resolves a supported point on the bound actor. Route admission widens vertical bounds relative to the original launch and retains the current search window origin. | Release against the old graph before switching descent capabilities. A changed anchor before jump submission invalidates the launch. Actor replacement ends pursuit. Keep the same action budget. |
| Actor and pickup | `entities` tracks instances. `PickupWindow` binds new appearances to own Takes over a caller-selected interval. Optional inventory tracking uses the same cumulative balance check as block collection at receive batch boundaries. Source attribution stays with the action. `PickupInventory` pairs original single-item Takes with adjacent main inventory changes in one connection and dimension. | `Client.collect_drop` returns ItemPickup. Inspect PickupProgress on exceptional exit. Runtime IDs can be reused. |
| Item request | Inventory owns pending requests and ordinary within-inventory or within-container two-slot settlement. Containers owns the current window instance. | Range transfers and recipes use the applicable slot layout. A window ID alone cannot identify a reopened window. |

## Rejoining a walk

[Baritone’s PathExecutor](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/path/PathExecutor.java#L102-L132)
matches actual player positions against the route. [Mineflayer Pathfinder](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L218-L245)
stops trimming at digs and placements. EndPilot uses a fresh grounded server
correction to advance a flat walk to a unique later cell. The cursor keeps
its identity and budget. A corrected endpoint stays at the head for ordinary
arrival checks, including release and window progress. A rewind requires a
new plan so a guard never sees a previously consumed action come back.

[Baritone checks the next segment for the actual player position](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/behavior/PathingBehavior.java#L165-L181).
A stopped correction on the approach can preserve a finished forecast.
Rejoining a verified walk before its endpoint starts a new approach.
A rolling handoff still needs a clear crossing and room to brake from
the actual position. If the correction crosses the window boundary, look for
a unique matching stance on a completed dry route to a fixed goal.
Recenter on the observed stance and release the previous input. Rebuild
the remaining route against live bounds, terrain and costs before normal
adoption and guard checks. The forecast retains its original expansion
charge. No skipped edit or passage can be inferred from a correction.

## Navigation progress

[Baritone starts the next segment during execution](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/behavior/PathingBehavior.java#L195-L230).
An unfinished rolling preview stays with the cursor while its approach
remains usable. A stationary player can finish that same job with the
expansions already paid. A new search cannot borrow a forecast's footing.

[Mineflayer Pathfinder resets stalled paths](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L643-L646).
Here `RouteRecovery` samples displacement during live search. It can retire
one stalled job after input release. A dry detour already in progress
keeps its frontier. The executor signals a priority change through
`DetourProgress`, and only the search pass owns queue ordering.
`RouteSearch` owns the bounded alternatives and accounts for retired work. The executor still checks
the current stance, permissions and terminal goal. A speed reply paired
with a corrected neutral turn can revoke a sprint boost without certifying
footing or granting the next movement.

## Parkour search

[Baritone’s MovementParkour](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementParkour.java#L63-L166)
and [Mineflayer Pathfinder’s getMoveParkourForward](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L597-L649)
check the gap and landing geometry before committing to a jump. Both use
directional probes. EndPilot also considers turns between jumps, so
`_parkour_search` enumerates the first landing within its predicted reach,
then considers a second landing only across another gap. For a fixed target,
both jumps must fit their respective reach bounds. Keep the x/z ordering
stable for equal candidates. Bound the runway and both flights with
the same drag and vertical recurrence as the input simulation. Carry
the first touchdown speed into the second launch, allow corner overlap
on both pads and include braking distance when gathering runway supports.
Only pads inside the swept footprint can contribute support intervals.
`_parkour_motion` still checks runway, contact, clearance and braking
using Bedrock inputs. A geometric match alone cannot authorize a jump.

Every two-jump chain costs at least its horizontal Manhattan distance
plus one walk. Unweighted A* waits until that bound can compete before
gathering geometrically possible landing pads. Superseded arrivals lose
their pending work. The planner queues
each pad at the price of a straight second launch with one drive frame,
including the remaining estimate from that pad. Simulate only when the
candidate can still improve its arrival rank. After a failed straight
launch, longer drives and alternate headings compete at the cost of one
additional walk. These checks do not count as new node expansions.
Weighted search queues the pads immediately because the weighted source
estimate can exceed a successor’s priority. Flight proofs still wait for
their own queue priority.

A single compatible airborne correction on the second jump can update
the prediction during ascent or descent. Simulate the remaining input and
coast from both poses. Both stops must be in the target cell with clear,
supported space between them. A replayed touchdown cannot replace a new
landing input and subsequent rest.

`ParkourSearch` scopes both the contact cache and completed jump chains to
the dimension, terrain revision and active reader. A different terrain proof
must register its own dependencies. Recentered windows can reuse pad facts,
but their reachable chains depend on the window origin. Missing-section
probes and hypothetical edits read their own views.

[Baritone rechecks movement feasibility before cancellation](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/path/PathExecutor.java#L200-L216)
and [Mineflayer Pathfinder selects sprint and jump from live physics](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L625-L637).
Window previews and handoffs include the same sprint-jump eligibility as
search. If hunger or pose prevents a planned jump at departure, replan
before sending sprint input. After launch the flight driver owns recovery.

[Mineflayer Pathfinder offers jumps alongside ordinary successors](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L675-L685).
[Baritone expands from a common movement set](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/calc/AStarPathFinder.java#L86-L95).
Within one window the edit pass can use the observed graph before
the first terrain change. An edit or opened passage switches successors
to the projected graph. A straight sprint jump uses the projected runway,
gap, headroom and landing supports. Replay these checks on live blocks
after the edit. Only the observed graph offers momentum chains, whose
launch and contact sequence cannot be recovered from two endpoint cells.
Keep the cheaper projected ladder costs in the lower bound. After a settled flight,
[Baritone rejoins the path at the player's feet](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/path/PathExecutor.java#L327-L344).
Keep the landing at the head of an unassisted route to a fixed cell goal
while contact and pose still agree. Normal admission checks the goal and
next edge before departure. Retaining an approach to a terrain edit also
requires its current edit proof. The edit owner checks the action again
at its stance.

## Dig pricing and execution

[Baritone adds a break penalty to tool-dependent time](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/MovementHelper.java#L640-L664)
and [Mineflayer Pathfinder prices time with the best tool](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L286-L306).
`_mining_speed` shares the speed calculation with harvesting.
Navigation ranks eligible confirmed slots from the resource snapshot.
`MoveSet.edit_price` charges each logical break once, including paired
doors, across lazy proposals, immediate moves and suffix rechecks.
Re-evaluate the tool at execution. A price confers no mining permission
and establishes neither a completion time nor a drop.

[Baritone compares moves with a shared accumulated cost](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/calc/AStarPathFinder.java#L150-L187).
[Mineflayer Pathfinder expands neighbors from one queue](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/astar.js#L67-L91).
[Mineflayer Pathfinder checks block updates near the route](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L408-L413).
For a cost-ranked route with edits, replay the selected edges under the
original launch while the search observations are current. Only an exact
match of actions, price and cell goal can narrow the terrain dependencies.
Keep live inventory, placement, pose and submission checks. A change on
a discarded branch need not exhaust the search budget before the first
dig. Keep alternative-route dependencies when avoiding edits by default.

For `edit_policy="cost"`, rank walks and authorized terrain changes
together. Include the edits and window origin in each state. On equal
priority, prefer unedited states over pending or completed edits.
The same pass can provide an unedited prefix for a terrain request,
window exit or follow stop. Exclude projected digs and placements from
those prefixes. Other policies can still prefer a full walk or a local dig.

For a weighted dry detour without edits, overlapping windows can expose
the same stance many times. Keep each origin in the search state because
a landing or its runout may fit only one window. When a stance has already
been expanded at equal or lower cost, requeue the other arrival once before
charging an expansion. Add `(weight - 1) * min(cost, 4 * radius * walk)`
to its priority. This moves the score toward weighted total cost and caps
the adjustment using the Manhattan diameter of one window. Preserve the
predecessor, rank and actual cost. Unweighted searches keep their order.

A dry ascent can start and land on known collision-free ground cover.
The 2225 catalog stores some empty shapes only for dry traversal. A
missing general shape alone proves nothing. Check the secondary layer
and the entire projected jump. A plant that depends on the proposed
break still requires its own authorized action before breaking the soil.
[Mineflayer Pathfinder checks clearance before pricing a jump](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L350-L360).

## Dry edge prediction

[Prismarine Physics](https://github.com/PrismarineJS/prismarine-physics/blob/1667e81126f6bc372510b8a60d429948c7cdfe4e/index.js#L177-L206)
checks each horizontal axis and then the combined displacement.
[Bedboo](https://github.com/LiteLDev/bedboo/blob/1d8d2ae4e7b5c062f71a6373b7aede65d6810bb9/packages/bedboo/lib/physics/engine.js#L214-L243)
provides Bedrock probe dimensions and an upstream
[1.26.51.1 correction trace](https://github.com/LiteLDev/bedboo/blob/1d8d2ae4e7b5c062f71a6373b7aede65d6810bb9/packages/bedboo/test/fixtures/physics/sneakedge.json.gz).
The snapshot model sweeps an inset footprint beneath the feet once and
uses those shapes to shorten travel. Carry the adjusted velocity forward.
Keep the sneak packet scale separate from damping in the simulator.
Before using this for live placement, check held edges, turning, release
and actual click reach against server positions on each supported protocol.

## Collection boundaries

[Mineflayer CollectBlock dispatches block and entity targets separately](https://github.com/PrismarineJS/mineflayer-collectblock/blob/2e3a79cc1ba6d233272287cb8eb54cd74b599099/src/CollectBlock.ts#L16-L48).
[Its pathfinder shares a movement policy between targets](https://github.com/PrismarineJS/mineflayer-collectblock/blob/2e3a79cc1ba6d233272287cb8eb54cd74b599099/src/CollectBlock.ts#L238-L245).
Use the same navigation defaults for block approaches and item pursuit.
Collection authorizes only the selected break. Explicit movement rules
can restrict travel without granting extra terrain edits or passage actions.

EndPilot records the reason for leaving the batch at the dispatch loop.
Candidate coverage, confirmed gains, pending effects and release evidence
remain independent. A partially observed area can contain a known target
that stopped on missing equipment. The caller chooses whether to continue.

## Sprinting along selected steps

[Mineflayer Pathfinder checks a straight run before sprinting](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L625-L637).
`SurfaceChecks.sprint_runout` uses the selected dry steps and reserves the
end of the strip for braking. The same footprint checks that support flat
cruising can establish footing when the server omits the ground flag.
For each hard region, test the closest possible foot center in the strip
before accelerating. Each input and its neutral coast must keep the full
footprint inside that strip. A stop uses the last accepted strip even if
the route guard has since rejected the next input.

A stock sprint speed update can arrive after its input leaves the short
ground release history. Keep the first and last consecutive submitted
sprint ticks with one unchanged action and speed pose. Only the matching
boost while the key is held can use this interval. Walking and release
acknowledgements still require their own input evidence.

## Carrying speed through a landing

[Baritone checks directions across movement types](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/path/PathExecutor.java#L368-L445).
[Mineflayer Pathfinder uses physics to choose the next control](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L617-L638).
For a straight approach to a dry one-block change of height,
`_route_motion.moving_step` simulates the crossing from the actual feet
and remaining velocity. A rise can finish at the goal or lead straight
into a drop because its simulation already includes a stop on the upper
cell. A descent can feed a rise from the confirmed lower contact.
A missing ground report
requires the most recent dry step on the same plan and pose. Recheck that
evidence at submission. Keep the walk and its release path until a full
trajectory including its neutral stop fits the remaining budget.
A moving ascent jumps on the first input without adding a run-up.
Between consecutive changes of height, keep the landing at the head
of the selected route while the next crossing is feasible. With no ground report, a confirmed
level coast after touchdown supplies the same support evidence as a walk.
The first crossing hands its stop to the navigation action before reporting
completion. After callbacks, normal dispatch rechecks the route and simulates
the next crossing from the current velocity before consuming the landing.
A veto here leaves the first crossing's stop available.

At a right-angle turn, test the incoming velocity against the outgoing
walking corridor. The ground controller steers between the predicted
neutral stop and the target. If the body would drift out of that corridor,
finish braking on the original trajectory. The walk still checks the
actual next input and its full coast before submission.

A level walk can inherit that stop. Before submitting each directional
frame on ordinary ground with a direct coast, use the projected movement
and ground friction to count the neutral ticks needed to settle. Keep
those ticks in the caller's allowance. If the next input would spend
them, release from the current pose and report budget exhaustion. This
estimate reserves time only. The release still checks the actual terrain
and motion before reporting its result.

[Baritone checks the space beyond a descent before carrying speed](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementDescend.java#L274-L293).
A one-block dry drop can use a level runout on the route. Without one,
use the graph's short descent permission and simulate a compact drop
from the actual approach velocity. The player's full body must stay
within the two columns during the crossing and when braking from any
prefix. Recheck the next step after touchdown. A walkable column beyond
the landing may have too little overhead clearance for a falling player.
Ice and multi-block descents retain their separate braking rules.

For dry jumps and axial drops, compare the launch and live prediction
poses using the same dry-motion rule as the corrected coast. The first
explicit non-swimming flag can arrive in flight. It does not change a
dry trajectory. Swimming, crawling, mounting and external motion still
invalidate the launch. Keep the actual observed pose in descent receipts.
Centering before a drop can move the input origin away from the last
respawn report. When that happens, require a new supported stop on the
upper cell and simulate the drop again from it. The same landing and
braking checks apply after centering.

A delayed vanilla sprint modifier can arrive during a walking jump or
a one-block dry descent. Both moves can have confirmed input and a
valid predicted stop. Only a jump needs a prior jump press.
Speed changes input acceleration. With both sprint states clear and the
submitted trajectory intact, the driver can still simulate and send
zero-input frames through landing and braking. Recheck the prediction
at dispatch. The modifier gives no authority to steer or start another
jump. A completed release alone cannot establish arrival. A newer walk
speed reply matching a submitted neutral simulation frame restores only
the speed estimate. It supplies no ground evidence. After an interrupted
rise, the planner can start over on the intended upper cell when the
stopped footprint independently proves support. Keep the original action
and charge both searches.

A dry ledge can support the player while the heel still overhangs the
lower floor. After adoption, use the existing entry driver to center
within the starting cell before cruising. With no ground report, require
a current submitted ground frame from this action. Sweep each proposed
step through its neutral stop for continuous support, clearance and
forbidden regions. Preserve the route head for the normal arrival check.
This gives no stationary interaction or mining proof.

For a one-block dry rise or drop followed by a straight walk,
the ordinary driver can end its neutral braking sequence after landing
near the center. The simulation must still admit a safe stop. Transfer
the remaining coast to the navigation action before notifying listeners.
With no server ground flag, require the supported crossing's submitted
air-to-ground contact, unchanged pose and full dry support under the
footprint. Use the ordinary cruise sweep for the remaining coast. This
evidence is local to the crossing and does not set a ground report.
An explicit adjacent edge in the selected suffix can carry momentum
even when route preservation disables straight-line shortcuts.
Recheck the pose, route and next edge after callbacks. Advance only the
landing cell and check the guard against the new suffix. A turn, contact-only
launch or changed correction keeps the ordinary stop path.

## Jump placement

[Mineflayer Pathfinder's upward move](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L532-L563)
combines a jump with a block from remaining stock.
[Baritone's pillar move](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementPillar.java#L82-L109)
prices placement and overhead clearance. Search and fixed-route replay
share `StandingSearch.tower_step`. Overhead and adjacent breaks use
the same clearance and ordering logic. Track breaks even if a later
placement fills the cleared cell. The placement takes precedence in
the projected view because this path cannot dig its own placements.
Each confirmed placement changes both
the remaining inventory and the launch surface. Rebuild later steps with
the new observations. Vertical takeoff counts as movement, even with
zero horizontal input. Once airborne, the landing controller verifies
the new support and actual contact.

## Planning across bends and steps

A dry walk can enter a level one-cell gap jump straight ahead or
after a right-angle turn. The incoming velocity stays in world coordinates.
A turn is viable only when the simulated trajectory clears the corner and
can stop on the selected landing.
[Baritone distinguishes the takeoff from the committed flight](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementParkour.java#L244-L280).
Start simulation when the feet enter the selected launch cell. Use the
actual velocity through the run-up, flight and stop. Braking to reach
the cell center first can discard the speed needed for the next jump.
Check the route guard before the run-up and at takeoff. A filled gap
invalidates the planned jump. After landing, the next walking cell is
one step from the bank even though the jump covered two steps.
Carry speed only if the predicted contact and the exit still match.
Keep the stationary launch available when the moving approach fails.
For a final cell goal, recheck a settled gap landing against the adopted
plan and the live goal. A new position report during the completion
callback invalidates that handoff. An unchanged landing needs no extra
search expansion to rediscover the cell underfoot.

A missing ground report can leave the last server pose behind a flat
approach. Search and execution use the same stationary dry support
check for ordinary drops and level gaps. Release prior input and rebuild
the trajectory from the current feet. Only a level gap can carry a
grounded run-up into a supported hop. Recheck the remaining trajectory
at takeoff, including the coast. A correction during the run-up
invalidates that prediction. After settling, a current local stop can
preserve the remaining route to a fixed cell. It does not establish a
server ground report or authorize the next jump.

[Mineflayer Pathfinder excludes diagonal rises to avoid corner clipping](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L406-L416).
[Baritone checks adjacent headroom on ascent](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementAscend.java#L223-L246).
A dry one-block diagonal rise can cross an open corner from rest.
Both side columns must lack a floor at launch height. All four columns
need observed air through the jump apex and both ledges need full dry
support with ordinary friction. This candidate costs one rise plus one
walk. It requires zero edit allowances, no passage permissions and no
step-only constraint. Search simulates immediate takeoff from center.
Execution repeats the proof from the stopped stance, checks the corner
again at takeoff and keeps the complete neutral braking tail.
A blocked side cannot fall back to the axis ascent driver.

[Baritone checks walkable landing support and clear space during descent](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementDescend.java#L147-L194).
Use the Bedrock dry full-block and ordinary-friction predicate for the
whole ledge corridor. Search, simulation and departure share the same
terrain check. A long descent needs two braking cells past the landing.
For a shorter lane, the ordinary simulator captures the floor at the
destination height. At every powered frame, the neutral trajectory must
stop within the launch and landing columns. Only the landing column can
supply a lower contact. The long driver always rechecks its full lane
before submission, even when the shorter maneuver would still be possible.

[Mineflayer Pathfinder models water exits as directed moves](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L566-L595).
A supported shallow start admits a directed first edge to a dry bank.
Keep the submerged feet datum at the origin and measure depths from the
bank. This lets the existing shelf approach and liquid jump driver handle
a shallow spawn without inventing a ground report or permitting ordinary
dry steps from a water cell.

`_water_terrain` describes open, roofed and wading crossings. Recheck
the same type and geometry during execution. A different valid crossing
can require different inputs. Wading keeps the continuous one-block-deep
shelf in the depth profile. A continuous one-block-deep bed has no deep
entry. It uses the same shelf controls without starting a swim. A held
jump at the bank uses the liquid exit predictor until the feet clear the
water. Keep the observed floor and jump input edge separate from the
predicted rise. After a grounded landing following a swim, the
driver can predict the walk to the bank while the support and pose hold.
A new correction supersedes that prediction. A descending correction
against the lip can also settle on the bed if the next vertical step
reaches it. Keep the original ground flag. Use ground friction for
braking once the whole moving footprint has dry support. On the upper bank,
a corrected center can still leave the rear footprint over water. Finish
that stride before handing off to dry movement.

On a straight wading crossing, forward input can pin the player below
the final shallow shelf. A stall without a confirmed swim exit releases
the input first. On protocol 2259, an airborne correction covering the
last push can qualify the same two-deep column for the submerged-start
ascent. This correction can arrive twelve inputs after release. While
the correction tick alone is stale, send up to twelve neutral inputs
against the same budget. Recheck the column, exit, pose and air before
each input. Keep the original search window. Only the original
shelf, bank and braking cell can authorize steering after a new surface
report. Require a fresh grounded shelf report before resuming the bank
climb. A missing report leaves the crossing incomplete.

The last correction can stay on the wet shelf through a walk and a dry
rise. After a simulated rise settles, recheck the original bank and the
dry landing following the transition callback. Their current support and
the settled landing allow the bank witness to retire. The next descent
still needs its own launch checks.

[Baritone excludes the running movement from its lookahead threshold](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/behavior/PathingBehavior.java#L225-L231).
During a wading exit, the water driver can advance the cursor's existing
window search between inputs once ordinary motion is available. The
crossing owns the edge to the bank. Only the dry suffix determines
forecast eligibility. The forecast starts at the future window boundary
and cannot take control until the normal landing and handoff checks pass.

A single right-angle swim remains one bank-to-bank edge. The turn
column and direction order belong to the selected crossing. Keep the
turn in `NavigationPlan.water_turns` for inspection and check it before
entry. A new route between the same banks can use a different corner.
The wading driver keeps the same motion owner and confirmed swim through
the turn. It switches axes inside the checked deep area when projected
coasting reaches the outgoing centerline, then steers against lateral
drift. The outgoing axis determines shelf contact and dry runout.
The turn column never enters the set of standing goals or handoff points.

After a water crossing, a found route to a fixed cell can keep its dry
suffix once swimming ends and the player stops. A current grounded
landing report permits a normal departure. Without a final correction,
the same action can use its dry deck and footprint checks for a level
next step while the grounded flag and position sequence remain valid.
Recheck the next edge and the route guard before moving. This local
support evidence never becomes a server report or a terminal receipt.

[Baritone plans from the end of the current segment before deciding whether to splice](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/behavior/PathingBehavior.java#L176-L238).
On dry ground the forecast depends on the endpoint. The approach may
include turns, climbs and drops between adjacent cells. Use spare time
between walking inputs to plan from that stance, even on a single edge.
A rolling exit attempt closes that opportunity for this approach.
A level approach can cross directly. For a sphere or block target,
`_GoalState.can_forecast` checks the entire window for possible early
arrival. Rolling adds the exit column and one more for braking. Recheck
actual feet or the eye ray at arrival. A local crossing transfers control
in the first cell outside the window. Its exit and next step must stay
level. Later dry steps can climb or descend under their own movement
drivers. A direct leg spanning windows needs the whole corridor level.
[Baritone plans from the segment destination even during a long last movement](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/behavior/PathingBehavior.java#L217-L230).
A segment may start with a jump. Advance the same forecast from the
planned landing in spare time between confirmed ordinary inputs, including
airborne frames. Do not use the airborne pose as the next graph origin.
Release and interrupted frames never initiate this work.
A grounded one-block rise or drop can carry speed into
a completed forecast if its first step continues straight on dry ground.
At a straight window boundary the player can arrive off center if the
full footprint and its neutral coast fit on the landing block. This
only permits a moving handoff. Final goals retain their arrival checks.
Claim the forecast through the ordinary window departure checks. Publish
the new plan and allow the guard to stop it before any further movement.
Never wait for a search while coasting. [Mineflayer Pathfinder resumes its A* context across ticks](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L452-L458).
At a settled boundary with input released, finish the current search
before moving the graph origin. Recheck arrival and forecast validity
after yielding. A correction on the incoming leg can leave a completed
walk to a static goal usable from the forecast stance. Keep that route
for a stop at the boundary and recheck its terrain, capabilities and
actual departure there. Pending searches and rolling crossings still
depend on the original approach.
[Mineflayer Pathfinder filters updates near the path](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/index.js#L408-L424).
For a one-cell gap, retain the selected launch, intervening column,
headroom and landing checks. Changes to discarded branches can leave
that forecast usable. Simulate the actual turn and jump at departure.
Each adopted route can try its rolling exit once. A global terrain
revision cannot restart that attempt. The cursor carries a continuation
across a completed window boundary only. At rest, validate the saved
terrain and capabilities or search again from the actual stance.
Discarded work still counts against the action budget.

## Composite goal costs

[Baritone prices ascent and descent separately](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/api/java/baritone/api/pathing/goals/GoalYLevel.java#L49-L61).
Use the distance to the nearest permitted feet level for cells, box
regions and horizontal block faces. A horizontal step can also climb,
so take the larger lower bound. Like [Mineflayer Pathfinder's radius
goal](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/goals.js#L95-L112),
match integer columns by squared distance. Estimate distance to the
enclosing square even when swimming or editing is enabled.

[Mineflayer Pathfinder combines estimates by goal type](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/goals.js#L227-L300)
and [Baritone chooses the nearest alternative](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/api/java/baritone/api/pathing/goals/GoalComposite.java#L29-L59).
Each search pass prices its available moves once. A nested `AnyGoal`
takes the minimum child estimate. An `AllGoal` takes the maximum because
one step can satisfy several predicates. An unconstrained child contributes
zero. The matcher still evaluates the original predicates and preserves
interaction results. When every alternative begins with an exact feet
check, index the active stands after filtering. A miss skips the group.
A hit still evaluates every matching interaction in order. For pricing,
the distance to a required stand dominates the distance to any enclosing
click rectangle at the same rate. Keep independent height and radius
bounds. Window hints enclose alternative columns and intersect
required column ranges. Groups of cell-only predicates also support window
previews, ordinary walk corrections and rechecking an edited path.

[Baritone distinguishes exact cells and alternative mining stances](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/process/MineProcess.java#L266-L296).
[Mineflayer Pathfinder prices a blocked destination on entry](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L390-L404).
For the unedited distance estimate, ignore an exact foot cell occupied
by a known solid dig target. If every alternative needs a break, try
authorized edits first and include the minimum dig penalty until a break
is priced. Preserve the ordinary pass for partial routes. Unknown cells
stay eligible and every arrival uses the original goal.

## Planning supports for a rise

[Mineflayer Pathfinder queues a foundation before an elevated step](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/movements.js#L319-L346).
[Baritone checks adjacent anchors before backplacing](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/pathing/movement/movements/MovementTraverse.java#L126-L169).
EndPilot first prices a direct placement. An anchor can disappear during
a planned dig or be hidden from the current stance. If the direct plan
cannot be proved, enqueue a separate foundation and step at their full
cost. Each click uses the terrain projected after the previous edit.
Rechecking a selected route preserves the original placement order.
Execution submits one edit at a time and rechecks the remainder against
observations. The projected blocks never enter the live world.

## Following moving entities

[Mineflayer’s GoalFollow](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/0eb15c14c441df8a93501430ff42c2130cc11ec9/lib/goals.js#L332-L373)
filters small movements and [Baritone checks whether the endpoint still matches](https://github.com/cabaletta/baritone/blob/af7b2b827712108c992e9b7b914c05f1a64d533e/src/main/java/baritone/utils/PathingControlManager.java#L153-L175).
A failed search has no endpoint to check. For an unreachable entity in
one unedited window with no approach, compare the matching stances against
the search sample. Reuse the failure only while the terrain proof and
player position hold. An inconclusive comparison wakes the planner.
Item pursuit still uses the exact supported drop anchor.

## Terrain observation

[Mineflayer waits for missing columns using load events](https://github.com/PrismarineJS/mineflayer/blob/34bcfd254585f6cda0da17cb4b0f88537fdc7659/lib/plugins/blocks.js#L70-L105).
Bedrock can first announce a column and then accept individual section
requests. `observe_blocks` watches terrain revisions so new announcements,
section responses and individual block updates can each advance the read.
It returns one current view, never a union of samples from different times.

## Hotbar selection

[Mineflayer equip](https://github.com/PrismarineJS/mineflayer/blob/34bcfd254585f6cda0da17cb4b0f88537fdc7659/lib/plugins/simple_inventory.js#L87-L123)
checks the current hand before switching slots. EndPilot also excludes
unsettled inventory observations and rechecks after the send. Moving a
stack from storage is a separate transaction with its own receipt.
[Mineflayer equipEmpty](https://github.com/PrismarineJS/mineflayer/blob/34bcfd254585f6cda0da17cb4b0f88537fdc7659/lib/plugins/simple_inventory.js#L60-L79)
looks for an empty destination first. Bedrock can move the entire stack
with one request. Keep that operation separate from quick move, which may
merge into several stacks. Dropping an item requires an explicit action.

## SDK and application boundaries

`Bot` binds its domain handles to one `Client`. A handle may outlive a
connection, so read live slots, position and actors at access time. Keep
transport hooks and action evidence on Client. The MCP lifecycle owns that
same type of client. PlayerActions owns a single navigation slot.
Its terminal receipt is retained until replacement or disconnect.
The trusted Python console binds the same Client for the connection lifetime.
Each cell scopes its own output, child tasks and subscriptions.

Python and MCP share the same Client. Keep route search, input release and effect
correlation here. For example, `collect_and_store` tracks supplied targets,
pickups and storage receipts. Choosing which resources to gather, deciding
when to retreat and continuing a saved objective belong to the caller.
An application with its own task server can call the SDK directly.

## What completes an action

A proposal can be valid while a later handoff is unsafe. An accepted send can precede a failed response. Keep the last completed frame and any outstanding handoff when deciding release. Inspect stationary support, reach and sight separately before an interaction. A block edit requires the corresponding observed effect. A pickup or slot transaction needs its own correlated evidence.

## Keeping boundaries visible

Run `python scripts/check_architecture.py src/endpilot` at the repository root. The standard-library scan reads [the policy](tests/architecture.json). It checks explicit internal imports including local ones, skips common TYPE_CHECKING blocks and excludes generated protocol data. It rejects cycles, application imports, out-of-module writes or calls for the listed names, and new or enlarged length exceptions. An equals suffix denotes a keyword argument and parentheses denote a call. The check uses syntax and cannot resolve aliases, dynamic loading or actual receiver types.

Import edge and branch counts are advisory snapshots for this scanner. Review a changed exception with the ownership decision and lower or remove it as the code shrinks. Never regenerate the policy as part of a build. Use [navigation contracts](tests/test_navigation_attempts.py) for irrelevant changes versus first-frame blockage and [contact contracts](tests/test_landed_contact_receipt.py) for offset support versus missing support.
