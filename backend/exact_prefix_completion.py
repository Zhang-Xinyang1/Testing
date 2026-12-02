"""Complete partial production routes while retaining their realized prefix."""

from collections import defaultdict
from math import isfinite

from changeovers import machine_changeovers, temperature_code, transition
from exact_bake_resources import COOLDOWN, WARMUP
from exact_scheduler import _load_lots, _production_calendar, solve_exact
from input_rules import resolve_wip
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import HOUR, MIN, input_fingerprint, make_json_safe, parse_date


def _op_key(task):
    return task['lotKey'], task['opIndex']


def _indexed(rows, key):
    indexed = {key(row): row for row in rows}
    if len(rows) != len(indexed):
        raise ValueError('Duplicate lot, operation, batch or appointment in the prefix')
    return indexed


def _appointment_ends(prefix, ctx):
    ends = []
    for name in ('pmRecords', 'borrows'):
        records = _indexed(prefix[name], lambda row: row['id'])
        if records.keys() != {row['id'] for row in ctx[name]}:
            raise ValueError('The prefix must contain every actual PM and borrowing decision')
        ends.extend(row['end'] for row in records.values() if row.get('status') != 'cancel')
    return ends


def _cp_state(machine, tasks, start):
    state = [(task['start'], task['recipe'], task['card'], False) for task in tasks]
    state.extend((parse_date(row['start']), row.get('recipe'),
                  None if row.get('cardInferred') else row.get('card') or None, False)
                 for row in machine['wip'] if parse_date(row['end']) >= start)
    if state:
        _, recipe, card, empty = max(state, key=lambda row: row[0])
        return recipe, card, empty
    return machine['initialRecipe'], machine['initialCard'] or None, machine['empty']


class _TailResources:
    def __init__(self, ctx, retained_cp):
        data = ctx['data']
        self.machines = {row['id']: row for row in ctx['machines'] if row['available']}
        self.chambers = {row['id']: row for row in ctx['chambers'] if row['available']}
        self.recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
        self.card_types = dedicated_card_types(data)
        self.card_minutes = data.get('cardSetupMinutes') or {}
        self.forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
        self.states = {key: _cp_state(machine, retained_cp[key], ctx['start'])
                       for key, machine in self.machines.items()}

    def cp(self, lot, index, step, recipe, minutes, block_start, reference):
        choices = {}
        for key, machine in self.machines.items():
            if machine['type'] not in lot['allowedTypes'] or (key, recipe) in self.forbidden:
                continue
            previous_recipe, previous_card, empty = self.states[key]
            for card in self.recipe_cards.get(recipe, ()):
                if card_type_allows(self.card_types, card, machine['type']):
                    category, recipe_prep, card_prep = transition(previous_recipe, previous_card, recipe, card,
                                                                  self.card_minutes, empty)
                    choices[key, card] = (recipe_prep + card_prep, recipe_prep, card_prep, category)
        if not choices:
            raise ValueError(f'No eligible CP assignment for {lot["key"]}/{index}')
        preferred = (reference.get('machine'), reference.get('card'))
        machine, card = preferred if preferred in choices else min(choices, key=lambda key: (choices[key][0], key))
        setup, recipe_prep, card_prep, category = choices[machine, card]
        previous_recipe, previous_card, _ = self.states[machine]
        self.states[machine] = recipe, card, False
        start = block_start + setup * MIN
        duration = lot['wafer'] * minutes * MIN
        return dict(kind='cp', lotKey=lot['key'], lotId=lot['id'], prod=lot['prod'], platform=lot['platform'],
                    wafer=lot['wafer'], week=lot['week'], opIndex=index, step=step, recipe=recipe,
                    timePerWafer=minutes, machine=machine, eqp=machine, type=self.machines[machine]['type'],
                    card=card, blockStart=block_start, start=start, end=start + duration, duration=duration,
                    setup=setup * MIN, recipePrepMs=recipe_prep * MIN, cardPrepMs=card_prep * MIN,
                    setupCategory=category, setupChanged=bool(setup), fromRecipe=previous_recipe,
                    fromCard=previous_card, temperature=temperature_code(recipe), changeoverOpportunity=None)

    def bake(self, lot, index, recipe, hours, ready, start, batch_id, reference):
        if not self.chambers:
            raise ValueError(f'No eligible BAKE chamber for {lot["key"]}/{index}')
        chamber = reference.get('chamber')
        if chamber not in self.chambers:
            chamber = min(self.chambers)
        processing = hours * HOUR
        process_start = start + WARMUP
        release = process_start + processing
        end = release + COOLDOWN
        batch = dict(kind='bake', id=batch_id, recipe=recipe, temperature=int(recipe.split('C')[0]),
                     lots=[lot], wafers=lot['wafer'], duration=end - start, processDuration=processing,
                     warmupHours=WARMUP / HOUR, cooldownHours=COOLDOWN / HOUR, ready=ready,
                     start=start, processStart=process_start, processEnd=release, release=release, end=end,
                     chamber=chamber, eqp=self.chambers[chamber]['eqp'], week=lot['week'], platform=lot['platform'])
        task = dict(step='BAKE', recipe=recipe, start=start, processStart=process_start, end=release,
                    resourceEnd=end, chamber=chamber, batchId=batch_id, opIndex=index)
        return task, batch


