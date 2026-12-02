"""Replay a cross-product replacement in the same physical resource positions."""

from copy import deepcopy
from itertools import islice, product

from cp_reassignment import ScheduleGraph, _wip_protection
from exact_graph_retiming import _borrow_cp_times, _link_schedule, _move_date_borrows, _retiming_controls
from exact_scheduler import _production_calendar
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import gap, groups, input_fingerprint, make_json_safe, render_decoded_schedule


def _replace_bake_membership(plan, entering, leaving):
    incoming = [task for task in entering['routeTasks'] if task['step'] == 'BAKE']
    outgoing = [task for task in leaving['routeTasks'] if task['step'] == 'BAKE']
    if [task['recipe'] for task in incoming] != [task['recipe'] for task in outgoing]:
        raise ValueError('The two routes require different BAKE recipes')
    batches = {batch['id']: batch for batch in plan['batches']}
    chambers = {chamber['id']: chamber for chamber in plan['chambers']}
    take = {task['batchId'] for task in outgoing}
    if len(take) != len(outgoing):
        raise ValueError('The outgoing route reuses a physical batch for multiple operations')
    removed = {entering['key'], leaving['key']}
    for batch in batches.values():
        members = [lot for lot in batch['lots'] if lot['key'] not in removed]
        if batch['id'] in take:
            members.append(entering)
        batch.update(lots=members, wafers=sum(lot['wafer'] for lot in members))

    next_batch = max((int(key[2:]) for key in batches if key.startswith('B-') and key[2:].isdigit()), default=0)
    for incoming_task, outgoing_task in zip(incoming, outgoing):
        batch = batches[outgoing_task['batchId']]
        chamber = chambers[batch['chamber']]
        if not chamber['available']:
            raise ValueError('The outgoing BAKE position is on an unavailable chamber')
        incoming_task.update(batchId=batch['id'], chamber=batch['chamber'])
        next_batch += 1
        late_batch = dict(batch, id=f'B-{next_batch:06d}', lots=[leaving], wafers=leaving['wafer'],
                          platform=leaving['platform'], week=leaving['week'])
        chamber['batches'].append(late_batch)
        plan['batches'].append(late_batch)
        outgoing_task.update(batchId=late_batch['id'], chamber=late_batch['chamber'])
    plan['batches'] = [batch for batch in plan['batches'] if batch['lots']]
    for chamber in chambers.values():
        chamber['batches'] = [batch for batch in chamber['batches'] if batch['lots']]
    for lot, route in ((entering, incoming), (leaving, outgoing)):
        if route:
            lot.update(bakeTasks=[task['batchId'] for task in route],
                       batchId=route[-1]['batchId'], bakeChamber=route[-1]['chamber'])


def _eligible_cards(graph, cards, allowed_groups, node, resource):
    machine = graph.machines[resource]
    recipe = graph.operations[node].state[0]
    if (resource in graph.locked_cp or not machine['available'] or machine['type'] not in allowed_groups
            or (machine['id'], recipe) in graph.banned):
        return ()
    return tuple(card for card in cards.get(recipe, ()) if graph.card_allowed(card, resource))


def _incoming_options(graph, cards, platform, enter, leave):
    resource = graph.assigned[leave]
    options = _eligible_cards(graph, cards, groups(platform), enter, resource)
    if not options or graph.assigned[enter] in graph.locked_cp:
        raise ValueError('The entering Lot cannot use a CP position in the original trajectory')
    lane = graph.chains[resource]
    position = lane.index(leave)
    machine = graph.machines[resource]
    _, anchor = graph.cp_anchors.get(resource, (None, (machine['initialRecipe'], machine['initialCard'])))
    previous = graph.operations[lane[position-1]].state if position else anchor
    successor = graph.operations[lane[position+1]].state if position+1 < len(lane) else None
    recipe = graph.operations[enter].state[0]

    def cost(card):
        state = recipe, card
        after = sum(graph.setup(state, successor)[1:]) if successor is not None else 0
        return sum(graph.setup(previous, state)[1:]) + after, card

    return sorted(options, key=cost)[:3]


def _outgoing_options(graph, cards, platform, leave, moved):
    choices = []
    recipe = graph.operations[leave].state[0]
    allowed_groups = groups(platform)
    for resource, machine in enumerate(graph.machines):
        lane = graph.chains[resource]
        fallback = machine['initialRecipe'], machine['initialCard']
        previous = next((graph.operations[node].state for node in reversed(lane) if node not in moved), fallback)
        tail = max((graph.operations[node].task['end'] for node in lane), default=graph.cutoff)
        for card in _eligible_cards(graph, cards, allowed_groups, leave, resource):
            choices.append((max(tail, graph.cutoff) + sum(graph.setup(previous, (recipe, card))[1:]), resource, card))
    if not choices:
        raise ValueError('The outgoing Lot has a CP operation without an eligible tail assignment')
    return [(resource, card) for _, resource, card in sorted(choices)[:2]]


