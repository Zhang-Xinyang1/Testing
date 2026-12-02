"""Recipe transition lower bounds for an individual, fixed CP trajectory."""

from bisect import bisect_right
from math import isfinite

from changeovers import machine_changeovers
from scheduler import DAY, parse_date


def _known_run_bound(entry, exit_recipe, recipes):
    if entry is None:
        # The first known state after a free entry or unknown recipe is free.
        return max(0, len(recipes) - 1)
    introduced = len(recipes - {entry})
    return introduced + int(bool(introduced) and exit_recipe == entry)


def _segment(carry, recipes):
    initial = entry = exit_recipe = carry
    seen = set()
    introduced = 0
    unknown = 0
    for recipe in recipes:
        if recipe:
            seen.add(recipe)
            exit_recipe = recipe
        else:
            introduced += _known_run_bound(entry, exit_recipe, seen)
            entry = exit_recipe = None
            seen.clear()
            unknown += 1
    introduced += _known_run_bound(entry, exit_recipe, seen)
    return dict(entryRecipe=initial, exitRecipe=exit_recipe, events=len(recipes), unknownRecipeEvents=unknown,
                lowerBound=introduced)


def _machine_segments(machine, edges):
    start, end = edges[0], edges[-1]
    events = [(task['start'], task.get('recipe')) for task in machine['tasks'] if task['start'] < end]
    events.extend((parse_date(wip['start']), wip.get('recipe')) for wip in machine['wip']
                  if parse_date(wip['end']) >= start and parse_date(wip['start']) < end)
    buckets = [[] for _ in edges[1:]]
    carry = None
    for instant, recipe in sorted(events, key=lambda item: item[0]):
        if instant < start:
            carry = recipe or None
        else:
            buckets[bisect_right(edges, instant) - 1].append(recipe)
    anchored = carry is not None
    scored = dict(machine)
    machine_changeovers(scored, start, end, parse_date, True)
    counts = [0] * len(buckets)
    recipe_counts = [0] * len(buckets)
    for event in scored['changeoverEvents']:
        if not event['counted']:
            continue
        index = bisect_right(edges, event['start']) - 1
        counts[index] += 1
        before, after = event['before']['recipe'], event['after']['recipe']
        recipe_counts[index] += int(bool(before and after and before != after))
    result = []
    for recipes, actual, known in zip(buckets, counts, recipe_counts):
        row = _segment(carry, recipes)
        carry = row['exitRecipe']
        if row['lowerBound'] > known:
            raise ValueError('Trajectory has a recipe-entry bound above its scored recipe transitions')
        result.append(dict(row, machine=machine['id'], actualChanges=actual, scoredKnownRecipeChanges=known))
    return anchored, result


def segmented_changeover_bound(schedule, *, period_days):
    """Group counted events by processing start, including fixed WIP observations.

    The first event on an unanchored machine is free. An unknown recipe also
    grants a free restart. A known recipe mounts at least once when first seen
    after a different known entry recipe. Returning to that entry at the end
    of the same known run requires one additional transition.

    Entry and exit states come from this trajectory. The result cannot be used
    as a global lower bound on another schedule or as a proof of optimality.
    """
    if type(period_days) is not int or period_days <= 0:
        raise ValueError('period_days must be a positive integer')
    start, end = schedule['start'], schedule['monthEnd']
    if not (isfinite(start) and isfinite(end) and start < end):
        raise ValueError('Expected a finite, positive scoring period')
    width = period_days * DAY
    edges = [start]
    while edges[-1] < end:
        edges.append(min(end, edges[-1] + width))
    per_segment = [[] for _ in edges[1:]]
    anchored_machines = 0
    for machine in schedule['machines']:
        anchored, rows = _machine_segments(machine, edges)
        anchored_machines += anchored
        for segment, row in zip(per_segment, rows):
            segment.append(row)
    totals = ('lowerBound', 'scoredKnownRecipeChanges', 'actualChanges', 'unknownRecipeEvents', 'events')
    segments = [dict(index=index, start=left, end=right, machines=rows,
                     **{field: sum(row[field] for row in rows) for field in totals})
                for index, (left, right, rows) in enumerate(zip(edges, edges[1:], per_segment))]
    report = dict(scope='fixed-trajectory', periodDays=period_days, machineCount=len(schedule['machines']),
                  anchoredMachines=anchored_machines, start=start, monthEnd=end, segments=segments,
                  **{field: sum(row[field] for row in segments) for field in totals})
    declared = schedule.get('metrics', {}).get('changeovers')
    if declared is not None and report['actualChanges'] != declared:
        raise ValueError('Production changeover score differs from the trajectory report')
    return report