def _retained_route(lot, before, cp_tasks, batches, used_cp, used_bake):
    route = list(before.get('routeTasks') or ())
    if (len(route) > len(lot['ops']) or (route and lot.get('unscheduledReason'))
            or ('routeLength' in before and before['routeLength'] != len(lot['ops']))):
        raise ValueError(f'Invalid retained route length for {lot["key"]}')
    previous = lot['ready']
    for index, task in enumerate(route):
        if (task['opIndex'], task['step'], task['recipe']) != (index, *lot['ops'][index][:2]):
            raise ValueError(f'Retained operations must form the original route prefix for {lot["key"]}')
        if task['step'].startswith('CP'):
            key = lot['key'], index
            physical = cp_tasks.get(key)
            fields = ('step', 'recipe', 'machine', 'card', 'blockStart', 'start', 'end')
            if physical is None or any(task[field] != physical[field] for field in fields):
                raise ValueError(f'Retained CP route and task disagree for {key}')
            used_cp.add(key)
            route[index] = physical
        elif task['step'] == 'BAKE':
            batch_id = task['batchId']
            batch = batches.get(batch_id)
            fields = (('recipe', 'recipe'), ('chamber', 'chamber'), ('start', 'start'),
                      ('processStart', 'processStart'), ('end', 'release'), ('resourceEnd', 'end'))
            if batch is None or any(task[field] != batch[physical] for field, physical in fields):
                raise ValueError(f'Retained BAKE route and batch disagree for {lot["key"]}/{index}')
            used_bake[batch_id].add((lot['key'], index))
        elif task['step'] == 'QTIME1' and (task['start'], task['end']) != (
                previous, previous + lot['ops'][index][2] * MIN):
            raise ValueError(f'Retained QTIME must follow its real predecessor for {lot["key"]}/{index}')
        previous = task['end']
    return route


def _summarize_lot(lot, route, start, month_end):
    cp = [task for task in route if task['step'].startswith('CP')]
    bake = [task for task in route if task['step'] == 'BAKE']
    complete = route[-1]['end'] if route else None
    status = ('unscheduled' if complete is None else
              'on-time' if start <= complete < month_end else 'late-month')
    lot.update(routeTasks=route, cpTasks=cp, bakeTasks=[task['batchId'] for task in bake],
               cpEnd=cp[-1]['end'] if cp else None, complete=complete, index=len(route), status=status)
    if complete is not None:
        lot['ready'] = complete
    if bake:
        last = bake[-1]
        lot.update(bakeStart=last['start'], bakeEnd=last['end'], bakeChamber=last['chamber'], batchId=last['batchId'])


