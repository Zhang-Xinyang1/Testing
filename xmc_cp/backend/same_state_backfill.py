"""Create a same-Recipe/card finishing slot and backfill its first displaced CP."""

from bisect import bisect_left, bisect_right
from collections import defaultdict

from cp_delivery import Edit
from cp_reassignment import DAY_MS

MAX_CHECKS = 18_000
MAX_ANCHORS = 32
MAX_TARGETS = 12


class BackfillSlots:
    def __init__(self, search, placement, counts):
        self.search, self.g, self.plan = search, search.graph, search.reference
        self.placement, self.counts = placement, counts
        self.same_state = defaultdict(list)
        self.clocks = []
        for index, chain in enumerate(self.g.chains[:len(self.g.machines)]):
            self.clocks.append([self.plan.begin[key] for key in chain])
            for i, key in enumerate(chain[1:], 1):
                feeder = chain[i-1]
                if search.previous[key] == feeder and self.plan.end[key] < self.g.cutoff:
                    self.same_state[self.g.operations[key].state].append((index, i, key, feeder))

    def check(self, name):
        if self.counts['positionsChecked'] >= MAX_CHECKS:
            return False
        self.counts['positionsChecked'] += 1
        self.counts[name] += 1
        return True

    def ready(self, key):
        previous = self.search.previous[key]
        return max(self.g.release[key], self.plan.end[previous]) if previous is not None else self.g.release[key]

    def fit(self, key, resource, previous, ready):
        g = self.g
        op = g.operations[key]
        machine = g.machines[resource]
        anchor = g.cp_anchors.get(resource)
        if previous is not None:
            free, state = self.plan.end[previous], g.operations[previous].state
        elif anchor:
            free, state = anchor
        else:
            free, state = g.start, (machine['initialRecipe'], machine['initialCard'])
        empty = previous is None and not anchor and g.initial_empty[machine['id']]
        setup = sum(g.setup(state, op.state, empty)[1:])
        begin = g.gap(machine['_blocks'], max(ready, free), setup + op.processing, True)
        return self.placement(key, resource, begin + setup, begin + setup + op.processing, setup)

    def keep_successor(self, placed, following):
        if following is None:
            return True
        g, plan = self.g, self.plan
        op = g.operations[following]
        start = plan.end[following] - op.processing
        setup = sum(g.setup(g.operations[placed.node].state, op.state)[1:])
        begin = start - setup
        return (begin >= max(placed.end, self.ready(following)) and
                g.gap(g.machines[placed.resource]['_blocks'], begin, setup + op.processing, True) == begin)

    def route_limit(self, key):
        """Keep the vacated CP's next resource operation at its current block start."""
        g, plan = self.g, self.plan
        route = self.search.routes[g.operations[key].task['lotKey']]
        tail = route[route.index(key)+1:]
        duration = 0
        for following in tail:
            op = g.operations[following]
            if op.kind != 'qtime':
                return plan.begin[following] - duration
            duration += op.processing
        return plan.end[route[-1]] - duration

    def donors(self, key, anchor, target, excludes):
        g, plan = self.g, self.plan
        op = g.operations[key]
        ready = self.ready(key)
        latest = g.cutoff - self.search.suffix[anchor]
        for resource in range(len(g.machines)):
            if resource in excludes or not self.search.can_run(key, resource):
                continue
            chain, clocks = g.chains[resource], self.clocks[resource]
            first = max(0, bisect_left(clocks, max(ready, latest - 2 * DAY_MS)) - 1)
            last = bisect_right(clocks, latest - op.processing)
            for index in range(first, last):
                if not self.check('feederPositionsChecked'):
                    return
                victim = chain[index]
                if not self.search.can_run(victim, resource):
                    continue
                lot = self.search.lots[g.operations[victim].task['lotKey']]
                if lot['complete'] < g.cutoff or self.search.previous[victim] in (key, anchor, target.node):
                    continue
                preceding = chain[index-1] if index else None
                following = chain[index+1] if index+1 < len(chain) else None
                placed = self.fit(key, resource, preceding, ready)
                if (max(placed.end, target.end) >= latest or placed.end <= plan.begin[victim] or
                        placed.start - placed.setup >= plan.end[victim] or not self.keep_successor(placed, following)):
                    continue
                self.counts['feederSlots'] += 1
                yield resource, index, victim, placed

    def returns(self, key, excludes):
        g, plan = self.g, self.plan
        deadline = self.route_limit(key)
        ready = self.ready(key)
        for resource in range(len(g.machines)):
            if resource in excludes or not self.search.can_run(key, resource):
                continue
            chain, clocks = g.chains[resource], self.clocks[resource]
            first = max(0, bisect_left(clocks, max(ready, deadline - 2 * DAY_MS)) - 1)
            last = bisect_right(clocks, deadline)
            for index in range(first, last+1):
                if not self.check('backfillPositionsChecked'):
                    return
                preceding = chain[index-1] if index else None
                linked = chain[index] if index < len(chain) else None
                placed = self.fit(key, resource, preceding, ready)
                if placed.end <= deadline and self.keep_successor(placed, linked):
                    self.counts['feasibleBackfillSlots'] += 1
                    yield index, placed, deadline, linked


