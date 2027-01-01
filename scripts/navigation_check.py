"""Run relative navigation goals on a test BDS or score a run against server samples."""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict
import json
import math
from pathlib import Path
import time
from uuid import UUID


DIRECTIONS = {"east": (1, 0), "south": (0, 1), "west": (-1, 0), "north": (0, -1)}
RADIUS = 2
SETTLE_S = 1.7
MAX_GAP_S = 0.25
STALL_S = 5
MOTION_BLOCKS = 0.5


def leg_spec(value):
    try:
        direction, blocks, seconds = value.split(":")
        distance, timeout = int(blocks), int(seconds)
        if direction in DIRECTIONS and distance > RADIUS and timeout > 0:
            return dict(direction=direction, distance=distance, timeout=timeout, ticks=20 * timeout)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected east|south|west|north:blocks:seconds with blocks > 2 and seconds > 0")


async def run(args, output):
    from endpilot import Client, NavigationRules, NearXZGoal

    def log(event, **data):
        print(json.dumps(dict(event=event, t=time.monotonic(), **data), allow_nan=False), file=output, flush=True)

    legs = args.leg or [leg_spec("east:16:35"), leg_spec("south:64:80")]
    rules = NavigationRules(max_digs=0, max_placements=0, vertical_radius=args.vertical_radius,
                            search_radius=args.search_radius, allow_parkour=not args.no_parkour,
                            prefer_feasible_ordinary=args.prefer_feasible_ordinary)
    log("run", legs=legs, radius=RADIUS, settle_s=SETTLE_S, rules=asdict(rules))
    bot = Client(args.name, offline_uuid=args.offline_uuid, offline_self_signed_id=args.offline_self_signed_id)
    index = 0
    t0 = None
    failed = False
    plans, invalidations, recovery_times = [], [], []

    def adopted(plan):
        plans.append((time.monotonic(), plan.status, len(plan.nodes)))

    def observe(event):
        if event.kind == "invalidated":
            invalidations.append((time.monotonic(), event.reason))
        elif event.kind == "recovery":
            recovery_times.append(time.monotonic())

    try:
        await bot.join_address(args.address, load_announced_terrain=True)
        await bot.wait_for_position_sync()
        await asyncio.sleep(2)
        mode = bot.game_mode.name if bot.game_mode is not None else None
        log("joined", protocol=bot.protocol.number, build=bot.reported_server_version, mode=mode)
        if mode != "SURVIVAL":
            raise RuntimeError("expected Survival mode")
        for index, leg in enumerate(legs, 1):
            plans, invalidations, recovery_times = [], [], []
            if bot.session_end or not bot.interaction_idle or (bot.health is not None and bot.health <= 0):
                raise RuntimeError("player disconnected, busy or dead")
            start = bot.feet_position
            if start is None:
                raise RuntimeError("missing start position")
            dx, dz = DIRECTIONS[leg["direction"]]
            goal = (math.floor(start[0]) + dx * leg["distance"], math.floor(start[2]) + dz * leg["distance"])
            log("launch", leg=index, feet=start, goal=goal)
            t0 = time.monotonic()
            receipt = await bot.navigate(NearXZGoal(goal, RADIUS), rules=rules, ticks=leg["ticks"],
                                         timeout=leg["timeout"], on_plan=adopted, on_event=observe)
            t1 = time.monotonic()
            log("result", leg=index, t0=t0, t1=t1, status=receipt.status, reason=receipt.reason,
                arrived=receipt.arrived, stop_confirmed=receipt.stop_confirmed, release_failure=receipt.release_failure,
                frames=receipt.frames, charged_ticks=receipt.charged_ticks, expanded=receipt.expanded,
                plans=plans, invalidations=invalidations, recovery_times=recovery_times)
            t0 = None
            failed |= not receipt.arrived
            await asyncio.sleep(SETTLE_S)
            health, idle = bot.health, bot.interaction_idle
            log("settled", leg=index, feet=bot.feet_position, health=health, idle=idle)
            if receipt.release_failure or receipt.edit_effect_unconfirmed or not idle or health is None or health <= 0:
                return 1
        return int(failed)
    except (Exception, asyncio.CancelledError) as exc:
        partial = {} if t0 is None else dict(t0=t0, plans=plans, invalidations=invalidations,
                                             recovery_times=recovery_times)
        log("exception", leg=index, kind=type(exc).__name__, detail=str(exc), **partial)
        raise
    finally:
        for skipped in range(index + 1, len(legs) + 1):
            log("skipped", leg=skipped)
        await bot.close()


