"""Test small calendar changes around one planned borrow at a time."""

from collections import Counter, defaultdict
from copy import deepcopy
from bisect import bisect_left
from math import isfinite
from time import perf_counter
from typing import NamedTuple

from borrow_rules import HOUR, grace_evidence, observed_cp_task, observed_lots
from borrow_joint_tail import ROOT_BUDGET, TailSearch, handoff_targets
from cp_delivery import Edit, _apply_edit
from cp_exchange import _elapsed, _metrics
from cp_reassignment import ScheduleGraph, _wip_protection
from input_rules import parse_datetime
from lot_delivery_repair import RepairSearch

GRAPH_BUDGET = 16
MAX_CHECKS = 480
NEARBY_JOBS = 3


class Proposal(NamedTuple):
    resource: int
    record: dict
    witness: dict
    node: int | None
    edit: Edit
    blocks: list
    scope: str


def _after_removing(blocks, old, new=None):
    result = blocks[:]
    if old not in result:
        return None
    result.remove(old)
    if new is not None:
        result.append(new)
    return sorted(result)


def _plan_candidates(graph, search, counts):
    g, plan = graph, search.reference
    appointments = defaultdict(list)
    for row in g.ctx["borrows"]:
        if row["status"] == "on-time":
            appointments[row["eqp"]].append(row)
    released_by_state = defaultdict(list)
    for key, op in enumerate(g.operations):
        if op.kind == "cp" and search.lots[op.task["lotKey"]]["complete"] >= g.cutoff:
            previous = search.previous[key]
            ready = max(
                g.release[key], plan.end[previous] if previous is not None else g.start
            )
            released_by_state[op.state].append((ready, key))
    for rows in released_by_state.values():
        rows.sort()
    for resource, machine in enumerate(g.machines):
        if resource in g.locked_cp or not machine["available"]:
            continue
        chain = g.chains[resource]
        clocks = [plan.begin[node] for node in chain]
        for borrow in appointments[machine["id"]]:
            counts["appointmentsExamined"] += 1
            if borrow["req"].get("executed") or borrow["status"] != "on-time":
                counts["immutableAppointments"] += 1
                continue
            nominal, old_end = borrow["start"], borrow["end"]
            blocks = _after_removing(machine["_blocks"], [nominal, old_end])
            if blocks is None:
                counts["missingNominalReservation"] += 1
                continue
            index = bisect_left(clocks, old_end)
            prior = chain[index - 1] if index else None
            anchor = g.cp_anchors.get(resource)
            state = (
                g.operations[prior].state
                if prior is not None
                else anchor[1]
                if anchor
                else (machine["initialRecipe"], machine["initialCard"])
            )
            free = (
                plan.end[prior]
                if prior is not None
                else anchor[0]
                if anchor
                else g.start
            )
            empty = prior is None and not anchor and g.initial_empty[machine["id"]]
            for position in range(index, min(len(chain), index + NEARBY_JOBS)):
                if counts["positionsChecked"] >= MAX_CHECKS:
                    return
                counts["positionsChecked"] += 1
                node = chain[position]
                op = g.operations[node]
                if not search.can_run(node, resource):
                    continue
                previous = search.previous[node]
                # For alternate slots, do not put an operation ahead of an unexpired step of its own route.
                if previous is not None and previous in chain[index:position]:
                    counts["routeOrderRejected"] += 1
                    continue
                ready = max(
                    g.release[node],
                    plan.end[previous] if previous is not None else g.start,
                )
                preparation = sum(g.setup(state, op.state, empty)[1:])
                length = preparation + op.processing
                begin = g.gap(blocks, max(ready, free), length, True)
                pure, finish = begin + preparation, begin + length
                witness = grace_evidence(
                    borrow, op.task, nominal, old_end, pure, finish
                )
                if witness is None:
                    reason = (
                        "pure-processing-not-in-progress"
                        if not pure < nominal < finish
                        else "remainder-or-time-evidence"
                    )
                    counts[reason] += 1
                    continue
                if g.gap(blocks, finish, borrow["duration"], True) != finish:
                    counts["followingFixedOccupancy"] += 1
                    continue
                new_chain = (
                    chain
                    if position == index
                    else [
                        *chain[:index],
                        node,
                        *chain[index:position],
                        *chain[position + 1 :],
                    ]
                )
                candidate_blocks = sorted(
                    [*blocks, [witness["actualStart"], witness["actualEnd"]]]
                )
                counts[
                    "sameQueueEligible"
                    if position == index
                    else "alternateQueueEligible"
                ] += 1
                edit = Edit({resource: new_chain}, {}, {}, (node,))
                yield Proposal(
                    resource,
                    borrow,
                    witness,
                    node,
                    edit,
                    candidate_blocks,
                    "same-queue" if position == index else "nearby-same-machine-slot",
                )
            # The same mounted state offers a causal cross-machine opportunity without a new setup.
            # Work already due after the month is screened against its actual upstream release.
            for ready, node in released_by_state[state]:
                if ready >= nominal:
                    break
                if counts["alternateResourcePositionsChecked"] >= MAX_CHECKS:
                    break
                counts["alternateResourcePositionsChecked"] += 1
                source = g.assigned[node]
                if (
                    source == resource
                    or source in g.locked_cp
                    or plan.begin[node] < nominal
                    or not search.can_run(node, resource)
                ):
                    continue
                op = g.operations[node]
                preparation = sum(g.setup(state, op.state, empty)[1:])
                length = preparation + op.processing
                begin = g.gap(blocks, max(ready, free), length, True)
                finish = begin + length
                witness = grace_evidence(
                    borrow,
                    dict(op.task, machine=machine["id"]),
                    nominal,
                    old_end,
                    begin + preparation,
                    finish,
                )
                if witness is None or finish >= plan.end[node]:
                    continue
                if g.gap(blocks, finish, borrow["duration"], True) != finish:
                    counts["followingFixedOccupancy"] += 1
                    continue
                candidate_blocks = sorted(
                    [*blocks, [witness["actualStart"], witness["actualEnd"]]]
                )
                edit = Edit(
                    {
                        resource: [*chain[:index], node, *chain[index:]],
                        source: [key for key in g.chains[source] if key != node],
                    },
                    {node: resource},
                    {},
                    (node,),
                )
                counts["alternateResourceEligible"] += 1
                yield Proposal(
                    resource,
                    borrow,
                    witness,
                    node,
                    edit,
                    candidate_blocks,
                    "same-state-alternate-machine",
                )