def _edit(slot, target, same, feeder, donor, victim, backfill, backfill_index, *, deadline, next_key):
    g = slot.g
    source = g.assigned[target.node]
    chains = {r: g.chains[r][:] for r in (source, target.resource, donor.resource, backfill.resource)}
    chains[source].remove(target.node)
    chains[target.resource][same - 1] = target.node
    chains[donor.resource][victim] = donor.node
    chains[backfill.resource].insert(backfill_index, backfill.node)
    difference = (-g.insertion_cost(chains[source], g.chains[source].index(target.node), target.node, source) +
                  sum(_replacement_cost(g, res, index, before, after)
                      for res,index,before,after in ((target.resource,same-1,feeder,target.node),
                                                      (donor.resource,victim,backfill.node,donor.node))) +
                  g.insertion_cost(g.chains[backfill.resource], backfill_index, backfill.node, backfill.resource))
    detail = {'sameStateSuccessor': g.operations[chains[target.resource][same]].task['lotId'],
              'sameStateSuccessorStep': g.operations[chains[target.resource][same]].task['step'],
              'backfillEarliestEnd': backfill.end, 'backfillLatestEnd': deadline,
              'backfillFollowingLot': g.operations[next_key].task['lotId'] if next_key is not None else None,
              'backfillFollowingStep': g.operations[next_key].task['step'] if next_key is not None else None,
              'estimatedWholeChangeoverDelta': difference}
    moves = (target, donor, backfill)
    return Edit(chains, {p.node:p.resource for p in moves}, detail, (next_key,))


def _replacement_cost(graph, resource, index, before, after):
    line = graph.chains[resource]
    remainder = line[:index] + line[index+1:]
    return (graph.insertion_cost(remainder, index, after, resource) -
            graph.insertion_cost(remainder, index, before, resource))


def backfill_candidates(search, targets, placement, counts):
    """Consider legal slack on three linked moves and verify promising ones on the native graph."""
    slot = BackfillSlots(search, placement, counts)
    g, plan = slot.g, slot.plan
    candidates = []
    for lot, prefix, tail, moves, lower in [target for target in targets if len(target[3]) == 1][:MAX_TARGETS]:
        key, = moves
        source = g.assigned[key]
        if not search.can_run(key, source):
            continue
        counts['targetsChecked'] += 1
        tail_after = search.suffix[key] - g.operations[key].processing
        ready = plan.end[prefix[-1]] + sum(g.operations[n].processing for n in tail[:tail.index(key)])
        matches = slot.same_state[g.operations[key].state]
        matches = sorted(matches, key=lambda v: (-plan.end[v[2]], v[0], v[1]))
        for resource, index, anchor, feeder in matches[:MAX_ANCHORS]:
            if not slot.check('sameStatePositionsChecked'):
                break
            if resource == source or not search.can_run(key, resource) or not search.can_run(feeder, resource):
                continue
            if g.operations[anchor].task['lotKey'] == lot['key']:
                continue
            anchor_lot = search.lots[g.operations[anchor].task['lotKey']]
            if anchor_lot['complete'] >= g.cutoff:
                continue
            line = g.chains[resource]
            previous = line[index-2] if index >= 2 else None
            target = slot.fit(key, resource, previous, ready)
            if (target.end + tail_after >= g.cutoff or target.end > plan.end[anchor] - g.operations[anchor].processing or
                    target.end <= plan.begin[feeder]):
                continue
            counts['targetSlots'] += 1
            for receiver, vindex, victim, donor in slot.donors(feeder, anchor, target, {source, resource}):
                for rindex, back, deadline, right in slot.returns(victim, {source, resource, receiver}):
                    edit = _edit(slot, target, index, feeder, donor, vindex, back, rindex, deadline=deadline, next_key=right)
                    if not search.aggregate and edit.detail['estimatedWholeChangeoverDelta'] > 0:
                        counts['estimatedChangeoverRejected'] += 1
                        continue
                    rank = (lot['complete'], edit.detail['estimatedWholeChangeoverDelta'],
                            max(donor.end, target.end), -(deadline-back.end), tuple(edit.assignments))
                    candidates.append((rank, edit, lot, prefix, tail, (target,donor,back), lower))
                    counts['proposedPaths'] += 1
    for row in sorted(candidates, key=lambda item:item[0]):
        yield row[1:]
