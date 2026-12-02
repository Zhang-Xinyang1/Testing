"""Replay minimum CP recipe covers as an offline necessary topology test."""

import argparse
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
from itertools import combinations
from math import ceil, comb, isfinite
from pathlib import Path
from time import monotonic

from run_exact_experiment import ROOT, file_sha256, read_json, sha256_json, write_json
from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import (
    _indices, _machine_masks, _machines, _processing_capacity, _recipe_occurrences, _required_work,
)
from input_rules import flow_product, resolve_wip, row_key
from platforms import normalize_platforms
from scheduler import DAY, MIN, _parse_route, input_fingerprint, parse_date


@dataclass(frozen=True)
class RecipeCovers:
    name: str
    carried: int
    lower: int
    masks: tuple
    signatures: tuple
    covers: tuple
    supports: tuple


@dataclass(frozen=True)
class CapacityWindow:
    area: int
    begin: int
    end: int
    capacity: int
    loads: tuple
    total_minimum: int
    total_maximum: int


def _recipe_covers(name, jobs, free, carried, group_masks):
    lower = _recipe_occurrences(jobs, free, carried, group_masks)['additionalMachinesLowerBound']
    masks = tuple(sorted({work.machines for work in jobs}))
    eligible = 0
    for mask in masks:
        eligible |= mask
    new = tuple(_indices(eligible & ~carried))
    if lower > len(new) or comb(len(new), lower) > 20_000:
        raise ValueError('Minimum recipe cover enumeration exceeds the audit size')
    capacities = [_processing_capacity(jobs, free, m) for m in range(len(free))]
    demand = sum(job.duration for job in jobs)
    compressed = defaultdict(list)
    for selected in combinations(new, lower):
        cover = carried | sum(1 << machine for machine in selected)
        intersections = tuple(cover & mask for mask in masks)
        if not all(intersections) or sum(capacities[m] for m in _indices(cover)) < demand:
            continue
        signature = tuple(mask if mask.bit_count() == 1 else 0 for mask in intersections)
        compressed[signature].append(cover)
    signatures = tuple(sorted(compressed))
    supports = [defaultdict(int) for mask in masks]
    for choice, signature in enumerate(signatures):
        for index, machine in enumerate(signature):
            if machine:
                supports[index][machine] |= 1 << choice
    return RecipeCovers(name, carried, lower, masks, signatures,
                        tuple(tuple(compressed[sig]) for sig in signatures), tuple(supports))


def _prepare(data):
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    horizon = ceil(data['meta']['days'] * DAY)
    machines, free = _machines(data, start, horizon)
    groups, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon, free, groups, eligibility)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    carried = defaultdict(int)
    for machine in _indices(used):
        observed = [row for row in machines[machine]['wip'] if parse_date(row['end']) >= start]
        if len(observed) != 1 or not observed[0].get('recipe') or parse_date(observed[0]['start']) >= start:
            raise ValueError('Expected a unique known pre-month CP WIP carry on each eligible machine')
        carried[observed[0]['recipe']] |= 1 << machine
    recipes = tuple(_recipe_covers(name, jobs, free, carried[name], tuple(groups.values()))
                    for name, jobs in sorted(work.items()))
    by_name = {recipe.name: index for index, recipe in enumerate(recipes)}
    by_class = [{mask: index for index, mask in enumerate(recipe.masks)} for recipe in recipes]
    pending = {recipe: deque(jobs) for recipe, jobs in work.items()}
    flows = data.get('flows') or {}
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    conditions = defaultdict(dict)
    for row_index, row in enumerate(data['lots']):
        if row_key(row_index) in excluded:
            continue
        route = []
        for step, recipe, _ in _parse_route(data, flow_product(row[0], row[1], flows)):
            if step.startswith('CP'):
                index = by_name[recipe]
                route.append((index, by_class[index][pending[recipe].popleft().machines]))
        for (source, first), (target, second) in combinations(route, 2):
            if source != target:
                conditions[source, target].setdefault((first, second), row_index)
    if any(pending.values()):
        raise ValueError('Route work and source Lot order disagree')
    return recipes, conditions, machines, carried, wafers, input_fingerprint(data), work, free, groups, used, horizon


