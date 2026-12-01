"""Seeded genetic search over policies decoded by the event scheduler."""
import random
from typing import NamedTuple

from input_rules import flow_product, row_key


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

    def policy(self):
        return {'name': 'ga', 'workWeight': self.work, 'tailWeight': self.tail,
                'recipeAffinity': self.affinity, 'stageWeight': self.stage, 'holdHours': self.hold,
                'productBias': dict(self.products), 'recipeBias': dict(self.recipes),
                'operationBias': dict(self.operations)}


def _crossover(first, second, rng):
    controls = [rng.choice(pair) for pair in zip(first[:6], second[:6])]
    genes = []
    for left, right in zip(first[6:], second[6:]):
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
    return Chromosome(*controls, *genes)


def _mutate(chromosome, available, windows, rng):
    values = list(chromosome)
    slot = rng.randrange(len(values))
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


def evolve(data, windows, seed, population_size, budget, evaluate):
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

    def record(candidate, phase):
        nonlocal evaluated
        score = evaluate(candidate.window, candidate.policy(), phase, '', generation)
        if score is None:
            return False
        population.append((score, candidate))
        evaluated += 1
        return True

    for starter in starters[:min(population_size, budget)]:
        record(starter, 'ga-initial')
    if population:
        convergence.append({'generation': 0, 'evaluated': evaluated})
    seen = {candidate for _, candidate in population}

    def select(parents):
        return max(rng.sample(parents, min(3, len(parents))), key=lambda item: item[0])[1]

    while evaluated < budget and population:
        generation += 1
        parents = sorted(population, key=lambda item: item[0], reverse=True)[:population_size]
        population = parents[:max(1, population_size // 4)]
        trials = 0
        while evaluated < budget and len(population) < population_size and trials < population_size * 20:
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