def read_jsonl(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def server_samples(path):
    samples = []
    for row in read_jsonl(path):
        if (not isinstance(row, list) or len(row) != 6 or type(row[4]) is not bool
                or any(type(row[i]) not in (float, int) or not math.isfinite(row[i]) for i in (0, 1, 2, 3, 5))
                or (samples and row[0] <= samples[-1][0])):
            raise ValueError(f"expected increasing [time_s, x, y, z, on_ground, health] at sample {len(samples) + 1}")
        samples.append(row)
    return samples


def covered(samples, start, end):
    return bool(samples and samples[0][0] - start <= MAX_GAP_S and end - samples[-1][0] <= MAX_GAP_S
                and all(b[0] - a[0] <= MAX_GAP_S for a, b in zip(samples, samples[1:])))


def check_start(samples, start, feet):
    """Use only a recent server position from before the action could move the player."""
    before = next((s for s in reversed(samples) if s[0] <= start), None)
    if before is None or start - before[0] > MAX_GAP_S:
        return dict(server_start_confirmed=None)
    error = math.dist(before[1:4], feet)
    same_column = all(math.floor(before[i + 1]) == math.floor(feet[i]) for i in (0, 2))
    return dict(server_start=before[1:4], start_sample_t=before[0], start_error=round(error, 3),
                start_grounded=before[4], start_health=before[5],
                server_start_confirmed=same_column and error <= MOTION_BLOCKS and before[5] > 0)


def stalls(samples, start, recoveries):
    """Time each observed stationary interval and its first recovery event independently."""
    intervals = []
    i = 0
    while i < len(samples):
        j = i
        anchor = samples[i][0]
        detected = None
        while (j + 1 < len(samples) and samples[j + 1][0] - samples[j][0] <= MAX_GAP_S
               and math.dist(samples[i][1:4], samples[j + 1][1:4]) <= MOTION_BLOCKS):
            j += 1
            if detected is None and samples[j][0] - anchor >= STALL_S:
                detected = samples[j][0]
        if detected is not None:
            last = samples[j][0]
            resumed = samples[j + 1][0] if j + 1 < len(samples) and samples[j + 1][0] - last <= MAX_GAP_S else None
            # A probe can start after the last still sample but before the
            # first observed displacement. Never associate across a gap.
            recovery = next((t for t in recoveries or ()
                             if t >= anchor and (t <= last or resumed is not None and t < resumed)), None)
            intervals.append(dict(
                start_s=round(anchor - start, 3), end_s=round(last - start, 3),
                detected_s=round(detected - start, 3), detection_lag_s=round(detected - anchor - STALL_S, 3),
                recovery_observed=None if recoveries is None else recovery is not None,
                recovery_delay_s=None if recovery is None else round(recovery - anchor, 3),
                recovery_by_5s=None if recoveries is None else recovery is not None and recovery - anchor <= STALL_S,
                motion_resumed_s=None if resumed is None else round(resumed - start, 3)))
            i = j + 1
        else:
            i += 1
    return intervals


def observe_server(samples, goal, radius, start, end, settled, launch, recoveries):
    def distance(row):
        return math.dist((math.floor(row[1]), math.floor(row[3])), goal)

    active = [s for s in samples if start <= s[0] <= end]
    final = [] if settled is None else [s for s in samples if settled - 1.1 <= s[0] <= settled]
    stable = None
    if len(final) >= 7 and final[-1][0] - final[0][0] > 0.85 and covered(final, settled - 1.1, settled):
        stable = all(distance(s) <= radius and s[4] and s[5] > 0 for s in final)

    trailing = None
    if active and end - active[-1][0] <= MAX_GAP_S:
        last = active[-1]
        first = last
        for sample in reversed(active[:-1]):
            if first[0] - sample[0] > MAX_GAP_S or math.dist(sample[1:4], last[1:4]) >= 1:
                break
            first = sample
        trailing = round(last[0] - first[0], 3)

    intervals = stalls(active, start, recoveries)
    span = active[-1][0] - active[0][0] if active else 0.
    complete = covered(active, start, end)
    # A nominal five-second action can have only 4.9 s between measurements.
    # Do not extrapolate either endpoint or use the post-action wait.
    threshold = next((i for i, s in enumerate(active) if s[0] - start >= STALL_S), None)
    initial_covered = (threshold is not None and launch["server_start_confirmed"] is True
                       and covered(active[:threshold + 1], launch["start_sample_t"], start + STALL_S))
    first_move = None
    if launch["server_start_confirmed"]:
        first_move = next((s[0] - start for s in active
                           if math.dist(s[1:4], launch["server_start"]) > MOTION_BLOCKS), None)
    moved = first_move is not None and first_move <= STALL_S
    data = dict(active_covered=complete, active_samples=len(active), final_samples=len(final),
                first_5s_covered=initial_covered, moved_by_5s=moved if moved or initial_covered else None,
                first_motion_s=None if first_move is None else round(first_move, 3),
                server_endpoint_confirmed=stable, trailing_within_1_block_s=trailing,
                stall_coverage=complete and span >= STALL_S, active_span_s=round(span, 3),
                stalls_s=[[s["start_s"], s["end_s"]] for s in intervals], stall_details=intervals)
    if final or active:
        last = (final or active)[-1]
        data.update(server_end=last[1:4], last_sample_t=last[0], final_health=last[5],
                    remaining_column_distance=round(distance(last), 3))
        if "server_start" in launch:
            first = launch["server_start"]
            data["net_horizontal_displacement"] = round(math.hypot(first[0] - last[1], first[2] - last[3]), 3)
    return data


def score(index, leg, events, samples, radius):
    record = dict(leg=index, **leg, attempted="launch" in events, success=False, false_positive=None,
                  server_endpoint_confirmed=None)
    if "exception" in events:
        record["exception"] = events["exception"]
    if "launch" not in events:
        return dict(record, outcome="skipped" if "skipped" in events else "not_started")
    launch = events["launch"]
    result = events.get("result")
    settled = events.get("settled")
    finish = result or events.get("exception")
    record.update(goal=launch["goal"], client_start=launch["feet"])
    start = finish.get("t0", launch["t"]) if finish else launch["t"]
    origin = check_start(samples, start, launch["feet"])
    record.update(origin)
    if not finish:
        return dict(record, outcome="incomplete")
    end = finish.get("t1", finish["t"])
    recoveries = finish.get("recovery_times")
    record.update(duration_s=round(end - start, 3), plans=len(finish["plans"]),
                  invalidations=len(finish["invalidations"]),
                  recovery_recorded=recoveries is not None,
                  recovery_by_5s=None if recoveries is None else any(t - start <= STALL_S for t in recoveries),
                  recovery_s=[round(t - start, 3) for t in recoveries or ()])
    record.update(observe_server(samples, launch["goal"], radius, start, end, settled and settled["t"],
                                 origin, recoveries))
    if not result:
        return dict(record, outcome="exception")
    record.update({key: result[key] for key in ("status", "reason", "arrived", "release_failure",
                                                "stop_confirmed", "frames", "charged_ticks", "expanded")})
    confirmed = record["server_endpoint_confirmed"]
    if settled:
        record.update(client_end=settled["feet"], health=settled["health"], idle=settled["idle"])
    if not result["arrived"]:
        outcome = "client_failure"
    elif confirmed is None:
        outcome = "unverified"
    elif not confirmed:
        outcome = "false_positive"
    elif not settled["idle"] or settled["health"] is None or settled["health"] <= 0:
        outcome = "client_unsettled"
    elif origin["server_start_confirmed"] is None:
        outcome = "unverified_start"
    elif not origin["server_start_confirmed"]:
        outcome = "start_mismatch"
    else:
        outcome = "success"
    return dict(record, outcome=outcome, success=outcome == "success",
                endpoint_success=outcome in ("success", "unverified_start", "start_mismatch"),
                false_positive=None if confirmed is None else outcome == "false_positive")


def totals(records):
    attempts = [r for r in records if r["attempted"]]
    intervals = [s for r in attempts for s in r.get("stall_details", ())]
    return dict(planned=len(records), attempted=len(attempts),
                successes=sum(r["success"] for r in records),
                endpoint_successes=sum(r.get("endpoint_success", False) for r in attempts),
                unverified_starts=sum(r["server_start_confirmed"] is None for r in attempts),
                start_mismatches=sum(r["server_start_confirmed"] is False for r in attempts),
                outcomes=Counter(r["outcome"] for r in records),
                statuses=Counter(r["status"] for r in records if "status" in r),
                false_positives=sum(r["false_positive"] is True for r in records),
                unverified_arrivals=sum(r["outcome"] == "unverified" for r in records),
                recoveries=sum(len(r.get("recovery_s", [])) for r in records),
                legs_with_first_5s_coverage=sum(r.get("first_5s_covered", False) for r in attempts),
                legs_moved_by_5s=sum(r.get("moved_by_5s") is True for r in attempts),
                legs_without_motion_by_5s=sum(r.get("moved_by_5s") is False for r in attempts),
                legs_with_unknown_motion_by_5s=sum(r.get("moved_by_5s") is None for r in attempts),
                legs_with_stall_coverage=sum(r.get("stall_coverage", False) for r in attempts),
                stalls=len(intervals),
                stalls_with_recovery=sum(s["recovery_observed"] is True for s in intervals),
                stalls_with_recovery_by_5s=sum(s["recovery_by_5s"] is True for s in intervals),
                stalls_without_recovery=sum(s["recovery_observed"] is False for s in intervals),
                stalls_with_unknown_recovery=sum(s["recovery_observed"] is None for s in intervals),
                stall_time_s=round(sum(s["end_s"] - s["start_s"] for s in intervals), 3))


def compare(client, server):
    rows = iter(read_jsonl(client))
    manifest = next(rows, {})
    if manifest.get("event") != "run" or not manifest["legs"]:
        raise ValueError("missing run manifest")
    runs = [{} for _ in range(len(manifest["legs"]) + 1)]
    for event in rows:
        index = event.get("leg", 0)
        kind = event["event"]
        if not 0 <= index < len(runs) or kind == "run" or kind in runs[index]:
            raise ValueError("expected a single client run with unique events for each leg")
        runs[index][kind] = event
    samples = server_samples(server)
    records = [score(i, leg, runs[i], samples, manifest["radius"]) for i, leg in enumerate(manifest["legs"], 1)]
    by_distance = {d: totals([r for r in records if r["distance"] == d]) for d in {r["distance"] for r in records}}
    return dict(run=manifest, **runs[0], totals=totals(records), by_distance=by_distance, records=records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="join a Survival test server with an offline identity")
    runner.add_argument("address")
    runner.add_argument("--name", required=True)
    runner.add_argument("--offline-uuid", type=UUID)
    runner.add_argument("--offline-self-signed-id", type=UUID)
    runner.add_argument("--search-radius", type=int, default=8, help="horizontal radius of a single search window")
    runner.add_argument("--no-parkour", action="store_true", help="disable sprint parkour for the entire run")
    runner.add_argument("--vertical-radius", type=int, default=16, help="vertical search radius in blocks (default 16)")
    runner.add_argument("--prefer-feasible-ordinary", action="store_true", help="try verified ordinary routes first")
    runner.add_argument("--leg", action="append", type=leg_spec, metavar="DIRECTION:BLOCKS:SECONDS",
                        help="repeat in order, defaults to east:16:35 then south:64:80")
    runner.add_argument("--output", type=Path, required=True)
    reporter = commands.add_parser("compare", help="compare client and server JSONL without joining a server")
    reporter.add_argument("client", type=Path)
    reporter.add_argument("server", type=Path)
    reporter.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        if (args.offline_uuid is None) != (args.offline_self_signed_id is None):
            parser.error("pass both offline identifiers or neither")
        if args.search_radius < 1:
            parser.error("--search-radius must be positive")
        if args.vertical_radius < 0:
            parser.error("--vertical-radius must be nonnegative")
        with args.output.open("x", encoding="utf-8") as output:
            return asyncio.run(run(args, output))

    report = compare(args.client, args.server)
    data = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            print(data, file=output)
    else:
        print(data)
    return int(not all(r["success"] for r in report["records"]))


if __name__ == "__main__":
    raise SystemExit(main())
