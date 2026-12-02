"""Shared ordering for complete feasible schedules and operation-graph candidates."""

OVERALL_MPS = 'overall-mps'
PRODUCT_LEXIMIN = 'product-leximin'


def overall_mode(options):
    return options.get('optimizationObjective') == OVERALL_MPS


def rank(wafers, monthly, whole, last_lot, occupied_through):
    return wafers, -monthly, -whole, -last_lot, -occupied_through


def graph_rank(graph, plan):
    last = max((plan.end[route[-1]] for _, route in graph.lot_routes), default=graph.start)
    return rank(sum(plan.completed.values()), plan.monthly, plan.whole, last, plan.span)


def signed_changes(before, after):
    return {key: after.get(key, 0) - before.get(key, 0)
            for key in sorted(before.keys() | after.keys()) if before.get(key, 0) != after.get(key, 0)}
