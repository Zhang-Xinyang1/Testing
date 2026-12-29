"""Match release labels to equivalent donor trajectories before retiming."""

from math import isfinite

from exact_lot_symmetry import first_resource_time


def _finite_time(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _integer_times(times):
    # The denominators of Python ints and finite binary floats are powers of two.
    ratios = [time.as_integer_ratio() for time in times]
    scale = max(denominator for _, denominator in ratios)
    return [numerator * (scale // denominator) for numerator, denominator in ratios]


def _minimum_assignment(costs):
    """Return the target column for each source row using integer Hungarian matching."""
    size = len(costs)
    row_potential = [0] * (size + 1)
    column_potential = [0] * (size + 1)
    matched_row = [0] * (size + 1)
    previous_column = [0] * (size + 1)
    for row in range(1, size + 1):
        # Column zero starts the alternating search at the newly unmatched row.
        matched_row[0] = row
        column = 0
        used = [False] * (size + 1)
        slack = [None] * (size + 1)
        while True:
            used[column] = True
            source = matched_row[column]
            source_costs = costs[source - 1]
            adjustment = None
            next_column = 0
            for candidate in range(1, size + 1):
                if used[candidate]:
                    continue
                reduced = source_costs[candidate - 1] - row_potential[source] - column_potential[candidate]
                if slack[candidate] is None or reduced < slack[candidate]:
                    slack[candidate] = reduced
                    previous_column[candidate] = column
                if adjustment is None or slack[candidate] < adjustment:
                    adjustment = slack[candidate]
                    next_column = candidate
            for candidate in range(size + 1):
                if used[candidate]:
                    row_potential[matched_row[candidate]] += adjustment
                    column_potential[candidate] -= adjustment
                else:
                    slack[candidate] -= adjustment
            column = next_column
            if not matched_row[column]:
                break
        while column:
            predecessor = previous_column[column]
            matched_row[column] = matched_row[predecessor]
            column = predecessor

    assignment = [0] * size
    for column in range(1, size + 1):
        assignment[matched_row[column] - 1] = column - 1
    return assignment


def match_release_labels(target_ready, donor_times, month_end, *, month_start=None):
    """Return target labels in donor first-start order for one equivalent class.

    ``donor_times[label]`` contains the first physical resource time and route
    completion. Minimize the number of donor monthly trajectories whose first
    resource time precedes their new label's ready time. Then minimize the sum
    of positive release conflicts across all trajectories. No resource retiming
    takes place here.
    """
    if target_ready.keys() != donor_times.keys():
        raise ValueError('Target and donor labels must be identical within the release class')
    if not _finite_time(month_end) or (month_start is not None
                                      and (not _finite_time(month_start) or month_start > month_end)):
        raise ValueError('Invalid month bounds for release matching')
    labels = sorted(target_ready)
    if not labels:
        return ()
    if not all(_finite_time(target_ready[key]) and _finite_time(donor_times[key][0]) for key in labels):
        raise ValueError('Release matching requires finite ready and first resource times')

    source = sorted(labels, key=lambda key: (donor_times[key][0], key))
    times = _integer_times([target_ready[key] for key in labels] + [donor_times[key][0] for key in source])
    ready, starts = times[:len(labels)], times[len(labels):]
    latest_ready = max(ready)
    monthly_penalty = 1 + sum(max(0, latest_ready - start) for start in starts)
    costs = []
    for key, start in zip(source, starts):
        complete = donor_times[key][1]
        monthly = (_finite_time(complete) and complete < month_end
                   and (month_start is None or month_start <= complete))
        delays = [max(0, stamp - start) for stamp in ready]
        costs.append([delay + monthly_penalty if monthly and delay else delay for delay in delays])

    return tuple(labels[column] for column in _minimum_assignment(costs))


def priority_release_classes(hint, classes, target_ready):
    """Prepare class orders for ``canonical_lot_hint`` using donor month bounds."""
    if hint is None or not classes:
        return classes
    donor_lots = {lot['key']: lot for lot in hint['lots']}
    matched = []
    seen = set()
    for keys in classes:
        members = set(keys)
        if len(members) != len(keys) or seen.intersection(members):
            raise ValueError('Release matching classes must be disjoint')
        seen.update(members)
        starts = {key: first_resource_time(donor_lots[key]) if key in donor_lots else None for key in keys}
        if not all(_finite_time(start) for start in starts.values()):
            # canonical_lot_hint also leaves incomplete physical classes untouched.
            matched.append(keys)
            continue
        times = {key: (starts[key], donor_lots[key].get('complete')) for key in keys}
        matched.append(match_release_labels({key: target_ready[key] for key in keys}, times, hint['monthEnd'],
                                            month_start=hint['start']))
    return tuple(matched)
