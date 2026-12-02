"""Cardinality cuts on weighted monthly delivery and identity-free proof splits."""

from collections import defaultdict

from exact_partition import WAFER_COUNT_BRANCH


def add_monthly_cardinality(model, lots, monthly, required_wafers=None, partition=()):
    """Count late lots of equal size and bound tail counts from a wafer target."""
    by_wafer = defaultdict(list)
    for lot in lots:
        if lot['key'] in monthly:
            by_wafer[lot['wafer']].append(1 - monthly[lot['key']])
    forced = defaultdict(int)
    for decision, positive in partition:
        if decision['kind'] == WAFER_COUNT_BRANCH:
            size = decision['lotWafers']
            count = sum(by_wafer.get(size, ()))
            threshold = decision['count']
            model.add(count >= threshold if positive else count < threshold)
            if positive:
                forced[size] = max(forced[size], threshold)
    if required_wafers is None:
        return 0
    missing = (sum(wafers * len(late) for wafers, late in by_wafer.items()) - required_wafers
               - sum(wafers * count for wafers, count in forced.items()))
    if missing < 0:
        model.add(False)
        return 1
    late, known, cuts = [], 0, 0
    for wafers, terms in sorted(by_wafer.items(), reverse=True):
        late.extend(terms)
        known += forced[wafers]
        limit = known + missing // wafers
        if limit < len(late):
            model.add(sum(late) <= limit)
            cuts += 1
    return cuts
