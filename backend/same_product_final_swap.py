"""Swap equal-state final CP queue positions to rescue a late Lot."""

from collections import Counter, defaultdict
from itertools import combinations, islice
import math
import time

from changeovers import CHANGE_TYPES
from cp_delivery import Edit, _apply_edit
from cp_exchange import _elapsed, _metrics
from cp_reassignment import MINUTE_MS, ScheduleGraph, _wip_protection
from lot_delivery_repair import RepairSearch
from schedule_ranking import graph_rank

MAX_PAIR_CHECKS = 768
MAX_CANDIDATES = 4


def _original_times(graph):
    begin = [op.task.get("blockStart", op.task["start"]) for op in graph.operations]
    end = [
        op.task["release"] if op.kind == "bake" else op.task["end"]
        for op in graph.operations
    ]
    return begin, end


def _compatible(graph, lot, key, resource):
    op = graph.operations[key]
    machine = graph.machines[resource]
    return (
        resource not in graph.locked_cp
        and machine["available"]
        and machine["type"] in lot["allowedTypes"]
        and all(op.state)
        and graph.card_allowed(op.state[1], resource)
        and (machine["id"], op.state[0]) not in graph.banned
    )


def _project_slot(graph, loc, end, incoming, occupant, preceding_end=None):
    _, route, idx = incoming
    _, other_route, other_idx = occupant
    key, slot = route[idx], other_route[other_idx]
    machine, pos = loc[slot]
    lane = graph.chains[machine]
    res = graph.machines[machine]
    previous = (
        end[lane[pos - 1]] if pos else graph.cp_anchors.get(machine, (graph.start,))[0]
    )
    if preceding_end is not None:
        previous = preceding_end
    ready = max(graph.release[key], end[route[idx - 1]] if idx else graph.start)
    task = graph.operations[slot].task
    setup = task["start"] - task["blockStart"]
    length = graph.operations[key].processing + setup
    begin = graph.gap(res["_blocks"], max(ready, previous), length, True)
    finish = begin + length
    tail = sum(graph.operations[n].processing for n in route[idx + 1 :])
    return finish, finish + tail, lane[pos + 1] if pos + 1 < len(lane) else None


def _candidates(graph, end, counts):
    groups = defaultdict(list)
    loc = {
        key: (machine, index)
        for machine, lane in enumerate(graph.chains[: len(graph.machines)])
        for index, key in enumerate(lane)
    }
    for lot, route in graph.lot_routes:
        if end[route[-1]] < graph.cutoff:
            continue
        idx = next(
            (
                i
                for i in range(len(route) - 1, -1, -1)
                if graph.operations[route[i]].kind != "qtime"
            ),
            -1,
        )
        if idx < 0:
            continue
        key = route[idx]
        op = graph.operations[key]
        if op.kind != "cp" or not _compatible(graph, lot, key, loc[key][0]):
            continue
        group = (
            lot["prod"],
            op.task["opIndex"],
            op.task["step"],
            op.task.get("timePerWafer"),
            op.state,
        )
        groups[group].append((lot, route, idx))
        counts["eligibleLateLots"] += 1
    for rows in groups.values():
        rows.sort(key=lambda row: (end[row[1][-1]], -row[0]["wafer"], row[0]["key"]))
    pair_groups = sorted(
        (values for values in groups.values() if len(values) > 1),
        key=lambda values: end[values[0][1][-1]],
    )
    for group in pair_groups:
        for a, b in combinations(group, 2):
            if counts["pairsChecked"] >= MAX_PAIR_CHECKS:
                return
            counts["pairsChecked"] += 1
            aa, bb = a[1][a[2]], b[1][b[2]]
            ma, mb = loc[aa][0], loc[bb][0]
            if not (
                _compatible(graph, a[0], aa, mb) and _compatible(graph, b[0], bb, ma)
            ):
                continue
            if ma == mb and loc[aa][1] > loc[bb][1]:
                a, b, aa, bb = b, a, bb, aa
            placed_b = _project_slot(graph, loc, end, b, a)
            new_predecessor_end = placed_b[0] if placed_b[2] == bb else None
            placed_a = _project_slot(graph, loc, end, a, b, new_predecessor_end)
            gain = sum(
                row[0]["wafer"]
                for row, placed in ((a, placed_a), (b, placed_b))
                if placed[1] < graph.cutoff
            )
            if not gain:
                continue
            counts["predictedMonthGain"] += 1
            yield gain, (a, b), (aa, bb), (placed_a, placed_b), loc


