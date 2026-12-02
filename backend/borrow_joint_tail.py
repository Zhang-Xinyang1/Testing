"""Repair the resource tail of a delivery gain unlocked by one borrow exception."""

from collections import Counter, defaultdict
from heapq import nsmallest
from itertools import islice
from time import perf_counter
from typing import NamedTuple

from borrow_rules import HOUR, grace_evidence
from cp_delivery import Edit, _apply_edit
from cp_reassignment import DAY_MS, MINUTE_MS, ScheduleGraph, _wip_protection
from lot_delivery_repair import RepairSearch
from schedule_ranking import graph_rank
from suffix_card_repair import successor_card_savings

SEED_BUDGET = 16
ROOT_BUDGET = 1
TAIL_BUDGET = 7000
POSITION_BUDGET = 4_000_000
GROUP_NOMINATION_BUDGET = 100_000
PHASES = (
    ("group", 1600, 320, 10),
    ("platform", 500, 500, 3),
    ("gaps", 1200, 200, 18),
    ("blockers", 1400, 280, 18),
    ("second-blockers", 1200, 280, 18),
    ("swaps", 2200, 650, 18),
    ("card", 16, 16, 1),
)


class Handoff(NamedTuple):
    lot_key: str
    op_index: int
    source: int
    old_ready: float
    ready: float
    latest: float
    wait_after: float
    wafer: float


def handoff_targets(graph, before, after, resource):
    """Require the appointment change to straddle an optimistic delivery bound."""
    targets = []
    for lot, route in graph.lot_routes:
        if min(after.end[route[-1]], before.end[route[-1]]) < graph.cutoff:
            continue
        idx = len(route) - 1
        while idx >= 0 and graph.operations[route[idx]].kind == "qtime":
            idx -= 1
        if idx < 1:
            continue
        key = route[idx]
        op = graph.operations[key]
        if op.kind != "cp" or graph.assigned[key] != resource:
            continue
        tail = sum(graph.operations[k].processing for k in route[idx + 1 :])
        latest = graph.cutoff - op.processing - tail
        new, old = after.end[route[idx - 1]], before.end[route[idx - 1]]
        if new < latest <= old:
            targets.append(
                Handoff(
                    lot["key"],
                    op.task["opIndex"],
                    resource,
                    old,
                    new,
                    latest,
                    tail,
                    lot["wafer"],
                )
            )
    return targets


def _name(graph, key):
    return {
        field: graph.operations[key].task[field]
        for field in ("lotId", "lotKey", "step", "opIndex")
    }


def _placement(graph, source, dest, source_line, dest_line, moved, detail):
    chains = {source: source_line, dest: dest_line}
    assignments = {key: dest for key in moved} if source != dest else {}
    return Edit(chains, assignments, detail, ())


