"""Seeded genetic search over policies decoded by the event scheduler."""
import math
import random
from typing import NamedTuple, Optional

from input_rules import flow_product, parse_datetime, row_key


class Chromosome(NamedTuple):
    work: float
    tail: float
    affinity: float
    stage: float
    window: float
    hold: float = 0
    products: tuple = ()
    recipes: tuple = ()
    operations: tuple = ()
    match_tolerance: Optional[float] = None

    def policy(self):
        return {'name': 'ga', 'workWeight': self.work, 'tailWeight': self.tail,
                'recipeAffinity': self.affinity, 'stageWeight': self.stage, 'holdHours': self.hold,
                'productBias': dict(self.products), 'recipeBias': dict(self.recipes),
                'operationBias': dict(self.operations), 'matchTolerance': self.match_tolerance}


def _crossover(first, second, rng):
    controls = [rng.choice(pair) for pair in zip(first[:6], second[:6])]
    genes = []
    for left, right in zip(first[6:-1], second[6:-1]):
        # Keep groups of related operations from a parent together by lot key.
        parents = {}
        for key, _ in left + right:
            group = key[0] if isinstance(key, tuple) else key
            if group not in parents:
                parents[group] = rng.randrange(2)
        combined = {}
        for side, source in enumerate((left, right)):
            for key, weight in source:
                group = key[0] if isinstance(key, tuple) else key
                if parents[group] == side:
                    combined[key] = weight
        genes.append(tuple(sorted(combined.items())))
    tolerance = first.match_tolerance
    if tolerance != second.match_tolerance:
        tolerance = rng.choice((tolerance, second.match_tolerance))
    return Chromosome(*controls, *genes, tolerance)


def _mutate(chromosome, available, windows, rng):
    values = list(chromosome)
    # Readiness matching is introduced by the service-level feedback.
    slot = rng.randrange(len(values) - 1)
    if slot == 0:
        values[slot] = rng.choice((0.0, 0.15, 0.2, 0.4, 0.6))
    elif slot == 1:
        values[slot] = rng.choice((-0.25, 0.25, 0.5, 0.75, 1.0))
    elif slot == 2:
        values[slot] = rng.choice((0.0, 0.08, 0.15, 0.25, 0.40, 0.65, 1.0, 2.0))
    elif slot == 3:
        values[slot] = rng.choice((-0.45, -0.2, 0.0, 0.2))
    elif slot == 4:
        values[slot] = rng.choice(windows)
    elif slot == 5:
        values[slot] = rng.choice((0, 0.5, 1, 2, 4))
    else:
        choices = available[slot - 6]
        if choices:
            genes = dict(values[slot])
            key = rng.choice(choices)
            weight = rng.choice((-0.6, -0.3, -0.12, 0.0, 0.12, 0.3))
            if weight:
                genes[key] = weight
            else:
                genes.pop(key, None)
            values[slot] = tuple(sorted(genes.items()))
    return Chromosome(*values)


class Feedback(NamedTuple):
    weak_products: tuple
    delayed_ops: tuple
    full_attainment: bool
    changeovers: int


def schedule_feedback(result):
    pending = {}
    for lot in result['lots']:
        complete = lot['complete']
        if complete is not None and math.isfinite(complete) and complete >= result['monthEnd']:
            pending.setdefault(lot['prod'], []).append(lot)
    rates = sorted((p['rate'], p['ppn']) for p in result['productStats']
                   if p['mps'] > 0 and p['rate'] < 1 and p['ppn'] in pending)
    weak = tuple(product for _, product in rates[:4])
    bottlenecks = []
    for product in weak[:2]:
        lot = min(pending[product], key=lambda item: (item['complete'], -item['wafer'], item['key']))
        ready = parse_datetime(lot['release']).timestamp() * 1000
        waits = []
        for task in lot['routeTasks']:
            if task['step'].startswith('CP'):
                waits.append((task['blockStart'] - ready, task['opIndex']))
            ready = task['end']
        if waits:
            _, index = max(waits)
            bottlenecks.append((lot['key'], index))
    metrics = result['metrics']
    return Feedback(weak, tuple(bottlenecks),
                    metrics['totalWafers'] > 0 and metrics['completedWafers'] == metrics['totalWafers'],
                    metrics['changeovers'])


def _with_bias(candidate, slot, key, amount):
    biases = dict(getattr(candidate, slot))
    biases[key] = round(max(-1.0, biases.get(key, 0) + amount), 2)
    return candidate._replace(**{slot: tuple(sorted(biases.items()))})