def _capacity_windows(recipes, work, free, groups, used, horizon, extra_areas):
    machine_areas = {1 << index for index in _indices(used)}
    platforms = sorted(group & used for group in groups.values() if group & used)
    if any(area <= 0 or area & ~used for area in extra_areas):
        raise ValueError('Extra capacity areas must name eligible CP machines')
    # A group or group pair can be full while the third group retains free time.
    platform_areas = {sum(box) for count in (1, 2) for box in combinations(platforms, count)}
    areas = sorted(machine_areas | platform_areas | {used} | set(extra_areas))
    boundaries = tuple(range(7 * DAY, horizon, 7 * DAY))
    windows = [(0, horizon)]
    windows.extend((0, end) for end in boundaries)
    windows.extend((begin, horizon) for begin in boundaries)
    result = []
    for begin, end in windows:
        monthly = begin == 0 and end == horizon
        prep = REFERENCE_MINUTES * MIN if monthly else 0
        grouped = {}
        for recipe in recipes:
            mandatory = Counter()
            for job in work[recipe.name]:
                inside = max(0, job.duration - max(0, begin-job.release) - max(0, job.deadline-end))
                mandatory[job.machines] += inside
            grouped[recipe.name] = tuple((mask, duration) for mask, duration in mandatory.items() if duration)
        capacity_by_machine = [sum(max(0, min(end, right)-max(begin, left)) for left, right in windows)
                               for windows in free]
        for area in areas:
            capacity = sum(capacity_by_machine[m] for m in _indices(area))
            loads = []
            for recipe in recipes:
                required = grouped[recipe.name]

                def load(cover):
                    # Every eligible holder selected by this cover lies in this area.
                    pure = sum(duration for eligible, duration in required if not eligible & cover & ~area)
                    return pure + prep * (cover & ~recipe.carried & area).bit_count()

                # Compression must not overstate the necessary load of any raw cover in this signature.
                loads.append(tuple(min(map(load, covers)) for covers in recipe.covers))
            minimum = sum(map(min, loads))
            maximum = sum(map(max, loads))
            if maximum > capacity or area == used:
                result.append(CapacityWindow(area, begin, end, capacity, tuple(loads), minimum, maximum))
    ordinary = [row for row in result if row.begin == 0 and row.end == horizon or row.total_minimum > row.capacity]
    other = [row for row in result if row not in ordinary]
    other.sort(key=lambda row: Fraction(row.total_maximum, max(1, row.capacity)), reverse=True)
    return ordinary + other[:12]


def _precedence_rows(left, right, conditions):
    rows = [defaultdict(int) for _ in left.signatures]
    for first, second in conditions:
        for machine in left.supports[first].keys() & right.supports[second].keys():
            successor = right.supports[second][machine]
            for i in _indices(left.supports[first][machine]):
                rows[i][machine] |= successor
    return rows


def _edge_witness(left, right, source, target, machine, conditions):
    for (first, second), row in sorted(conditions.items()):
        if left.signatures[source][first] == right.signatures[target][second] == machine:
            return dict(sourceLotRow=row, before=left.name, after=right.name,
                        beforeEligibilityMask=left.masks[first], afterEligibilityMask=right.masks[second],
                        forcedMachineMask=machine)
    raise ValueError('Compiled conditional edge has no supporting source route')


def _compatibility(recipes, conditions):
    supports = {}
    counts = []
    for left_idx, right_idx in sorted({tuple(sorted(edge)) for edge in conditions}):
        left, right = recipes[left_idx], recipes[right_idx]
        direct = conditions.get((left_idx, right_idx), {})
        inverse = conditions.get((right_idx, left_idx), {})
        forward = _precedence_rows(left, right, direct)
        backward = _precedence_rows(left, right, ((b, a) for a, b in inverse))
        right_domain = (1 << len(right.signatures)) - 1
        allowed_from_left, allowed_from_right = [], [0] * len(right.signatures)
        example = None
        conflict_count = 0
        for i, (prior, reverse) in enumerate(zip(forward, backward)):
            prohibited = 0
            for machine in sorted(prior.keys() | reverse.keys()):
                after = prior.get(machine, 0)
                before = reverse.get(machine, 0)
                cycle = after & before
                bad = cycle | (after if right.carried & machine else 0) | (before if left.carried & machine else 0)
                prohibited |= bad
                if bad and example is None:
                    j = next(_indices(bad))
                    reason = ('opposite-route-orders' if cycle & (1 << j) else
                              'route-enters-carried-state-after-paid-block')
                    witness = []
                    if after & (1 << j):
                        witness.append(_edge_witness(left, right, i, j, machine, direct))
                    if before & (1 << j):
                        witness.append(_edge_witness(right, left, j, i, machine, inverse))
                    example = dict(machineIndex=machine.bit_length()-1, leftCover=left.covers[i][0],
                                   rightCover=right.covers[j][0], reason=reason, witnesses=witness)
            conflict_count += prohibited.bit_count()
            allowed = right_domain ^ prohibited
            allowed_from_left.append(allowed)
            for j in _indices(allowed):
                allowed_from_right[j] |= 1 << i
        if conflict_count:
            supports[left_idx, right_idx] = tuple(allowed_from_left)
            supports[right_idx, left_idx] = tuple(allowed_from_right)
            counts.append(dict(leftRecipe=left.name, rightRecipe=right.name, excludedSignatures=conflict_count,
                               example=example))
    return supports, counts