def _find_clock(graph, routes, entering, leaving, cards, protected, allowed_loss_wafer):
    incoming = [node for node in routes[entering['key']] if graph.operations[node].kind == 'cp']
    outgoing = [node for node in routes[leaving['key']] if graph.operations[node].kind == 'cp']
    in_cards = [_incoming_options(graph, cards, entering['platform'], left, right)
                for left, right in zip(incoming, outgoing)]
    moved = set(incoming) | set(outgoing)
    out_choices = [_outgoing_options(graph, cards, leaving['platform'], node, moved) for node in outgoing]
    prefix = tuple(choices[0] for choices in out_choices)
    tails = [prefix]
    for index, choices in enumerate(out_choices):
        if len(choices) == 2:
            tails.append(prefix[:index] + (choices[1],) + prefix[index+1:])
    replacement = dict(zip(outgoing, incoming))
    incoming_set = set(incoming)
    lanes = [[replacement.get(node, node) for node in lane if node not in incoming_set] for lane in graph.chains]
    assignments = graph.assigned.copy()
    for entered, removed in zip(incoming, outgoing):
        assignments[entered] = graph.assigned[removed]
    base = graph.operations.copy()
    tail_start = routes[leaving['key']][0]
    graph.release[tail_start] = max(graph.cutoff, graph.release[tail_start])
    best = None
    lot_tails = [(lot['key'], lot['wafer'], route[-1]) for lot, route in graph.lot_routes]
    for index, choices in enumerate(islice(product(*in_cards), 48)):
        for tail in tails if index < 4 else tails[:1]:
            graph.chains = [lane.copy() for lane in lanes]
            graph.assigned = assignments.copy()
            graph.operations = base.copy()
            for node, card in zip(incoming, choices):
                operation = base[node]
                graph.operations[node] = operation._replace(state=(operation.state[0], card))
            for node, (resource, card) in zip(outgoing, tail):
                graph.chains[resource].append(node)
                graph.assigned[node] = resource
                operation = base[node]
                graph.operations[node] = operation._replace(state=(operation.state[0], card))
            schedule = graph.calculate()
            if schedule is None or schedule.end[routes[entering['key']][-1]] >= graph.cutoff:
                continue
            lost = sum(wafer for key, wafer, node in lot_tails if key in protected and schedule.end[node] >= graph.cutoff)
            if lost > allowed_loss_wafer:
                continue
            last_end = max(schedule.end[node] for _, _, node in lot_tails)
            rank = (lost, -sum(schedule.completed.values()), schedule.monthly, schedule.whole, last_end, schedule.span)
            if best is None or rank < best[0]:
                best = rank, schedule, graph.chains, graph.assigned, graph.operations
    if best is None:
        raise ValueError('The trajectory replacement cannot protect the requested monthly wafers')
    _, schedule, graph.chains, graph.assigned, graph.operations = best
    return schedule


def render_trajectory_replacement(data, source, entering, leaving, *, options=None, borrow_starts=None,
                                  allowed_loss_wafer=0):
    """Take a verified resource trajectory and schedule its old Lot after cutoff.

    The entering Lot uses the old physical CP positions and same-recipe BAKE
    batches. Its processing times and card compatibility come from its own
    route. Unchanged CP orders and batch members are retained. A positive
    allowed_loss_wafer permits a bounded intermediate result. The caller runs
    independent business acceptance.
    """
    if type(allowed_loss_wafer) is not int or allowed_loss_wafer < 0:
        raise ValueError('The allowed displacement must be a nonnegative integer wafer count')
    prepared = normalize_platforms(data)
    prepared['wip'] = resolve_wip(prepared)
    fingerprint = input_fingerprint(prepared)
    if source['changeovers']['inputSha256'] != fingerprint:
        raise ValueError('The source trajectory belongs to a different frozen input')
    controls = _retiming_controls(prepared, source, options)
    plan = deepcopy(source)
    plan['data'] = prepared
    locked, anchors, proof = _wip_protection(plan)
    if proof['unsupported']:
        raise ValueError('Cannot reconcile fixed WIP in the accepted resource graph')
    if borrow_starts:
        blocked = {plan['machines'][index]['id'] for index in locked}
        if any(row['id'] in borrow_starts and row['eqp'] in blocked for row in plan['borrows']):
            raise ValueError('The borrowing appointment is on a fixed-WIP machine')
    _move_date_borrows(plan, borrow_starts or {})
    cp, lots = _link_schedule(plan)
    if entering not in lots or leaving not in lots:
        raise ValueError('The two Lot keys must occur in the full source schedule')
    fixed_cp_times = _borrow_cp_times(plan, cp)
    if any(lot_key in (entering, leaving) for lot_key, _ in fixed_cp_times):
        raise ValueError('A borrowing witness Lot cannot enter or leave a trajectory replacement')
    incoming, outgoing = lots[entering], lots[leaving]
    cutoff = plan['monthEnd']
    if not outgoing['complete'] < cutoff <= incoming['complete'] or incoming['wafer'] <= outgoing['wafer']:
        raise ValueError('Expected a larger late Lot and a smaller on-time Lot')
    if [task['step'] for task in incoming['routeTasks']] != [task['step'] for task in outgoing['routeTasks']]:
        raise ValueError('The two routes have different operation sequences')
    protected = {lot['key'] for lot in lots.values() if lot['complete'] < cutoff} - {leaving}
    _replace_bake_membership(plan, incoming, outgoing)
    graph = ScheduleGraph(plan, gap, locked, anchors, fixed_cp_times=fixed_cp_times)
    routes = {lot['key']: route for lot, route in graph.lot_routes}
    cards = {row['recipe']: row['cards'] for row in prepared['recipes']}
    schedule = _find_clock(graph, routes, incoming, outgoing, cards, protected, allowed_loss_wafer)
    for node, operation in enumerate(graph.operations):
        if operation.kind == 'cp' and graph.assigned[node] not in graph.locked_cp:
            operation.task['card'] = operation.state[1]
    graph.apply(schedule)
    ctx = _production_calendar(prepared, controls)
    ctx.update({key: plan[key] for key in ('lots', 'machines', 'chambers', 'cards', 'pmRecords', 'borrows', 'batches', 'wip')})
    result = render_decoded_schedule(ctx, schedule.span, True)
    result['changeovers']['inputSha256'] = fingerprint
    result['optimization'] = dict(algorithm='verified-whole-trajectory-replacement', objective='overall-mps')
    result['runMs'] = 0
    return make_json_safe(result)