def _wip_candidates(graph, counts, unverified):
    by_machine = {machine["id"]: i for i, machine in enumerate(graph.machines)}
    data = graph.ctx["data"]
    sources = observed_lots(data)
    for record in graph.ctx["borrows"]:
        request = record["req"]
        if (
            record["status"] != "cancel"
            or request.get("executed")
            or not request.get("start")
        ):
            continue
        resource = by_machine.get(record["eqp"])
        if resource is None:
            continue
        machine = graph.machines[resource]
        if not machine["available"]:
            continue
        nominal = parse_datetime(request["start"]).timestamp() * 1000
        active = [
            w
            for w in machine["wip"]
            if parse_datetime(w["start"]).timestamp() * 1000
            <= nominal
            < parse_datetime(w["end"]).timestamp() * 1000
        ]
        for wip in active:
            task = observed_cp_task(
                wip, sources.get(wip["lotKey"]), data.get("flows", {})
            )
            witness = (
                None
                if task is None
                else grace_evidence(
                    record,
                    task,
                    nominal,
                    nominal + record["duration"],
                    task["start"],
                    task["end"],
                )
            )
            if witness is None:
                reasons = (
                    "pure-evidence-missing"
                    if task is None or task["timePerWafer"] is None
                    else "pure-window-or-remainder"
                )
                unverified.append(
                    {
                        "borrowId": record["id"],
                        "lotId": wip["lotId"],
                        "machine": record["eqp"],
                        "reason": reasons,
                    }
                )
                counts["fixedWipNotEligible"] += 1
                continue
            if (
                graph.gap(
                    machine["_blocks"], witness["actualStart"], record["duration"], True
                )
                != witness["actualStart"]
            ):
                counts["followingFixedOccupancy"] += 1
                continue
            updated = sorted(
                [*machine["_blocks"], [witness["actualStart"], witness["actualEnd"]]]
            )
            counts["fixedWipEligible"] += 1
            yield Proposal(
                resource,
                record,
                witness,
                None,
                Edit({}, {}, {}, ()),
                updated,
                "fixed-wip",
            )


def _format_metrics(search, plan, last):
    result = _metrics(plan.completed, plan.monthly, plan.whole, last, plan.span)
    result["lastResourceEnd"] = search.last_resource_end(plan)
    return result


