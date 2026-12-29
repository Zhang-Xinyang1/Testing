"""Complementary decisions for partitioning one exact scheduling problem."""

from math import isfinite
from numbers import Real


TYPE_BRANCH = 'recipe-type-used'
WAFER_COUNT_BRANCH = 'lot-wafer-late-count-at-least'
MONTHLY_BRANCHES = frozenset(('lot-in-month', WAFER_COUNT_BRANCH))
IDENTITY_FREE_BRANCHES = frozenset((TYPE_BRANCH, WAFER_COUNT_BRANCH))


def validate_decision(decision):
    if not isinstance(decision, dict):
        raise ValueError('Invalid proof partition predicate')
    common = {'kind', 'lotKey'}
    kind = decision.get('kind')
    if kind == TYPE_BRANCH:
        names = ('recipe', 'machineType')
        if set(decision) != {'kind', *names} or any(not isinstance(decision[name], str) or not decision[name]
                                                    for name in names):
            raise ValueError('A recipe-type predicate requires a recipe and CP type')
        return
    if kind == WAFER_COUNT_BRANCH:
        fields = ('lotWafers', 'count')
        if set(decision) != {'kind', *fields} or any(type(decision[name]) is not int or decision[name] <= 0
                                                    for name in fields):
            raise ValueError('A late-wafer count predicate requires positive integer lotWafers and count')
        return
    if kind == 'lot-in-month':
        fields = common
    elif kind == 'cp-start-before':
        fields = common | {'opIndex', 'timestampMs'}
    elif kind == 'cp-machine':
        fields = common | {'opIndex', 'machine'}
    elif kind == 'cp-machine-in':
        fields = common | {'opIndex', 'machines'}
    else:
        raise ValueError('Unknown proof partition predicate')
    if set(decision) != fields or not isinstance(decision['lotKey'], str) or not decision['lotKey']:
        raise ValueError('Invalid fields in proof partition predicate')
    if kind != 'lot-in-month' and (type(decision['opIndex']) is not int or decision['opIndex'] < 0):
        raise ValueError('A CP partition predicate requires a nonnegative opIndex')
    if kind == 'cp-start-before' and (type(decision['timestampMs']) is bool
            or not isinstance(decision['timestampMs'], Real) or not isfinite(decision['timestampMs'])):
        raise ValueError('A CP start predicate requires a finite timestampMs')
    if kind == 'cp-machine' and (not isinstance(decision['machine'], str) or not decision['machine']):
        raise ValueError('A CP machine predicate requires a resource ID')
    if kind == 'cp-machine-in':
        machine_set = decision['machines']
        if (not isinstance(machine_set, list) or not machine_set
                or any(not isinstance(item, str) or not item for item in machine_set)
                or len(set(machine_set)) != len(machine_set)):
            raise ValueError('A CP machine-set predicate requires distinct resource IDs')


def parse_branch(branch):
    if (not isinstance(branch, dict) or set(branch) != {'decision', 'positive'}
            or type(branch['positive']) is not bool):
        raise ValueError('Invalid proof partition branch')
    decision, positive = branch['decision'], branch['positive']
    validate_decision(decision)
    return decision, positive


def cp_machine_domains(prefix, machine_ids):
    """Intersect all complementary machine decisions before encoding CP."""
    machine_ids = set(machine_ids)
    domains = {}
    for decision, positive in prefix:
        kind = decision['kind']
        if kind not in ('cp-machine', 'cp-machine-in'):
            continue
        selected = {decision['machine']} if kind == 'cp-machine' else set(decision['machines'])
        if selected - machine_ids:
            raise ValueError('A proof partition predicate refers to an unknown CP machine')
        key = decision['lotKey'], decision['opIndex']
        permitted = selected if positive else machine_ids - selected
        domains[key] = domains.get(key, machine_ids) & permitted
    return domains


def add_partition_constraints(model, prefix, routes, monthly, cp, grid):
    for decision, positive in prefix:
        if decision['kind'] in IDENTITY_FREE_BRANCHES:
            continue  # These predicates use the resource table or the monthly indicators.
        key, kind = decision['lotKey'], decision['kind']
        if key not in monthly:
            raise ValueError('A proof partition predicate refers to an unknown scoreable Lot')
        if kind == 'lot-in-month':
            model.add(monthly[key] == int(positive))
            continue
        index = decision['opIndex']
        if index >= len(routes[key]) or not routes[key][index].step.startswith('CP'):
            raise ValueError('A proof partition predicate refers to an unknown CP operation')
        if kind == 'cp-start-before':
            value = routes[key][index].start
            limit = grid.first_at_or_after(decision['timestampMs'])
            model.add(value < limit if positive else value >= limit)
    machines = cp.machine_indices
    for (key, index), names in cp_machine_domains(prefix, machines).items():
        allowed = {machines[name] for name in names}
        value = cp.machine_assignment(key, index)
        if isinstance(value, int):
            model.add(value in allowed)
        elif allowed:
            model.add_allowed_assignments([value], [(code,) for code in sorted(allowed)])
        else:
            model.add(False)