def _successor_deadlines(graph, plan, resource_end, held):
    """Latest CP block starts from unchanged downstream routes, calendars and commitments."""
    previous = [dict() for _ in graph.operations]
    successors = [0] * len(previous)
    for left, right in graph.edges:
        previous[right][left] = 0
    for lane in graph.chains:
        for left, right in zip(lane, lane[1:]):
            previous[right][left] = graph.operations[left].cooldown
    for edges in previous:
        for left in edges:
            successors[left] += 1
    deadline = [
        plan.span if op.kind == "qtime" else resource_end - op.cooldown
        for op in graph.operations
    ]
    for lot, route in graph.lot_routes:
        last = route[-1]
        if lot["key"] in held:
            deadline[last] = min(deadline[last], plan.end[last])
        elif plan.end[last] < graph.cutoff:
            deadline[last] = min(
                deadline[last], math.nextafter(graph.cutoff, -math.inf)
            )
    frontier = [k for k, count in enumerate(successors) if not count]
    latest = [0] * len(previous)
    for key in frontier:
        op = graph.operations[key]
        resource = graph.assigned[key]
        if op.kind == "bake" or resource in graph.locked_cp:
            deadline[key] = min(deadline[key], plan.end[key])
        duration = plan.end[key] - plan.begin[key]
        at = deadline[key] - duration
        if resource is not None:
            for left, right in reversed(graph.resources[resource]["_blocks"]):
                if at < right and at + duration + op.cooldown > left:
                    at = left - duration - op.cooldown
        latest[key] = at
        for upstream, cooling in previous[key].items():
            deadline[upstream] = min(deadline[upstream], at - cooling)
            successors[upstream] -= 1
            if not successors[upstream]:
                frontier.append(upstream)
    return latest, len(frontier)


def _swap(graph, nodes, loc):
    a, b = nodes
    ma, ia = loc[a]
    mb, ib = loc[b]
    chains = {resource: graph.chains[resource][:] for resource in (ma, mb)}
    chains[ma][ia], chains[mb][ib] = b, a
    return Edit(chains, {a: mb, b: ma}, {}, nodes)


def _boundary_changes(graph, reference, plan, edit):
    changes = []
    for resource, lane in enumerate(graph.chains[: len(graph.machines)]):
        if resource in graph.locked_cp:
            continue
        for index, (previous, current) in enumerate(
            zip(lane, edit.chains.get(resource, lane))
        ):
            if not index and resource not in graph.cp_anchors:
                continue
            category = reference.prep[previous][1]
            if category not in CHANGE_TYPES:
                continue
            before, after = graph.operations[previous], graph.operations[current]
            old_start = reference.end[previous] - before.processing
            new_start = plan.end[current] - after.processing
            old_in_month = graph.start <= old_start < graph.cutoff
            new_in_month = graph.start <= new_start < graph.cutoff
            if old_in_month != new_in_month:
                changes.append(
                    {
                        "machine": graph.machines[resource]["id"],
                        "category": category,
                        "oldLotId": before.task["lotId"],
                        "oldStep": before.task["step"],
                        "oldStart": old_start,
                        "newLotId": after.task["lotId"],
                        "newStep": after.task["step"],
                        "newStart": new_start,
                        "oldInMonth": old_in_month,
                        "newInMonth": new_in_month,
                    }
                )
    return changes