def _directed_moves(candidate, feedback):
    if feedback.weak_products:
        for product in feedback.weak_products:
            yield 'raise-product:' + product, _with_bias(candidate, 'products', product, -0.25)
        for lot, index in feedback.delayed_ops:
            yield 'relieve-cp-queue:' + lot, _with_bias(candidate, 'operations', (lot, index), -0.45)
        for product in feedback.weak_products[:2]:
            yield 'raise-product:' + product, _with_bias(candidate, 'products', product, -0.5)
    elif feedback.full_attainment and feedback.changeovers:
        longer_hold = candidate.hold + 4
        if longer_hold <= 8:
            yield 'adjust-state-hold', candidate._replace(hold=longer_hold)
        if candidate.match_tolerance is None:
            yield 'match-ready-state', candidate._replace(match_tolerance=0.35)
        for delta in (-0.5, 0.5, -1, 1, -2, 2, -4):
            hold = candidate.hold + delta
            if 0 <= hold <= 8:
                yield 'adjust-state-hold', candidate._replace(hold=hold)


def _refine_partial_schedule(candidate, feedback):
    if not feedback.weak_products or not feedback.changeovers:
        return None
    if candidate.products or candidate.operations:
        # Preserve the targeted biases and modestly favor longer remaining routes.
        if candidate.tail < 1:
            return 'favor-remaining-work', candidate._replace(tail=min(1, round(candidate.tail + 0.05, 2)))
    if 0 < candidate.affinity < 0.65:
        return 'increase-recipe-continuity', candidate._replace(
            affinity=min(0.65, round(candidate.affinity + 0.02, 2)))
    return None


def evolve(data, windows, seed, population_size, budget, evaluate, refine=True, delivery_candidate=None,
           review_budget=None):
    rng = random.Random(seed)
    flows = data.get('flows') or {}
    products, recipes, operations = set(), set(), []
    for index, row in enumerate(data.get('lots', [])):
        product = flow_product(row[0], row[1], flows)
        for op_index, operation in enumerate(flows.get(product, [])):
            if operation[0].startswith('CP'):
                products.add(product)
                recipes.add(operation[1])
                operations.append((row_key(index), op_index))
    available = sorted(products), sorted(recipes), operations
    starters = [
        Chromosome(0.2, 0.5, 0.15, -0.2, windows[0]),
        Chromosome(0.2, 0.5, 1, 0, windows[0]),
        Chromosome(0.2, 0.5, 0.40, -0.2, windows[-1]),
        Chromosome(0.2, 0.5, 1, 0, windows[0], 2),
        Chromosome(0.2, 0.5, 2, 0, windows[0]),
    ]
    population = []
    evaluated = 0
    convergence = []
    generation = 0

    def record(candidate, phase, move=''):
        nonlocal evaluated
        evaluated_plan = evaluate(candidate.window, candidate.policy(), phase, move, generation)
        if evaluated_plan is None:
            return False
        score, feedback, _ = evaluated_plan
        population.append((score, candidate, feedback))
        evaluated += 1
        return True

    for starter in starters[:min(population_size, budget)]:
        record(starter, 'ga-initial')
    if population:
        convergence.append({'generation': 0, 'evaluated': evaluated})
    seen = {candidate for _, candidate, _ in population}

    def refine_last_candidate():
        nonlocal evaluated, budget, review_budget
        # Decide before the first terminal trial diverges from the full GA path.
        if review_budget is not None and budget - evaluated <= 2:
            revised = review_budget(budget)
            if revised == budget:
                review_budget = None
            budget = revised
        remaining = budget - evaluated
        if not refine or generation < 2 or remaining not in (1, 2):
            return False
        _, incumbent, feedback = max(population, key=lambda item: item[0])
        proposed = _refine_partial_schedule(incumbent, feedback)
        if delivery_candidate is not None:
            used = delivery_candidate(generation, remaining, proposed)
            if used:
                evaluated += used
                return True
        if remaining != 1 or proposed is None:
            return False
        move, candidate = proposed
        return candidate not in seen and record(candidate, 'ga-refinement', move)

    def select(parents):
        return max(rng.sample(parents, min(3, len(parents))), key=lambda item: item[0])[1]

    while evaluated < budget and population:
        generation += 1
        parents = sorted(population, key=lambda item: item[0], reverse=True)[:population_size]
        population = parents[:max(1, population_size // 4)]
        # Keep the first generation exploratory, then spend part of each
        # generation on improvements suggested by its leading schedule.
        _, elite, feedback = parents[0]
        if generation >= 2:
            directed = 0
            for move, candidate in _directed_moves(elite, feedback):
                if evaluated >= budget or len(population) >= population_size or directed == 2:
                    break
                if refine_last_candidate():
                    break
                if candidate in seen:
                    continue
                seen.add(candidate)
                if record(candidate, 'ga-guided', move):
                    directed += 1
        trials = 0
        while evaluated < budget and len(population) < population_size and trials < population_size * 20:
            if refine_last_candidate():
                break
            trials += 1
            first = select(parents)
            alternatives = [item for item in parents if item[1] != first]
            second = select(alternatives) if alternatives else first
            candidate = _crossover(first, second, rng)
            candidate = _mutate(candidate, available, windows, rng)
            if candidate in seen:
                continue
            seen.add(candidate)
            record(candidate, 'ga-offspring')
        if evaluated == convergence[-1]['evaluated']:
            break
        convergence.append({'generation': generation, 'evaluated': evaluated})
    return convergence