def _commit_proposal(graph, proposal, plan):
    machine = graph.machines[proposal.resource]
    record = proposal.record
    old = [proposal.witness["nominalStart"], proposal.witness["nominalEnd"]]
    new = [proposal.witness["actualStart"], proposal.witness["actualEnd"]]
    restored = record["status"] == "cancel"
    reserved = (
        sorted([*machine["reserved"], new])
        if restored
        else _after_removing(machine["reserved"], old, new)
    )
    if reserved is None:
        return False
    machine["reserved"], machine["_blocks"] = reserved, proposal.blocks
    record.update(
        start=new[0],
        end=new[1],
        status="delayed",
        delay=new[0] - old[0],
        grace=proposal.witness,
        reserved=True,
    )
    if restored:
        record.pop("reason", None)
        record.pop("suggestion", None)
        machine["borrows"].append(record)
        machine["borrowMs"] += record["duration"]
    else:
        machine["borrows"] = [
            record if row["id"] == record["id"] else row for row in machine["borrows"]
        ]
    _apply_edit(graph, proposal.edit)
    graph.apply(plan)
    return True


def _joint_candidate(ctx, gap, search, nomination):
    _, proposal, seed_plan, target, selected = nomination
    isolated = deepcopy(ctx)
    locked, anchors, _ = _wip_protection(isolated)
    graph = ScheduleGraph(isolated, gap, locked, anchors)
    record = next(
        row for row in isolated["borrows"] if row["id"] == proposal.record["id"]
    )
    if not _commit_proposal(graph, proposal._replace(record=record), seed_plan):
        return (
            None,
            {
                "triggered": True,
                "applied": False,
                "skipReason": "missing-nominal-reservation",
            },
            None,
        )
    stage = TailSearch(isolated, gap, search, target, proposal.witness)
    report, plan = stage.run()
    if plan is None:
        return None, report, None
    report["after"]["resourceCalendarEnd"] = max(
        [
            report["after"]["lastResourceEnd"],
            *(end for r in stage.g.resources for _, end in r["_blocks"]),
        ]
    )
    old_completions = {
        lot["key"]: search.reference.end[route[-1]]
        for lot, route in search.graph.lot_routes
    }
    entered = [
        {
            "lotId": lot["id"],
            "lotKey": lot["key"],
            "ppn": lot["prod"],
            "wafer": lot["wafer"],
            "oldComplete": old_completions[lot["key"]],
            "complete": plan.end[route[-1]],
        }
        for lot, route in stage.g.lot_routes
        if plan.end[route[-1]] < stage.g.cutoff <= old_completions[lot["key"]]
    ]
    displaced = []
    old_starts = {
        (op.task["lotKey"], op.task["opIndex"]): search.reference.begin[i]
        for i, op in enumerate(search.graph.operations)
        if op.kind == "cp"
    }
    for key in stage.g.chains[proposal.resource]:
        task = stage.g.operations[key].task
        before = old_starts[task["lotKey"], task["opIndex"]]
        if plan.begin[key] > before:
            displaced.append(
                {
                    "lotId": task["lotId"],
                    "lotKey": task["lotKey"],
                    "step": task["step"],
                    "originalBlockStart": before,
                    "candidateBlockStart": plan.begin[key],
                }
            )
    old_bakes = {
        op.task["id"]: search.reference.begin[i]
        for i, op in enumerate(search.graph.operations)
        if op.kind == "bake"
    }
    report["selected"] = {
        **selected,
        "after": report["after"],
        "rejected": [],
        "displacedLotsOnMachine": displaced,
        "predictedBakeClockChanges": sum(
            plan.begin[i] != old_bakes[op.task["id"]]
            for i, op in enumerate(stage.g.operations)
            if op.kind == "bake"
        ),
    }
    report["newMonthLots"] = entered
    report["deliveryGainsByPpn"] = dict(plan.completed - search.baseline)
    return isolated, report, plan