def arc_filter(domains, supports, neighbors, trace=None):
    queue = deque(supports)
    while queue:
        left, right = queue.popleft()
        before = domains[left]
        viable = sum(1 << choice for choice in _indices(before)
                     if supports[left, right][choice] & domains[right])
        if viable == before:
            continue
        domains[left] = viable
        if trace is not None:
            trace.append((left, right, before ^ viable))
        if not viable:
            return False
        queue.extend((neighbor, left) for neighbor in sorted(neighbors[left]) if neighbor != right)
    return True


def _topology(domains, recipes, conditions, carried):
    """Check only edges forced by every cover choice still present."""
    edges = defaultdict(set)
    for (left, right), requirements in conditions.items():
        for first, second in requirements:
            left_rows = recipes[left].supports[first]
            right_rows = recipes[right].supports[second]
            for machine in left_rows.keys() & right_rows.keys():
                if not (domains[left] & ~left_rows[machine] or domains[right] & ~right_rows[machine]):
                    edges[machine].add((left, right))
    for m, rows in edges.items():
        vertices = {vertex for edge in rows for vertex in edge}
        anchor = carried.get(m)
        if anchor in vertices:
            rows.update((anchor, vertex) for vertex in vertices if vertex != anchor)
    order = {}
    for machine, rows in sorted(edges.items()):
        outgoing = defaultdict(set)
        indegree = defaultdict(int)
        for left, right in sorted(rows):
            outgoing[left].add(right)
            indegree[left] += 0
            indegree[right] += 1
        available = deque(vertex for vertex, incoming in sorted(indegree.items()) if not incoming)
        sorted_vertices = []
        while available:
            left = available.popleft()
            sorted_vertices.append(left)
            for right in sorted(outgoing[left]):
                indegree[right] -= 1
                if not indegree[right]:
                    available.append(right)
        if len(sorted_vertices) != len(indegree):
            return None
        order[machine] = tuple(sorted_vertices)
    return order