def _materialize_retained_batch(batch, members, lots, start):
    member_keys = {key for key, _ in members}
    if 'members' in batch:
        declared = {tuple(member) for member in batch['members']}
        matches = declared == members and len(batch['members']) == len(members)
    else:
        matches = {lot['key'] for lot in batch['lots']} == member_keys
    if not matches or len(member_keys) != len(members):
        raise ValueError('Retained BAKE batch members must match retained routes')
    batch_lots = [lots[key] for key in sorted(member_keys)]
    first = batch_lots[0]
    previous_ends = [lots[key]['routeTasks'][index - 1]['end'] if index else parse_date(lots[key]['release'])
                     for key, index in members]
    return dict(batch, kind='bake', lots=batch_lots, wafers=sum(lot['wafer'] for lot in batch_lots),
                temperature=int(batch['recipe'].split('C')[0]), duration=batch['end'] - batch['start'],
                processDuration=batch['release'] - batch['processStart'], warmupHours=WARMUP / HOUR,
                cooldownHours=COOLDOWN / HOUR, ready=max(start, *previous_ends), processEnd=batch['release'],
                week=first['week'], platform=first['platform'])


def build_prefix_completion_template(data, prefix, *, options=None, reference=None, not_before=None):
    """Return a complete timed template and its append-only continuation report.

    Accept either the complete ``solve_prefix`` response or a schedule-shaped subset
    with every actual PM and borrowing decision. A retained lot's route must be
    contiguous from its first operation.
    A matching full reference may provide preferred CP and BAKE assignments.
    Verify the resulting template with ``replay_prefix_completion`` and an
    independent audit before treating it as a production schedule.
    """
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    digest = input_fingerprint(data)
    cutoff, original_scores = None, {}
    if 'prefix' in prefix:
        if prefix.get('inputSha256') != digest or prefix['prefix'] is None:
            raise ValueError('A solved prefix with the same frozen input is required')
        cutoff, original_scores = prefix['cutoffMs'], prefix['stage']
        prefix = prefix['prefix']
    for plan in (prefix, reference):
        if plan is not None and plan.get('changeovers', {}).get('inputSha256', digest) != digest:
            raise ValueError('Prefix continuation requires the same frozen input')
    ctx = _production_calendar(data, options or {})
    _load_lots(ctx)
    start, month_end = ctx['start'], ctx['monthEnd']
    if (start, month_end) != (prefix['start'], prefix['monthEnd']):
        raise ValueError('The prefix and frozen input have different month boundaries')
    boundaries = [boundary for boundary in (cutoff, not_before) if boundary is not None]
    if not all(type(boundary) in (int, float) and isfinite(boundary) for boundary in boundaries):
        raise ValueError('The append boundary must be finite')
    retained_lots = _indexed(prefix['lots'], lambda row: row['key'])
    if retained_lots.keys() - {lot['key'] for lot in ctx['lots']}:
        raise ValueError('The prefix contains unknown or fixed-WIP lot rows')
    retained_cp = _indexed(prefix['cpTasks'], _op_key)
    retained_bake = _indexed(prefix['batches'], lambda row: row['id'])
    cp_by_machine = defaultdict(list)
    for task in retained_cp.values():
        cp_by_machine[task['machine']].append(task)
    occupied_ends = [task['end'] for task in retained_cp.values()] + [batch['end'] for batch in retained_bake.values()]
    fixed_ends = [end for resource in (*ctx['machines'], *ctx['chambers'])
                  for _, end in resource['_blocks']]
    route_ends = [task['end'] for lot in retained_lots.values() for task in lot.get('routeTasks', ())]
    frontier = cursor = max([start, *boundaries, *occupied_ends,
                             *fixed_ends, *_appointment_ends(prefix, ctx), *route_ends])
    resources = _TailResources(ctx, cp_by_machine)
    preferred = {(lot['key'], task['opIndex']): task for lot in (reference or {}).get('lots', ())
                 for task in lot['routeTasks']}
    used_cp, used_bake = set(), defaultdict(set)
    all_batches = dict(retained_bake)
    continued = []
    new_cp = new_bake = new_qtime = 0
    for lot in ctx['lots']:
        key = lot['key']
        route = _retained_route(lot, retained_lots.get(key, {}), retained_cp, retained_bake, used_cp, used_bake)
        previous = route[-1]['end'] if route else lot['ready']
        if lot.get('unscheduledReason'):
            _summarize_lot(lot, route, start, month_end)
            continue
        if len(route) < len(lot['ops']):
            continued.append(key)
        for index in range(len(route), len(lot['ops'])):
            step, recipe, amount = lot['ops'][index]
            planned = preferred.get((key, index), {})
            if step == 'QTIME1':
                task = dict(step=step, recipe=recipe, start=previous, end=previous + amount * MIN, opIndex=index)
                cursor = max(cursor, task['end'])
                new_qtime += 1
            elif step.startswith('CP'):
                task = resources.cp(lot, index, step, recipe, amount, max(cursor, previous), planned)
                cp_by_machine[task['machine']].append(task)
                cursor = task['end']
                new_cp += 1
            elif step == 'BAKE':
                batch_id = f'PREFIX-TAIL-{len(all_batches) + 1:05d}'
                while batch_id in all_batches:
                    batch_id += '-A'
                task, batch = resources.bake(lot, index, recipe, amount, previous, max(cursor, previous), batch_id, planned)
                all_batches[batch_id] = batch
                cursor = batch['end']
                new_bake += 1
            else:
                raise ValueError('Unsupported tail route operation: ' + step)
            route.append(task)
            previous = task['end']
        _summarize_lot(lot, route, start, month_end)

    if retained_cp.keys() != used_cp or retained_bake.keys() != used_bake.keys():
        raise ValueError('Retained CP tasks and BAKE batches must match retained routes')
    lots = {lot['key']: lot for lot in ctx['lots']}
    batches = [_materialize_retained_batch(batch, used_bake[batch_id], lots, start)
               if batch_id in retained_bake else batch for batch_id, batch in all_batches.items()]
    cp_tasks = []
    for machine in ctx['machines']:
        machine['tasks'] = sorted(cp_by_machine[machine['id']], key=lambda row: row['blockStart'])
        cp_tasks.extend(machine['tasks'])
        machine_changeovers(machine, start, month_end, parse_date, False)
        machine.pop('homeRecipes', None)
    metrics = dict(prefix.get('metrics') or {},
                   completedWafers=sum(lot['wafer'] for lot in lots.values()
                                       if lot['complete'] is not None and start <= lot['complete'] < month_end),
                   changeovers=sum(machine['changeoverCount'] for machine in ctx['machines']))
    for expected, actual in (('completedWafers', 'completedWafers'), ('monthlyChangeovers', 'changeovers')):
        if expected in original_scores and original_scores[expected] != metrics[actual]:
            raise ValueError(f'Continuation changed the solved prefix objective {expected}')
    template = dict(prefix, lots=list(lots.values()), cpTasks=cp_tasks, batches=batches, machines=ctx['machines'],
                    wip=ctx['wip'], horizonEnd=max(month_end, cursor), metrics=metrics,
                    changeovers=dict(prefix.get('changeovers') or {}, inputSha256=digest))
    report = dict(cutoffMs=cutoff, appendFrontier=frontier, occupiedThrough=cursor, continuedLots=len(continued),
                  completedWafers=metrics['completedWafers'], monthlyChangeovers=metrics['changeovers'],
                  retainedCpOperations=len(retained_cp), retainedBakeBatches=len(retained_bake),
                  appendedCpOperations=new_cp, appendedBakeBatches=new_bake, appendedQtimeOperations=new_qtime)
    return make_json_safe(template), report


def replay_prefix_completion(data, template, *, wall_seconds, options=None, progress=None):
    """Verify the full template with all production times and appointments pinned."""
    return solve_exact(data, options, hint=template, wall_seconds=wall_seconds, progress=progress,
                       mode='neighborhood', neighborhood_flexible_calendar=True, neighborhood_window_hours=1,
                       neighborhood_selection=dict(cp=[], bake=[], pmIds=[], borrowIds=[], allowBorrowGrace=False),
                       primary_only=True)