class TailSearch:
    def __init__(self, ctx, gap, original, target, witness):
        self.ctx, self.gap = ctx, gap
        self.original, self.target, self.witness = original, target, witness
        self.lot_cap, self.resource_cap, self.span_cap = (
            original.last,
            original.resource_end,
            original.reference.span,
        )
        self.required = {
            lot["key"]
            for lot, route in original.graph.lot_routes
            if original.reference.end[route[-1]] < original.graph.cutoff
        }
        self.required.add(target.lot_key)
        self.initial_bakes = {
            op.task["id"]: original.reference.begin[k]
            for k, op in enumerate(original.graph.operations)
            if op.kind == "bake" and len(op.task["lots"]) > 1
        }
        self.machine_type = original.graph.machines[target.source]["type"]
        self.counts, self.rejected = Counter(), Counter()
        self.position_budget = min(
            POSITION_BUDGET, max(120_000, len(original.graph.operations) * 1500)
        )
        self.tail_budget = min(
            TAIL_BUDGET, max(128, 45_000_000 // len(original.graph.operations))
        )
        self.phases = []

    def calibrate(self):
        locks, anchors, _ = _wip_protection(self.ctx)
        self.g = g = ScheduleGraph(self.ctx, self.gap, locks, anchors)
        self.counts["calibrationEvaluations"] += 1
        plan = g.calculate()
        if plan is None or any(
            start != op.task.get("blockStart", op.task["start"])
            or end != (op.task["release"] if op.kind == "bake" else op.task["end"])
            for op, start, end in zip(g.operations, plan.begin, plan.end)
        ):
            self.rejected["reference-graph-mismatch"] += 1
            return None
        self.search = RepairSearch(g, plan, 0)
        self.lanes = [
            i
            for i, m in enumerate(g.machines)
            if m["type"] == self.machine_type and i not in locks and m["available"]
        ]
        self.lot_ops = {
            k: (lot, route, i)
            for lot, route in g.lot_routes
            for i, k in enumerate(route)
            if g.operations[k].kind == "cp"
        }
        self.protected = {
            route[-1] for lot, route in g.lot_routes if lot["key"] in self.required
        }
        self.trigger = next(
            (
                k
                for k in self.lot_ops
                if g.operations[k].task["lotKey"] == self.witness["lotKey"]
                and g.operations[k].task["opIndex"] == self.witness["opIndex"]
            ),
            None,
        )
        if self.trigger is None:
            self.rejected["missing-borrow-trigger"] += 1
            return None
        return plan

    def check_position(self):
        if self.counts["positionsChecked"] >= self.position_budget:
            return False
        self.counts["positionsChecked"] += 1
        return True

    def ready(self, plan, key):
        prev = self.search.previous[key]
        return plan.end[prev] if prev is not None else self.g.release[key]

    def finish_at(self, cur, key, machine, prev):
        g = self.g
        op = g.operations[key]
        anchor = g.cp_anchors.get(machine)
        resource = g.machines[machine]
        if prev is not None:
            state, free = g.operations[prev].state, cur.end[prev]
        elif anchor:
            free, state = anchor
        else:
            free, state = g.start, (resource["initialRecipe"], resource["initialCard"])
        prep = sum(
            g.setup(
                state,
                op.state,
                prev is None and not anchor and g.initial_empty[resource["id"]],
            )[1:]
        )
        duration = prep + op.processing
        return (
            self.gap(
                resource["_blocks"], max(self.ready(cur, key), free), duration, True
            )
            + duration,
            prep,
        )

    def trial(self, edit, phase, card=None):
        g = self.g
        prior = _apply_edit(g, edit)
        if card:
            key, value = card
            op = g.operations[key]
            g.operations[key] = op._replace(state=(op.state[0], value))
        metric = "seedEvaluations" if phase == "handoff" else "tailEvaluations"
        self.counts[metric] += 1
        try:
            plan = g.calculate()
            if plan is None:
                self.rejected["cycle-or-fixed-resource"] += 1
                return None
            if not self.original.aggregate and (plan.monthly > self.original.monthly or plan.whole > self.original.whole):
                self.rejected["changeovers"] += 1
                return None
            if not self.original.aggregate and (self.original.baseline - plan.completed or any(
                plan.end[k] >= g.cutoff for k in self.protected
            )):
                self.rejected["protected-month-delivery"] += 1
                return None
            record = next(
                row
                for row in self.ctx["borrows"]
                if row["id"] == self.witness["borrowId"]
            )
            trigger = g.operations[self.trigger]
            task = dict(
                trigger.task, machine=g.machines[g.assigned[self.trigger]]["id"]
            )
            if (
                grace_evidence(
                    record,
                    task,
                    self.witness["nominalStart"],
                    self.witness["nominalEnd"],
                    plan.end[self.trigger] - trigger.processing,
                    plan.end[self.trigger],
                )
                != self.witness
            ):
                self.rejected["borrow-witness-changed"] += 1
                return None
            return plan, self.rank(plan, phase)
        finally:
            if card:
                g.operations[key] = op
            _apply_edit(g, prior)

    def rank(self, plan, phase):
        g = self.g
        if self.original.aggregate:
            return tuple(-value for value in graph_rank(g, plan))
        lanes = [
            max((plan.end[k] for k in g.chains[i]), default=g.start) for i in self.lanes
        ]
        lot_ends = [plan.end[route[-1]] for _, route in g.lot_routes]
        last = max(lot_ends)
        resource_end = self.search.last_resource_end(plan)
        peak = (
            max(
                0,
                last - self.lot_cap,
                resource_end - self.resource_cap,
                plan.span - self.span_cap,
            )
            / MINUTE_MS
        )
        load = sum(lanes) / MINUTE_MS
        penalty = (
            sum(max(0, end - self.resource_cap) for end in lanes)
            + 0.5 * sum(max(0, end - self.lot_cap) for end in lot_ends)
        ) / MINUTE_MS + peak
        if phase == "group":
            return (bool(peak), round(penalty, 3), round(peak, 3), plan.whole, load)
        if phase == "platform":
            return (bool(peak), penalty, peak, plan.monthly, plan.whole)
        return (
            bool(peak),
            round(penalty, 6),
            round(peak, 6),
            plan.monthly,
            plan.whole,
            load,
        )

    def apply(self, edit, card=None):
        _apply_edit(self.g, edit)
        if card:
            key, value = card
            op = self.g.operations[key]
            op.task["card"] = value
            self.g.operations[key] = op._replace(state=(op.state[0], value))

    def seed_options(self, plan):
        g = self.g
        target = next(
            (
                k
                for k, (lot, _, _) in self.lot_ops.items()
                if lot["key"] == self.target.lot_key
                and g.operations[k].task["opIndex"] == self.target.op_index
            ),
            None,
        )
        if target is None:
            return []
        source = self.target.source
        origin = g.chains[source]
        origin_pos = origin.index(target)
        incoming = defaultdict(list)
        for left, right in sorted(g.edges):
            incoming[right].append(left)

        def lane_times(lanes):
            ends = {}
            in_lanes = {key for lane in lanes.values() for key in lane}
            heads = dict.fromkeys(lanes, 0)
            while len(ends) < len(in_lanes):
                progress = False
                for machine, lane in lanes.items():
                    pos = heads[machine]
                    if pos == len(lane):
                        continue
                    key = lane[pos]
                    if any(k in in_lanes and k not in ends for k in incoming[key]):
                        continue
                    temp = g.machines[machine]
                    anchor = g.cp_anchors.get(machine)
                    if pos:
                        free, state = (
                            ends[lane[pos - 1]],
                            g.operations[lane[pos - 1]].state,
                        )
                    else:
                        free, state = anchor or (
                            g.start,
                            (temp["initialRecipe"], temp["initialCard"]),
                        )
                    ready = max(
                        g.release[key],
                        free,
                        *(ends.get(k, plan.end[k]) for k in incoming[key]),
                    )
                    empty = not pos and not anchor and g.initial_empty[temp["id"]]
                    op = g.operations[key]
                    duration = op.processing + sum(g.setup(state, op.state, empty)[1:])
                    ends[key] = (
                        self.gap(temp["_blocks"], ready, duration, True) + duration
                    )
                    heads[machine] += 1
                    progress = True
                if not progress:
                    return None
            return ends

        candidates = []
        target_state = g.operations[target].state
        target_lot = self.lot_ops[target][0]["key"]
        for dest, lane in enumerate(g.chains[: len(g.machines)]):
            if dest == source or not self.search.can_run(target, dest):
                continue
            donors = []
            for pos, next_key in enumerate(lane):
                if not pos:
                    continue
                if not self.check_position():
                    return candidates
                prev = lane[pos - 1]
                if g.operations[prev].state == target_state:
                    donors.append(prev)
                if (
                    plan.end[prev] >= self.target.latest
                    or plan.end[next_key] < self.target.ready - 3 * DAY_MS
                ):
                    continue
                for donor in [key for key in reversed(donors[-5:]) if key != prev][:4]:
                    if (
                        self.counts["donorPositionsChecked"] >= 1024
                        or self.counts["jointPositionsChecked"] >= 384
                    ):
                        return candidates
                    if self.lot_ops[donor][0]["key"] == target_lot:
                        continue
                    self.counts["donorPositionsChecked"] += 1
                    donor_end, _ = self.finish_at(plan, donor, dest, prev)
                    pure = max(self.target.ready, donor_end)
                    w = g.machines[dest]["_blocks"]
                    if (
                        self.gap(w, pure, g.operations[target].processing, True)
                        >= self.target.latest
                    ):
                        continue
                    for size in range(3):
                        if self.counts["jointPositionsChecked"] >= 384:
                            return candidates
                        self.counts["jointPositionsChecked"] += 1
                        returned = lane[pos : pos + size]
                        if len(returned) != size or any(
                            k == self.trigger or not self.search.can_run(k, source)
                            for k in returned
                        ):
                            continue
                        left = origin[:origin_pos] + returned + origin[origin_pos + 1 :]
                        right = (
                            [k for k in lane[:pos] if k != donor]
                            + [donor, target]
                            + lane[pos + size :]
                        )
                        static = lane_times({source: left, dest: right})
                        trigger_end = static.get(self.trigger) if static else None
                        if (
                            trigger_end != self.witness["actualStart"]
                            or static[target] + self.target.wait_after >= g.cutoff
                        ):
                            continue
                        risks = set()
                        delayed = 0
                        for key, end in static.items():
                            lot, route, _ = self.lot_ops[key]
                            delay = max(0, end - plan.end[key])
                            if (
                                route[-1] in self.protected
                                and plan.end[route[-1]]
                                < g.cutoff
                                <= plan.end[route[-1]] + delay
                            ):
                                risks.add(lot["key"])
                            if key not in (target, donor, *returned):
                                delayed += delay
                        over = sum(
                            max(0, static[seq[-1]] - self.resource_cap)
                            for seq in (left, right)
                            if seq
                        )
                        loss = sum(self.search.lots[k]["wafer"] for k in risks)
                        order = (loss, over, delayed, size, plan.end[donor], dest, pos)
                        detail = {
                            "target": _name(g, target),
                            "donor": _name(g, donor),
                            "returned": [_name(g, k) for k in returned],
                            "fromMachine": g.machines[source]["id"],
                            "toMachine": g.machines[dest]["id"],
                        }
                        edit = Edit(
                            {source: left, dest: right},
                            {target: dest, **dict.fromkeys(returned, source)},
                            detail,
                            order,
                        )
                        candidates.append(edit)
        return candidates

    def seed(self, plan):
        best = None
        for edit in sorted(self.seed_options(plan), key=lambda e: e.order)[
            :SEED_BUDGET
        ]:
            tested = self.trial(edit, "handoff")
            if tested is None:
                continue
            result, rank = tested
            score = (
                -sum(result.completed.values()),
                result.monthly,
                result.whole,
                rank[2],
                len(edit.assignments),
                edit.order,
            )
            if self.original.aggregate:
                score = (*rank, len(edit.assignments), edit.order)
            if best is None or score < best[0]:
                best = score, edit, result
        if best:
            _, edit, result = best
            self.apply(edit)
            self.g.apply(result)
            self.phases.append(
                {
                    "phase": "handoff",
                    "actions": [edit.detail],
                    "after": self.metrics(result),
                }
            )
            return result
        return None

    def metrics(self, plan):
        return {
            "completedWafers": sum(plan.completed.values()),
            "changeovers": plan.monthly,
            "wholeScheduleChangeovers": plan.whole,
            "occupiedThrough": plan.span,
            "lastLotEnd": max(plan.end[r[-1]] for _, r in self.g.lot_routes),
            "lastResourceEnd": self.search.last_resource_end(plan),
        }

    def group_options(self, cur):
        g, cut = self.g, self.g.cutoff
        seen = set()
        for source in self.lanes:
            line = g.chains[source]
            for pos, key in enumerate(line):
                if cur.begin[key] < cut:
                    continue
                state = g.operations[key].state
                for size in (1, 2, 3):
                    moved = line[pos : pos + size]
                    if len(moved) != size or any(
                        g.operations[k].state != state or cur.begin[k] < cut
                        for k in moved
                    ):
                        break
                    remainder = line[:pos] + line[pos + size :]
                    old_prev = line[pos - 1] if pos else None
                    old_next = line[pos + size] if pos + size < len(line) else None
                    old_edge = self.edges_removed(old_prev, key, old_next)
                    for dest in self.lanes:
                        if not all(self.search.can_run(k, dest) for k in moved):
                            continue
                        dest_line = remainder if dest == source else g.chains[dest]
                        for index, prev in enumerate(dest_line, 1):
                            if not self.check_position():
                                return
                            if cur.end[prev] < cut - 12 * HOUR:
                                continue
                            following = (
                                dest_line[index] if index < len(dest_line) else None
                            )
                            same = (
                                g.operations[prev].state == state
                                or following is not None
                                and g.operations[following].state == state
                            )
                            critical = cur.end[key] > self.resource_cap - 18 * HOUR
                            if not same and not (
                                critical
                                and (
                                    following is None
                                    or cur.end[prev] > self.resource_cap - 36 * HOUR
                                )
                            ):
                                continue
                            if following is not None and any(
                                self.lot_ops[k][0] is self.lot_ops[following][0]
                                and self.lot_ops[k][2] > self.lot_ops[following][2]
                                for k in moved
                            ):
                                continue
                            if source == dest and index == pos:
                                continue
                            delta = self.edges_removed(prev, key, following) - old_edge
                            if not self.original.aggregate and delta > max(0, self.original.whole - cur.whole):
                                continue
                            priority = (
                                delta,
                                -int(same),
                                max(0, cur.end[prev] - cur.begin[key]),
                                -cur.end[moved[-1]],
                                -size,
                            )
                            if source != dest:
                                signature = (source, dest, pos, size, index)
                            elif index < pos:
                                signature = (source, dest, index, pos, pos + size)
                            else:
                                signature = (
                                    source,
                                    dest,
                                    pos,
                                    pos + size,
                                    index + size,
                                )
                            if signature in seen:
                                continue
                            if len(seen) >= GROUP_NOMINATION_BUDGET:
                                self.counts["groupNominationLimitReached"] += 1
                                return
                            seen.add(signature)
                            self.counts["groupNominations"] += 1
                            dest_new = dest_line[:index] + moved + dest_line[index:]
                            yield priority, self.move(
                                source, dest, remainder, dest_new, moved, prev
                            ), None

    def edges_removed(self, prev, key, following):
        def edge(left, right):
            return int(
                left is not None
                and right is not None
                and self.g.operations[left].state != self.g.operations[right].state
            )

        return edge(prev, key) + edge(key, following) - edge(prev, following)

    def move(self, source, dest, source_line, dest_line, moved, prev):
        g = self.g
        detail = {
            "moved": [_name(g, k) for k in moved],
            "fromMachine": g.machines[source]["id"],
            "toMachine": g.machines[dest]["id"],
            "after": _name(g, prev) if prev is not None else None,
        }
        return _placement(g, source, dest, source_line, dest_line, moved, detail)

    def platform_options(self, cur):
        g, cut = self.g, self.g.cutoff
        for key, op in enumerate(g.operations):
            if (
                op.kind != "cp"
                or cur.end[key] < cut - 14 * DAY_MS
                or g.assigned[key] not in self.lanes
            ):
                continue
            lot, route, _ = self.lot_ops[key]
            if len(lot["allowedTypes"]) < 2:
                continue
            source = g.assigned[key]
            ready = self.ready(cur, key)
            remainder = [k for k in g.chains[source] if k != key]
            options = []
            for dest, machine in enumerate(g.machines):
                if machine["type"] == self.machine_type or not self.search.can_run(
                    key, dest
                ):
                    continue
                lane = g.chains[dest]
                for pos in range(len(lane) + 1):
                    if not self.check_position():
                        return
                    prev = lane[pos - 1] if pos else None
                    next_key = lane[pos] if pos < len(lane) else None
                    anchor = g.cp_anchors.get(dest)
                    free = (
                        cur.end[prev]
                        if prev is not None
                        else anchor[0]
                        if anchor
                        else g.start
                    )
                    if (
                        free < cur.begin[key] - 4 * DAY_MS
                        and next_key is not None
                        and cur.begin[next_key] < ready
                    ):
                        continue
                    end, prep = self.finish_at(cur, key, dest, prev)
                    if not self.original.aggregate and end >= cut and route[-1] in self.protected:
                        continue
                    impact = (
                        0 if next_key is None else max(0, end - cur.begin[next_key])
                    )
                    options.append(
                        ((impact, prep, abs(end - cur.end[key])), dest, pos, prev)
                    )
            for priority, dest, pos, prev in sorted(options)[:55]:
                lane = g.chains[dest]
                yield priority, self.move(
                    source,
                    dest,
                    remainder,
                    lane[:pos] + [key] + lane[pos:],
                    [key],
                    prev,
                ), None

    def gap_options(self, cur, trace_blockers):
        g, cut = self.g, self.g.cutoff
        must_move = self.late_cp(cur)
        scan = (
            self.with_blockers(cur, must_move, 15 * MINUTE_MS)
            if trace_blockers
            else None
        )
        for source in self.lanes:
            source_line = g.chains[source]
            for key in source_line:
                if (
                    cur.begin[key] < cut - DAY_MS
                    or scan is not None
                    and key not in scan
                ):
                    continue
                op = g.operations[key]
                _, route, _ = self.lot_ops[key]
                ready = self.ready(cur, key)
                remainder = [k for k in source_line if k != key]
                for dest in self.lanes:
                    if not self.search.can_run(key, dest):
                        continue
                    lane = remainder if source == dest else g.chains[dest]
                    for pos, prev in enumerate(lane, 1):
                        if not self.check_position():
                            return
                        following = lane[pos] if pos < len(lane) else None
                        free = cur.end[prev]
                        limit = (
                            cur.begin[following]
                            if following is not None
                            else self.resource_cap
                        )
                        if free < cut - 2 * DAY_MS:
                            continue
                        if trace_blockers:
                            if (
                                free >= cur.end[key]
                                or following is not None
                                and cur.end[following] < ready - 20 * HOUR
                            ):
                                continue
                        elif free >= cur.begin[key] or limit - free < 100 * MINUTE_MS:
                            continue
                        end, prep = self.finish_at(cur, key, dest, prev)
                        if end >= cur.end[key]:
                            continue
                        delta = (
                            0
                            if following is None
                            else sum(
                                g.setup(op.state, g.operations[following].state)[1:]
                            )
                            - sum(cur.prep[following][2:])
                        )
                        over = max(0, end - limit + delta)
                        if over > (1800 if trace_blockers else 240) * MINUTE_MS:
                            continue
                        new_line = lane[:pos] + [key] + lane[pos:]
                        if source == dest and new_line == source_line:
                            continue
                        gain = cur.end[key] - end
                        if trace_blockers:
                            priority = (
                                key not in must_move,
                                -(cur.end[route[-1]] - self.lot_cap) / 3
                                - min(gain, DAY_MS)
                                + over / 3,
                                -cur.end[key],
                                prep,
                            )
                        else:
                            priority = (
                                bool(over),
                                -min(op.processing, gain) + over,
                                -max(0, cur.end[source_line[-1]] - self.resource_cap),
                                prep - sum(cur.prep[key][2:]),
                                -cur.end[key],
                            )
                        yield priority, self.move(
                            source, dest, remainder, new_line, [key], prev
                        ), None

    def late_cp(self, cur):
        return {
            key
            for _, route in self.g.lot_routes
            if cur.end[route[-1]] > self.lot_cap
            for key in route
            if key in self.lot_ops
        }

    def with_blockers(self, cur, targets, slack):
        scan = set(targets)
        for resource in self.lanes:
            lane = self.g.chains[resource]
            scan.update(
                left
                for left, right in zip(lane, lane[1:])
                if right in targets and cur.begin[right] - cur.end[left] < slack
            )
        return scan

    def swap_options(self, cur):
        g, cut = self.g, self.g.cutoff
        critical = self.late_cp(cur)
        impacted = self.with_blockers(cur, critical, HOUR)
        seen = set()
        for source in self.lanes:
            source_line = g.chains[source]
            for pos, key in enumerate(source_line):
                if not pos or key not in impacted or cur.end[key] < cut - DAY_MS:
                    continue
                route = self.lot_ops[key][1]
                for dest in self.lanes:
                    dest_line = g.chains[dest]
                    for other_pos, peer in enumerate(dest_line):
                        if not self.check_position():
                            return
                        if (
                            not other_pos
                            or peer in route
                            or cur.end[peer] < cut - DAY_MS
                            or abs(cur.begin[key] - cur.begin[peer]) > 3 * DAY_MS
                        ):
                            continue
                        pair = min(key, peer), max(key, peer)
                        if pair in seen:
                            continue
                        seen.add(pair)
                        if not self.search.can_run(
                            key, dest
                        ) or not self.search.can_run(peer, source):
                            continue
                        # Rank by the two insertion positions. The complete graph checks calendars and downstream release.
                        end1, prep1 = self.swap_estimate(
                            cur, key, dest_line[other_pos - 1]
                        )
                        end2, prep2 = self.swap_estimate(
                            cur, peer, source_line[pos - 1]
                        )
                        priority = (
                            key not in critical,
                            max(0, end1 - cur.end[key]) + max(0, end2 - cur.end[peer]),
                            end1 - cur.end[key],
                            prep1 + prep2,
                        )
                        left = source_line[:]
                        right = left if source == dest else dest_line[:]
                        left[pos], right[other_pos] = peer, key
                        detail = {
                            "first": _name(g, key),
                            "second": _name(g, peer),
                            "fromMachine": g.machines[source]["id"],
                            "toMachine": g.machines[dest]["id"],
                        }
                        yield priority, Edit(
                            {source: left, dest: right},
                            {key: dest, peer: source},
                            detail,
                            (),
                        ), None

    def swap_estimate(self, cur, key, prev):
        g = self.g
        op = g.operations[key]
        prep = sum(g.setup(g.operations[prev].state, op.state)[1:])
        return max(self.ready(cur, key), cur.end[prev]) + prep + op.processing, prep

    def card_options(self, cur):
        g = self.g
        frontier = {
            route[-1] for _, route in g.lot_routes if cur.end[route[-1]] > self.lot_cap
        }
        frontier.update(
            k
            for k, op in enumerate(g.operations)
            if op.kind != "qtime" and cur.end[k] + op.cooldown > self.resource_cap
        )
        incoming = defaultdict(list)
        for left, right in sorted(g.edges):
            incoming[right].append((left, cur.end[left]))
        for lane in g.chains:
            for left, right in zip(lane, lane[1:]):
                incoming[right].append(
                    (left, cur.end[left] + g.operations[left].cooldown)
                )
        chain = set(frontier)
        while frontier:
            right = frontier.pop()
            for left, release in incoming[right]:
                if left not in chain and release == cur.begin[right]:
                    chain.add(left)
                    frontier.add(left)
        for machine, line in enumerate(g.chains[: len(g.machines)]):
            if machine in g.locked_cp:
                continue
            for pos, (key, nxt) in enumerate(zip(line, line[1:])):
                if not self.check_position():
                    return
                if key not in chain and nxt not in chain:
                    continue
                first, second = g.operations[key], g.operations[nxt]
                prior = cur.prep[key][0]
                empty = (
                    not pos
                    and machine not in g.cp_anchors
                    and g.initial_empty[g.machines[machine]["id"]]
                )
                savings = successor_card_savings(
                    g, machine, prior, first.state, second.state, empty
                )
                if savings is not None:
                    detail = {
                        "operation": _name(g, key),
                        "successor": _name(g, nxt),
                        "machine": g.machines[machine]["id"],
                        "fromCard": first.state[1],
                        "toCard": second.state[1],
                        "savedMinutes": sum(savings) / MINUTE_MS,
                    }
                    yield (-sum(savings), key), Edit({}, {}, detail, ()), (
                        key,
                        second.state[1],
                    )

    def phase_options(self, phase, cur):
        if phase == "group":
            return self.group_options(cur)
        if phase == "platform":
            return self.platform_options(cur)
        if phase == "swaps":
            return self.swap_options(cur)
        if phase == "card":
            return self.card_options(cur)
        return self.gap_options(cur, phase != "gaps")

    def refine(self):
        for phase, budget, width, rounds in PHASES:
            started = perf_counter()
            cur = self.calibrate()
            if cur is None:
                return None
            if self.strict(cur):
                return cur
            count = self.counts.copy()
            actions = []
            before = self.metrics(cur)
            for _ in range(rounds):
                available = min(
                    width,
                    budget
                    - (self.counts["tailEvaluations"] - count["tailEvaluations"]),
                    self.tail_budget - self.counts["tailEvaluations"],
                )
                if (
                    available <= 0
                    or self.counts["positionsChecked"] >= self.position_budget
                ):
                    break
                options = self.phase_options(phase, cur)
                if phase != "platform":
                    options = nsmallest(available, options, key=lambda row: row[0])
                best, score = None, self.rank(cur, phase)
                for _, edit, card in islice(options, available):
                    trial = self.trial(edit, phase, card)
                    if trial is not None and trial[1] < score:
                        candidate, score = trial
                        best = candidate, edit, card
                if best is None:
                    break
                cur, edit, card = best
                self.apply(edit, card)
                actions.append({**edit.detail, "after": self.metrics(cur)})
                if (self.strict(cur) if self.original.aggregate else not score[0]):
                    break
            self.g.apply(cur)
            self.phases.append(
                {
                    "phase": phase,
                    "before": before,
                    "after": self.metrics(cur),
                    "actions": actions,
                    **dict(self.counts - count),
                    "runtimeMs": round((perf_counter() - started) * 1000, 2),
                }
            )
            if self.strict(cur):
                return cur
            if self.counts["tailEvaluations"] >= self.tail_budget:
                break
        self.rejected["protected-end-not-recovered"] += 1
        return None

    def strict(self, plan):
        if self.original.aggregate:
            return graph_rank(self.g, plan) > self.original.reference_rank
        if self.rank(plan, "card")[0]:
            return False
        return all(
            plan.begin[key] == self.initial_bakes[op.task["id"]]
            for key, op in enumerate(self.g.operations)
            if op.kind == "bake" and op.task["id"] in self.initial_bakes
        )

    def run(self):
        started = perf_counter()
        plan = self.calibrate()
        seed = self.seed(plan) if plan is not None else None
        result = (
            (seed if self.strict(seed) else self.refine()) if seed is not None else None
        )
        report = {
            "triggered": True,
            "applied": result is not None,
            "target": self.target._asdict(),
            "tailBudget": self.tail_budget,
            "positionBudget": self.position_budget,
            "seedBudget": SEED_BUDGET,
            "phases": self.phases,
            "rejected": dict(self.rejected),
            "extraFullDecodes": 0,
            "runtimeMs": round((perf_counter() - started) * 1000, 2),
            **dict(self.counts),
        }
        if result is not None:
            report["after"] = self.metrics(result)
        elif seed is None:
            report["skipReason"] = "no-protected-lot-handoff"
        else:
            report["skipReason"] = "protected-end-not-recovered"
        return report, result
