"""Measure physical CP preparation inside the strict production month."""

from scheduler import parse_date


def preparation_overlap(begin, pure_start, month_start, month_end):
    """Return the overlap of the preparation and production half-open intervals."""
    return max(0, min(pure_start, month_end) - max(begin, month_start))


def _epoch_ms(value):
    return value if type(value) in (int, float) else parse_date(value)


def fixed_wip_preparation_ms(schedule, machine_type='CP-A'):
    """Count given pre-process occupancy of fixed CP WIP as a constant."""
    equipment = {machine['id'] for machine in schedule['machines'] if machine['type'] == machine_type}
    start, cutoff = schedule['start'], schedule['monthEnd']
    return sum(preparation_overlap(_epoch_ms(row['start']), _epoch_ms(row['pureStart']), start, cutoff)
               for row in schedule.get('wip', ()) if row.get('eqp') in equipment
               and row.get('start') not in (None, '') and row.get('pureStart') not in (None, ''))


def schedule_preparation_ms(schedule, machine_type='CP-A'):
    """Count actual production task setup, including the first task on each CP machine."""
    equipment = {machine['id'] for machine in schedule['machines'] if machine['type'] == machine_type}
    start, cutoff = schedule['start'], schedule['monthEnd']
    production = sum(preparation_overlap(task['blockStart'], task['start'], start, cutoff)
                     for task in schedule['cpTasks'] if task['machine'] in equipment)
    return production + fixed_wip_preparation_ms(schedule, machine_type)


def graph_preparation_ms(graph, witness, assignments, operations, machine_type='CP-A', fixed_ms=0):
    """Measure the same occupation before rendering a production graph witness."""
    equipment = {index for index, machine in enumerate(graph.machines) if machine['type'] == machine_type}
    total = fixed_ms
    for node, (operation, resource) in enumerate(zip(operations, assignments)):
        if operation.kind != 'cp' or resource not in equipment:
            continue
        begin = witness.begin[node]
        prep = witness.prep[node]
        pure_start = begin + prep[2] + prep[3] if prep is not None else operation.task['start']
        total += preparation_overlap(begin, pure_start, graph.start, graph.cutoff)
    return total