def repair_borrow_grace(ctx, gap, *, budget=GRAPH_BUDGET, validate_joint=None):
    started = perf_counter()
    report = {
        "applied": False,
        "enabled": True,
        "evaluationBudget": budget,
        "positionBudget": MAX_CHECKS,
        "graphEvaluations": 0,
        "calibrationEvaluations": 0,
        "extraFullDecodes": 0,
        "positionsChecked": 0,
    }
    if budget < 2:
        return dict(
            report,
            skipReason="borrow-grace-budget-exhausted",
            runtimeMs=_elapsed(started),
        )
    if any(not isfinite(l["complete"]) or not l["routeTasks"] for l in ctx["lots"]):
        return dict(report, skipReason="incomplete-route", runtimeMs=_elapsed(started))
    if not any(not row["req"].get("executed") for row in ctx["borrows"]):
        return dict(
            report, skipReason="no-planned-appointments", runtimeMs=_elapsed(started)
        )
    locked, anchors, wip = _wip_protection(ctx)
    if wip["unsupported"]:
        return dict(report, skipReason="unresolved-wip", runtimeMs=_elapsed(started))
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    report["graphBuildMs"] = _elapsed(started)
    clock = perf_counter()
    reference = graph.calculate()
    report.update(calibrationEvaluations=1, calibrationMs=_elapsed(clock))
    if reference is None or any(
        begin != op.task.get("blockStart", op.task["start"])
        or end != (op.task["release"] if op.kind == "bake" else op.task["end"])
        for op, begin, end in zip(graph.operations, reference.begin, reference.end)
    ):
        return dict(
            report, skipReason="reference-graph-mismatch", runtimeMs=_elapsed(started)
        )
    search = RepairSearch(graph, reference, budget - 1)
    report["before"] = _format_metrics(search, reference, search.last)
    report["after"] = dict(report["before"])
    old_month = {
        route[-1]
        for _, route in graph.lot_routes
        if reference.end[route[-1]] < graph.cutoff
    }
    occupancy_end = max(
        [
            search.resource_end,
            *(end for r in graph.resources for _, end in r["_blocks"]),
        ]
    )
    report["before"]["resourceCalendarEnd"] = occupancy_end
    report["after"]["resourceCalendarEnd"] = occupancy_end
    counts = Counter()
    clock = perf_counter()
    unverified = []
    proposals = [
        *_wip_candidates(graph, counts, unverified),
        *_plan_candidates(graph, search, counts),
    ]
    report.update(counts, generationMs=_elapsed(clock))
    report["unverifiedFixedWip"] = unverified
    priority = {
        "fixed-wip": 0,
        "same-queue": 1,
        "same-state-alternate-machine": 2,
        "nearby-same-machine-slot": 3,
    }
    proposals.sort(
        key=lambda p: (
            priority[p.scope],
            p.witness["remainingMinutes"],
            p.witness["nominalStart"],
            p.witness["borrowId"],
            p.node if p.node is not None else -1,
        )
    )
    attempts, winner, nominations = [], None, []
    rejected = Counter()
    for p in proposals[: budget - 1]:
        machine = graph.machines[p.resource]
        original = machine["_blocks"]
        machine["_blocks"] = p.blocks
        edit = p.edit
        try:
            trial = search.trial(edit, "borrow-two-wafer-grace")
        finally:
            machine["_blocks"] = original
        if search.routes:
            _, last, gain, failures = search.assess(trial)
        else:
            last, gain, failures = (
                graph.start,
                0,
                ["cycle-or-frozen-resource"] if trial is None else [],
            )
        metrics = None
        delayed = []
        if trial is not None:
            if p.node is not None:
                node = p.node
                task = dict(graph.operations[node].task, machine=machine["id"])
                proof = grace_evidence(
                    p.record,
                    task,
                    p.witness["nominalStart"],
                    p.witness["nominalEnd"],
                    trial.end[node] - graph.operations[node].processing,
                    trial.end[node],
                )
                if proof != p.witness:
                    failures.append("recalculated-pure-window")
            elif any(
                trial.begin[k] < p.witness["actualEnd"]
                and trial.end[k] > p.witness["actualStart"]
                for k in graph.chains[p.resource]
            ):
                failures.append("fixed-cp-calendar-overlap")
            if not search.aggregate and any(trial.end[old] >= graph.cutoff for old in old_month):
                failures.append("previous-month-lot-exit")
            if not search.aggregate and p.scope != "fixed-wip" and p.witness["actualEnd"] > occupancy_end:
                failures.append("calendar-end-boundary")
            metrics = _format_metrics(search, trial, last)
            if search.aggregate:
                from schedule_ranking import graph_rank

                if not search.improves(trial) and not (p.scope == "fixed-wip" and
                        graph_rank(graph, trial) == search.reference_rank):
                    failures.append("overall-objective")
            elif not (
                gain > 0
                or p.scope == "fixed-wip"
                or trial.monthly < search.monthly
                or trial.whole < search.whole
                or last < search.last
                or trial.span < reference.span
                or metrics["lastResourceEnd"] < search.resource_end
            ):
                failures.append("no-protected-improvement")
            unchanged_end = max(
                [
                    metrics["lastResourceEnd"],
                    *(
                        end
                        for i, r in enumerate(graph.resources)
                        for _, end in (p.blocks if i == p.resource else r["_blocks"])
                    ),
                ]
            )
            metrics["resourceCalendarEnd"] = unchanged_end
            for moved in edit.chains.get(p.resource, graph.chains[p.resource]):
                if trial.begin[moved] > reference.begin[moved]:
                    op = graph.operations[moved].task
                    delayed.append(
                        {
                            "lotId": op["lotId"],
                            "lotKey": op["lotKey"],
                            "step": op["step"],
                            "originalBlockStart": reference.begin[moved],
                            "candidateBlockStart": trial.begin[moved],
                        }
                    )
        attempt = {
            **p.witness,
            "displacedLotsOnMachine": delayed,
            "displacedAppointments": [],
            "searchScope": p.scope,
            "after": metrics,
            "rejected": failures,
            "predictedBakeClockChanges": sum(
                trial.begin[i] != reference.begin[i]
                for i, op in enumerate(graph.operations)
                if op.kind == "bake"
            )
            if trial is not None
            else None,
        }
        attempts.append(attempt)
        rejected.update(failures)
        if (
            p.scope == "same-queue"
            and trial is not None
            and set(failures) <= {"no-protected-improvement", "end-boundary", "overall-objective"}
        ):
            for target in handoff_targets(graph, reference, trial, p.resource):
                priority = (
                    -target.wafer,
                    -(target.old_ready - target.ready),
                    target.latest,
                )
                nominations.append((priority, p, trial, target, attempt))
        if not failures:
            score = (
                -gain,
                trial.monthly,
                trial.whole,
                last,
                metrics["lastResourceEnd"],
                trial.span,
                p.witness["remainingMinutes"],
            )
            if winner is None or score < winner[0]:
                winner = score, p, edit, trial, attempt
    report.update(
        graphEvaluations=search.report["graphEvaluations"],
        graphEvaluationMs=round(search.graph_seconds * 1000, 2),
        rejected=dict(rejected),
        attempts=attempts,
    )
    for nomination in sorted(nominations, key=lambda row: row[0])[:ROOT_BUDGET]:
        improved, joint, plan = _joint_candidate(ctx, gap, search, nomination)
        report["jointTail"] = joint
        if improved is not None:
            gain = sum(plan.completed.values()) - sum(search.baseline.values())
            result = joint["after"]
            score = (
                -gain,
                plan.monthly,
                plan.whole,
                result["lastLotEnd"],
                result["lastResourceEnd"],
                plan.span,
                nomination[1].witness["remainingMinutes"],
            )
            if winner is not None and score >= winner[0]:
                joint.update(applied=False, skipReason="ordinary-borrow-preferred")
                continue
            if validate_joint is not None and not validate_joint(improved, joint):
                joint.update(applied=False, skipReason="joint-final-audit-failed")
                continue
            ctx.clear()
            ctx.update(improved)
            return dict(
                report,
                applied=True,
                solutionStage="borrow-joint-tail-repair",
                after=joint["after"],
                selected=joint["selected"],
                newMonthLots=joint["newMonthLots"],
                lostMonthLots=[],
                deliveryGainsByPpn=joint["deliveryGainsByPpn"],
                runtimeMs=_elapsed(started),
            )
    if not nominations:
        report["jointTail"] = {
            "triggered": False,
            "applied": False,
            "skipReason": "no-causal-month-end-handoff",
        }
    if winner is None:
        reason = (
            "no-protected-borrow-improvement" if proposals else "no-two-wafer-window"
        )
        return dict(report, skipReason=reason, runtimeMs=_elapsed(started))
    _, p, _, plan, selected = winner
    if not _commit_proposal(graph, p, plan):
        return dict(
            report,
            skipReason="missing-nominal-reservation",
            runtimeMs=_elapsed(started),
        )
    entered = [
        {
            "lotId": lot["id"],
            "lotKey": lot["key"],
            "ppn": lot["prod"],
            "wafer": lot["wafer"],
            "oldComplete": reference.end[route[-1]],
            "complete": plan.end[route[-1]],
        }
        for lot, route in graph.lot_routes
        if plan.end[route[-1]] < graph.cutoff <= reference.end[route[-1]]
    ]
    report.update(
        applied=True,
        solutionStage="borrow-two-wafer-grace",
        after=selected["after"],
        selected=selected,
        newMonthLots=entered,
        lostMonthLots=[],
        deliveryGainsByPpn=dict(plan.completed - search.baseline),
        runtimeMs=_elapsed(started),
    )
    return report