def _search(initial, recipes, conditions, carries, supports, neighbors, node_cap, deadline, capacity_rows=()):
    @lru_cache(maxsize=100_000)
    def minimum(row_index, recipe_index, domain):
        weights = capacity_rows[row_index].loads[recipe_index]
        return min(weights[choice] for choice in _indices(domain))

    def capacity_profile(domains):
        profile = []
        for i, row in enumerate(capacity_rows):
            minima = tuple(minimum(i, recipe, domain) for recipe, domain in enumerate(domains))
            total = sum(minima)
            if total > row.capacity:
                return None
            profile.append((minima, total))
        return profile

    pending = [initial.copy()]
    visited = cycles = energy_prunes = 0
    while pending and visited < node_cap and monotonic() < deadline:
        domains = pending.pop()
        visited += 1
        if not arc_filter(domains, supports, neighbors):
            continue
        profile = capacity_profile(domains)
        if profile is None:
            energy_prunes += 1
            continue
        order = _topology(domains, recipes, conditions, carries)
        if order is None:
            cycles += 1
            continue
        undecided = [index for index, mask in enumerate(domains) if mask.bit_count() > 1]
        if not undecided:
            return 'NECESSARY_CONDITIONS_WITNESS', visited, cycles, energy_prunes, (domains, order)
        index = min(undecided, key=lambda i: (domains[i].bit_count(), -len(neighbors[i]), i))
        possible = []
        for choice in _indices(domains[index]):
            pressure = []
            for row, (minima, total) in zip(capacity_rows, profile):
                new_total = total - minima[index] + row.loads[index][choice]
                if new_total > row.capacity:
                    break
                pressure.append(new_total * 1000 // max(row.capacity, 1))
            else:
                possible.append((sum(value * value for value in pressure), choice))
                continue
            energy_prunes += 1
        for _, choice in sorted(possible, reverse=True):
            child = domains.copy()
            child[index] = 1 << choice
            pending.append(child)
    status = 'SEARCH_INCOMPLETE' if pending else 'NECESSARY_CONDITIONS_EXHAUSTED'
    return status, visited, cycles, energy_prunes, None


def _branch_keys(domains, recipes, machines, neighbors):
    alternatives = []
    for index, recipe in enumerate(recipes):
        options = [cover for choice in _indices(domains[index]) for cover in recipe.covers[choice]]
        for m, machine in enumerate(machines):
            machine_bit = 1 << m
            if recipe.carried & machine_bit:
                continue
            includes = sum(bool(cover & machine_bit) for cover in options)
            omits = len(options) - includes
            if not min(includes, omits):
                continue
            priority = (Fraction(min(includes, omits), len(options)), len(neighbors[index]), min(includes, omits))
            alternatives.append((priority, index, m, includes, omits))
    return [dict(recipe=recipes[i].name, machineId=machines[m]['id'], machineIndex=m,
                 activeTrueCoverCount=includes, activeFalseCoverCount=omits,
                 connectedRecipeConstraints=len(neighbors[i]))
            for _, i, m, includes, omits in sorted(alternatives, reverse=True)[:8]]


def _balanced_branch_keys(domains, recipes, machines, neighbors):
    partitions = []
    for i, recipe in enumerate(recipes):
        choices = tuple(_indices(domains[i]))
        for position, eligible in enumerate(recipe.masks):
            counts = Counter()
            for choice in choices:
                machine = recipe.signatures[choice][position]
                counts[machine] += len(recipe.covers[choice])
            if 0 in counts or len(counts) < 2:
                continue
            total = sum(counts.values())
            reachable = {0: 0}
            for machine, count in sorted(counts.items()):
                reachable.update({size + count: chosen | machine for size, chosen in reachable.items()})
            inside = min((value for value in reachable if 0 < value < total),
                         key=lambda value: (abs(total - 2*value), value))
            selected = reachable[inside]
            balance = Fraction(min(inside, total-inside), total)
            partitions.append((balance, len(neighbors[i]), min(inside, total-inside), i, eligible, selected, inside, total))
    return [dict(recipe=recipes[i].name, eligibilityMask=eligible, activeAnyOfMask=selected,
                 machineIds=[machines[index]['id'] for index in _indices(selected)],
                 predicate='sum(recipeBlockActive) >= 1', complement='sum(recipeBlockActive) == 0',
                 activeTrueCoverCount=inside, activeFalseCoverCount=total-inside, connectedRecipeConstraints=degree)
            for _, degree, _, i, eligible, selected, inside, total in sorted(partitions, reverse=True)[:8]]


def analyze(data, *, wall_seconds, node_cap, extra_areas=()):
    started = monotonic()
    recipes, conditions, machines, carried, wafers, digest, work, free, groups, used, horizon = _prepare(data)
    if not all(recipe.covers for recipe in recipes):
        return dict(status='NO_MINIMUM_COVER', inputSha256=digest, requiredMonthlyWafers=wafers)
    supports, conflicts = _compatibility(recipes, conditions)
    neighbors = defaultdict(set)
    for left, right in supports:
        neighbors[left].add(right)
    domains = [(1 << len(recipe.signatures)) - 1 for recipe in recipes]
    trace = []
    consistent = arc_filter(domains, supports, neighbors, trace)
    carries = {1 << machine: index for index, recipe in enumerate(recipes)
               for machine in _indices(carried[recipe.name])}
    result = dict(inputSha256=digest, requiredMonthlyWafers=wafers, threshold=sum(recipe.lower for recipe in recipes),
                  rawMinimumCovers=sum(len(covers) for recipe in recipes for covers in recipe.covers),
                  signaturesBefore=sum(len(recipe.signatures) for recipe in recipes),
                  signaturesAfter=sum(mask.bit_count() for mask in domains),
                  incompatibleSignaturePairs=sum(row['excludedSignatures'] for row in conflicts),
                  pairConflictExamples=sorted(conflicts, key=lambda row: -row['excludedSignatures'])[:12],
                  conditionalPrecedences=sum(map(len, conditions.values())),
                  scope='minimum-cover singleton implications and selected necessary capacity windows')
    rows = [(recipe.name, recipe.masks, recipe.covers) for recipe in recipes]
    result['coverGraphSha256'] = sha256_json((rows, [(edge, sorted(row.items())) for edge, row in sorted(conditions.items())]))
    result['arcRemovals'] = [dict(recipe=recipes[left].name, againstRecipe=recipes[right].name,
                                  excludedSignatures=list(_indices(removed)),
                                  excludedCoverMasks=[cover for choice in _indices(removed)
                                                      for cover in recipes[left].covers[choice]])
                              for left, right, removed in trace]
    if consistent:
        capacity_rows = _capacity_windows(recipes, work, free, groups, used, horizon, extra_areas)
        result['capacityRows'] = [dict(areaMachineIndices=list(_indices(row.area)), beginMs=row.begin, endMs=row.end,
                                       freeMs=row.capacity, minimumMs=row.total_minimum,
                                       maximumAcrossCoverChoicesMs=row.total_maximum) for row in capacity_rows]
        result['branchKeys'] = _branch_keys(domains, recipes, machines, neighbors)
        result['balancedBranchKeys'] = _balanced_branch_keys(domains, recipes, machines, neighbors)
        status, visited, cycles, energy_prunes, witness = _search(domains, recipes, conditions, carries, supports,
                                                                  neighbors, node_cap, started + wall_seconds,
                                                                  capacity_rows)
        result.update(status=status, searchNodes=visited, topologyCyclePrunes=cycles, capacityPrunes=energy_prunes)
        if witness:
            assignment, order = witness
            choices = [next(_indices(mask)) for mask in assignment]
            result['topologyWitness'] = {
                'representativeCovers': [(recipe.name, recipe.covers[choice][0])
                                         for recipe, choice in zip(recipes, choices)],
                'forcedMachineOrders': {machines[m.bit_length()-1]['id']: [recipes[i].name for i in sequence]
                                        for m, sequence in order.items()},
                'capacityMarginsMs': [row.capacity - sum(weights[choice] for weights, choice in zip(row.loads, choices))
                                      for row in capacity_rows],
            }
    else:
        result['status'] = 'NO_ARC_COMPATIBLE_COVER'
    result['wallSeconds'] = monotonic() - started
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--wall-seconds', type=float, default=25)
    parser.add_argument('--nodes', type=int, default=500)
    parser.add_argument('--extra-area-mask', type=lambda number: int(number, 0), action='append', default=[],
                        help='include capacity checks for this bit mask of eligible CP machines')
    args = parser.parse_args()
    if not isfinite(args.wall_seconds) or args.wall_seconds <= 0 or args.nodes <= 0:
        parser.error('Wall and node budgets must be positive')
    args.out = args.out.resolve()
    if args.out == ROOT or ROOT in args.out.parents:
        parser.error('--out must be outside the repository')
    implementation = sha256(Path(__file__).read_bytes()).hexdigest()
    dependencies = {name: file_sha256(ROOT / 'backend' / name) for name in (
        'exact_changeover_bound.py', 'input_rules.py', 'platforms.py', 'scheduler.py', 'changeovers.py',
    )}
    source = read_json(args.input)
    result = analyze(source.get('input', source), wall_seconds=args.wall_seconds, node_cap=args.nodes,
                     extra_areas=args.extra_area_mask)
    if source.get('inputSha256', result['inputSha256']) != result['inputSha256']:
        parser.error('Input digest differs from the frozen wrapper')
    result['sourceFileSha256'] = file_sha256(args.input)
    result['implementationSha256'] = implementation
    result['workloadDependenciesSha256'] = dependencies
    result['wallBudgetSeconds'] = args.wall_seconds
    result['nodeCap'] = args.nodes
    result['extraAreaMasks'] = args.extra_area_mask
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.out, result)
    print(result['status'], result.get('threshold'), result.get('searchNodes', 0), flush=True)


if __name__ == '__main__':
    main()