def _preparation_minutes(graph, plan):
    return (
        sum(
            plan.end[k] - plan.begin[k] - op.processing
            for k, op in enumerate(graph.operations)
            if op.kind == "cp"
        )
        / MINUTE_MS
    )


def repair_same_product_swap(ctx, gap, *, budget, protected_lots=()):
    started = time.perf_counter()
    report = {
        "applied": False,
        "graphEvaluations": 0,
        "calibrationEvaluations": 0,
        "extraFullDecodes": 0,
        "pairBudget": MAX_PAIR_CHECKS,
        "pairsChecked": 0,
        "remainingGraphBudget": budget,
    }
    if budget < 2:
        return dict(
            report,
            skipReason="shared-graph-budget-exhausted",
            runtimeMs=_elapsed(started),
        )
    if not ctx["lots"] or any(
        not math.isfinite(lot["complete"]) or not lot["routeTasks"]
        for lot in ctx["lots"]
    ):
        return dict(report, skipReason="incomplete-route", runtimeMs=_elapsed(started))
    locked, anchors, wip = _wip_protection(ctx)
    if wip["unsupported"]:
        return dict(report, skipReason="unresolved-wip", runtimeMs=_elapsed(started))
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    report["graphBuildMs"] = _elapsed(started)
    clock = time.perf_counter()
    begin, end = _original_times(graph)
    counts = Counter()
    candidates = list(_candidates(graph, end, counts))
    report.update(counts, pairGenerationMs=_elapsed(clock))
    if not candidates:
        return dict(
            report, skipReason="no-predicted-swap-delivery", runtimeMs=_elapsed(started)
        )
    clock = time.perf_counter()
    reference = graph.calculate()
    report.update(calibrationEvaluations=1, calibrationMs=_elapsed(clock))
    budget = min(MAX_CANDIDATES, budget - 1)
    if reference is None or (begin, end) != (reference.begin, reference.end):
        return dict(
            report, skipReason="reference-graph-mismatch", runtimeMs=_elapsed(started)
        )
    search = RepairSearch(graph, reference, budget)
    report["before"] = _metrics(
        search.baseline, search.monthly, search.whole, search.last, reference.span
    )
    report["before"]["lastResourceEnd"] = search.resource_end
    report["before"]["wholeSchedulePreparationMinutes"] = _preparation_minutes(
        graph, reference
    )
    report["after"] = dict(report["before"])
    held = set(protected_lots)
    clock = time.perf_counter()
    latest, count = _successor_deadlines(graph, reference, search.resource_end, held)
    certified = []
    for gain, rows, keys, placed, loc in candidates:
        slack = [
            latest[next_key] - finish
            for finish, _, next_key in placed
            if next_key is not None and next_key not in keys
        ]
        if not search.aggregate and any(value < 0 for value in slack):
            continue
        score = (-gain, -min(slack, default=0), max(row[1] for row in placed), keys)
        certified.append((score, rows, keys, loc, placed))
    report.update(
        successorDeadlineNodes=count,
        successorDeadlineMs=_elapsed(clock),
        successorWindowRejected=len(candidates) - len(certified),
        evaluationBudget=budget,
    )
    monthly = {
        k: route[-1]
        for k, route in search.routes.items()
        if end[route[-1]] < graph.cutoff
    }
    ovens = [key for key, op in enumerate(graph.operations) if op.kind == "bake"]
    attempts = []
    selected = None
    for _, rows, keys, loc, placed in islice(
        sorted(certified, key=lambda item: item[0]), budget
    ):
        edit = _swap(graph, keys, loc)
        plan = search.trial(edit, "same-product-final-cp-swap")
        _, last, gain, failures = search.assess(plan)
        if plan is not None and search.aggregate and not search.improves(plan):
            failures.append('overall-objective')
        if plan is not None and not search.aggregate:
            if gain <= 0:
                failures.append("no-month-delivery-gain")
            if any(
                plan.end[node] >= graph.cutoff
                or (k in held and plan.end[node] != end[node])
                for k, node in monthly.items()
            ):
                failures.append("previous-month-lot")
            if any(
                plan.begin[node] != begin[node] or plan.end[node] != end[node]
                for _, route, index in rows
                for node in route[:index]
            ):
                failures.append("changed-target-prefix")
            if any(plan.begin[node] != begin[node] for node in ovens):
                failures.append("bake-time")
        attempt = {
            "lots": [r[0]["id"] for r in rows],
            "predictedFinish": [r[1] for r in placed],
            "rejected": failures,
        }
        attempts.append(attempt)
        if failures:
            continue
        score = graph_rank(graph, plan)
        if selected is None or score > selected[0]:
            selected = score, keys, edit, plan, last, placed
        if not search.aggregate:
            break
    if selected:
        _, keys, edit, plan, last, placed = selected
        adjustments = []
        for key, estimated in zip(keys, placed):
            op = graph.operations[key]
            nxt = estimated[2]
            adjustments.append(
                {
                    "action": "same-product-final-cp-swap",
                    "lotId": op.task["lotId"],
                    "lotKey": op.task["lotKey"],
                    "step": op.task["step"],
                    "opIndex": op.task["opIndex"],
                    "fromMachine": op.task["machine"],
                    "toMachine": graph.machines[edit.assignments[key]]["id"],
                    "beforeStart": op.task["start"],
                    "beforeEnd": end[key],
                    "afterEnd": plan.end[key],
                    "afterStart": plan.end[key] - op.processing,
                    "beforePreparationMinutes": (op.task["start"] - begin[key])
                    / MINUTE_MS,
                    "afterPreparationMinutes": (
                        plan.end[key] - op.processing - plan.begin[key]
                    )
                    / MINUTE_MS,
                    "slotSuccessorLot": graph.operations[nxt].task["lotId"]
                    if nxt is not None
                    else None,
                    "slotSuccessorWindowMinutes": (latest[nxt] - estimated[0])
                    / MINUTE_MS
                    if nxt is not None and nxt not in keys
                    else None,
                }
            )
        entered = [
            {
                "lotKey": k,
                "lotId": search.lots[k]["id"],
                "ppn": search.lots[k]["prod"],
                "wafer": search.lots[k]["wafer"],
                "oldComplete": end[route[-1]],
                "complete": plan.end[route[-1]],
            }
            for k, route in search.routes.items()
            if plan.end[route[-1]] < graph.cutoff <= end[route[-1]]
        ]
        report["monthlyChangeoverBoundaryChanges"] = _boundary_changes(
            graph, reference, plan, edit
        )
        _apply_edit(graph, edit)
        graph.apply(plan)
        report.update(
            applied=True,
            solutionStage="lot-same-product-final-cp-swap",
            newMonthLots=entered,
            lostMonthLots=[],
            deliveryGainsByPpn=dict(plan.completed - search.baseline),
            move={"adjustments": adjustments},
            after=_metrics(plan.completed, plan.monthly, plan.whole, last, plan.span),
        )
        report["after"]["lastResourceEnd"] = search.last_resource_end(plan)
        report["after"]["wholeSchedulePreparationMinutes"] = _preparation_minutes(
            graph, plan
        )
    report.update(
        graphEvaluations=search.report["graphEvaluations"],
        graphEvaluationMs=round(1000 * search.graph_seconds, 2),
        attempts=attempts,
        rejected=dict(
            Counter(reason for row in attempts for reason in row["rejected"])
        ),
        runtimeMs=_elapsed(started),
    )
    if not report["applied"]:
        report["skipReason"] = (
            "no-protected-swap-delivery-gain"
            if certified
            else "no-certified-swap-window"
        )
    return report
