"""Complementary decisions for partitioning one exact scheduling problem."""

from math import isfinite
from numbers import Real


def validate_decision(decision):
    if not isinstance(decision, dict):
        raise ValueError('Invalid proof partition predicate')
    common = {'kind', 'lotKey'}
    kind = decision.get('kind')
    if kind == 'lot-in-month':
        fields = common
    elif kind == 'cp-start-before':
        fields = common | {'opIndex', 'timestampMs'}
    elif kind == 'cp-machine':
        fields = common | {'opIndex', 'machine'}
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


def parse_branch(branch):
    if (not isinstance(branch, dict) or set(branch) != {'decision', 'positive'}
            or type(branch['positive']) is not bool):
        raise ValueError('Invalid proof partition branch')
    decision, positive = branch['decision'], branch['positive']
    validate_decision(decision)
    return decision, positive


def add_partition_constraints(model, prefix, routes, monthly, cp, grid):
    for decision, positive in prefix:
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
        else:
            machines = cp.machine_indices
            if decision['machine'] not in machines:
                raise ValueError('A proof partition predicate refers to an unknown CP machine')
            value, limit = cp.machine_assignment(key, index), machines[decision['machine']]
            model.add(value == limit if positive else value != limit)
