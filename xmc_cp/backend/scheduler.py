#!/usr/bin/env python3
"""Confirmed scheduling rules, ported from the browser engine to Python.

The engine is a deterministic discrete-event simulation. It keeps the input
read-only, schedules every Lot along its original route order, and returns the
same camelCase structure consumed by the existing presentation layer.
"""
from collections import Counter, defaultdict
import copy
import hashlib
import heapq
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key, lru_cache
from itertools import chain
from platforms import card_type_allows, dedicated_card_types, normalize_platforms, split_platforms
from input_rules import (
    BAKE_PHYSICAL_CHAMBERS, base_ppn, flow_product, ordered_plans, parse_datetime,
    resolve_wip, row_key, validate_bake_chamber_count,
)

from changeovers import machine_changeovers, summarize_changeovers, temperature_code, transition
from schedule_ranking import OVERALL_MPS, PRODUCT_LEXIMIN, overall_mode, signed_changes

MIN = 60000
HOUR = 3600000
DAY = 86400000
CST = timezone(timedelta(hours=8))
# Give products with more total CP work a small priority boost so long routes
# do not become the tail of the month.  Fair share remains the primary key.
PRODUCT_WORK_WEIGHT = 0.20


@lru_cache(maxsize=8192)
def parse_date(value):
    """Parse an ISO/date value to epoch milliseconds, matching the JS helper."""
    if value is None or value == '':
        return None
    stamp = parse_datetime(value).timestamp() * 1000
    return int(stamp) if stamp.is_integer() else stamp


def pad(value):
    return '%02d' % int(value)


def fmt(value, with_date=False):
    if value is None or not math.isfinite(value):
        return '—'
    stamp = datetime.fromtimestamp((value + 8 * HOUR) / 1000, timezone.utc)
    prefix = '%d/%d ' % (stamp.month, stamp.day) if with_date else ''
    return prefix + '%02d:%02d' % (stamp.hour, stamp.minute)


def day_key(value):
    stamp = datetime.fromtimestamp((value + 8 * HOUR) / 1000, timezone.utc)
    return '%d-%s-%s' % (stamp.year, pad(stamp.month), pad(stamp.day))


def wafers(rows):
    return sum((row.get('wafer') or 0) for row in rows)


def clamp(value, low, high):
    return max(low, min(high, value))


def groups(value):
    return split_platforms(value)


def merge_mps(rows):
    """Merge MPS rows by PPN prefix; multiple orders/vendors are summed."""
    merged, order = {}, []
    for row in rows or []:
        ppn = base_ppn(row.get('ppn', ''))
        if not ppn:
            continue
        if ppn not in merged:
            merged[ppn] = {'platform': '', 'ppn': ppn, 'mps': 0,
                           '_platforms': []}
            order.append(ppn)
        entry = merged[ppn]
        quantity = row.get('mps') or 0
        if isinstance(quantity, str):
            try:
                quantity = float(quantity)
            except ValueError:
                quantity = 0
        entry['mps'] += quantity
        for group in groups(row.get('platform')):
            if group not in entry['_platforms']:
                entry['_platforms'].append(group)
    result = []
    for ppn in order:
        entry = merged[ppn]
        entry['platform'] = ';'.join(entry.pop('_platforms'))
        result.append(entry)
    return result


def gap(blocks, start, duration, presorted=False):
    current = start
    for begin, end in blocks if presorted else sorted(blocks, key=lambda span: span[0]):
        if current + duration <= begin:
            break
        if current < end and current + duration > begin:
            current = end
    return current


def earliest_slot(resource, start, duration):
    blocks = resource.get('_blocks')
    if blocks is None:
        blocks = sorted(list(resource.get('pm') or []) + list(resource.get('reserved') or []))
    return gap(blocks, max(start, resource['free']), duration, presorted=True)


class Heap:
    """Stable min-heap ordered by event time, then insertion sequence."""

    def __init__(self):
        self.a = []
        self.seq = 0

    def push(self, when, lot):
        heapq.heappush(self.a, (when, self.seq, lot))
        self.seq += 1

    def pop(self):
        return heapq.heappop(self.a)

    def __len__(self):
        return len(self.a)


def _fair(a, b):
    # Lower fair rank first; large total-work products get a small head start.
    a_score = a['fairRank'] - PRODUCT_WORK_WEIGHT * a.get('prodWorkShare', 0)
    b_score = b['fairRank'] - PRODUCT_WORK_WEIGHT * b.get('prodWorkShare', 0)
    if abs(a_score - b_score) > 1e-12:
        return -1 if a_score < b_score else 1
    if a['fairRank'] != b['fairRank']:
        return -1 if a['fairRank'] < b['fairRank'] else 1
    if a['prod'] != b['prod']:
        return -1 if a['prod'] < b['prod'] else 1
    if a['id'] != b['id']:
        return -1 if a['id'] < b['id'] else 1
    a_key, b_key = a.get('key') or '', b.get('key') or ''
    if a_key != b_key:
        return -1 if a_key < b_key else 1
    return 0


def _sort_fair(rows):
    rows.sort(key=cmp_to_key(_fair))


def _busy_ms(intervals, start, end):
    total = 0
    for begin, finish in intervals:
        total += max(0, min(end, finish) - max(start, begin))
    return total


def _assign_preferred_types(ctx):
    """Pre-allocate lots across CP groups by remaining monthly machine time.

    Products that can only run in one group are placed first. Flexible lots are
    then placed largest-load first into the group with the most remaining time,
    which keeps scarce groups available for single-group products.
    """
    month_ms = ctx['monthEnd'] - ctx['start']
    remaining = {}
    for machine in ctx['machines']:
        if not machine['available']:
            continue
        blocked = list(machine.get('pm') or []) + list(machine.get('reserved') or [])
        busy = _busy_ms(blocked, ctx['start'], ctx['monthEnd'])
        remaining[machine['type']] = remaining.get(machine['type'], 0) + max(
            0, month_ms - busy)

    max_prod_work = max([lot.get('prodWork') or 0 for lot in ctx['lots']] + [1])
    for lot in ctx['lots']:
        lot['prodWorkShare'] = (lot.get('prodWork') or 0) / max_prod_work
        lot['cpLoadMs'] = sum(
            op[2] * MIN * lot['wafer'] for op in lot['ops']
            if str(op[0]).startswith('CP'))

    def choose(lot):
        choices = [group for group in lot.get('usableTypes') or []
                   if group in remaining]
        if not choices:
            return None
        return max(choices, key=lambda group: remaining[group])

    # Fixed single-group products reserve their group first.
    for lot in ctx['lots']:
        if len(lot.get('usableTypes') or []) == 1:
            group = lot['usableTypes'][0]
            lot['preferredType'] = group
            remaining[group] = remaining.get(group, 0) - lot['cpLoadMs']
    flexible = [lot for lot in ctx['lots']
                if len(lot.get('usableTypes') or []) > 1]
    for lot in sorted(flexible, key=lambda item: (-item['cpLoadMs'], item['id'], item.get('key') or '')):
        group = choose(lot)
        if group is None:
            continue
        lot['preferredType'] = group
        remaining[group] = remaining.get(group, 0) - lot['cpLoadMs']


def _campaign_cp_types(lot, campaign_types, index=None):
    """Offline dispatch preferences are subsets of the source eligibility."""
    if index is None:
        index = lot['index']
    preferred = campaign_types.get((lot['key'], index))
    return lot['allowedTypes'] if preferred is None else preferred


def _recipe_homes(ctx, forbidden, campaign_types=None):
    """Spread high-volume recipes across compatible machines by monthly load."""
    loads, choices = {}, {}
    for lot in ctx['lots']:
        if lot.get('unscheduledReason'):
            continue
        for index, (step, recipe, minutes) in enumerate(lot['ops']):
            if step.startswith('CP'):
                types = _campaign_cp_types(lot, campaign_types, index) if campaign_types else lot['allowedTypes']
                key = (tuple(types), recipe)
                loads[key] = loads.get(key, 0) + minutes * MIN * lot['wafer']

    free = {m['id']: max(0, ctx['monthEnd'] - ctx['start']
                         - _busy_ms(m['_blocks'], ctx['start'], ctx['monthEnd']))
            for m in ctx['machines'] if m['available']}
    for types, recipe in loads:
        choices[types, recipe] = [m for m in ctx['machines']
                                  if m['id'] in free and m['type'] in types
                                  and m['id'] + '|' + recipe not in forbidden]
    for key in sorted(loads, key=lambda k: (len(choices[k]), -loads[k], k)):
        _, recipe = key
        left = loads[key]
        while left > 0:
            candidates = [m for m in choices[key] if free[m['id']] > 0]
            if not candidates:
                break
            m = max(candidates, key=lambda m: (
                recipe in m['homeRecipes'] or m['initialRecipe'] == recipe,
                not m['homeRecipes'], free[m['id']]))
            m['homeRecipes'].add(recipe)
            assigned = min(left, free[m['id']])
            left -= assigned
            free[m['id']] -= assigned


def _parse_route(data, product):
    ops = []
    for source in data.get('flows', {}).get(product) or []:
        op = list(source)
        step = op[0]
        if step == 'BAKE':
            if not re.fullmatch(r'(210|250)C24H', str(op[1])):
                raise ValueError('无效 BAKE Recipe：' + str(op[1]))
            op[2] = int(re.search(r'C(\d+)H$', str(op[1])).group(1))
        if step == 'QTIME1':
            if str(op[1]) not in ('7', '14', '28'):
                raise ValueError('无效 QTIME Recipe：' + str(op[1]))
            op[2] = int(op[1])
        ops.append(op)
    return ops


def _remaining_times(ops, wafer):
    """Optimistic route suffix durations; BAKE releases the lot before cooldown."""
    suffix = [0] * (len(ops) + 1)
    for index in range(len(ops) - 1, -1, -1):
        step, _, duration = ops[index]
        if str(step).startswith('CP'):
            duration *= MIN * wafer
        elif step == 'BAKE':
            duration = (duration + 2) * HOUR
        else:
            duration *= MIN
        suffix[index] = suffix[index + 1] + duration
    return suffix


def _dispatch_key(lot, now, policy, month_ms, reference_tails=None):
    index = lot['index']
    remaining = lot['remainingMs'][index]
    cached = lot.get('_dispatchPriority')
    if cached is None or cached[0] != index:
        score = (lot['fairRank']
                 - policy['workWeight'] * lot.get('prodWorkShare', 0)
                 - policy['tailWeight'] * remaining / max(1, month_ms)
                 - policy.get('stageWeight', 0) * index / len(lot['ops'])
                 + policy.get('productBias', {}).get(lot['prod'], 0)
                 + policy.get('lotBias', {}).get(lot['key'], 0)
                 + policy.get('operationBias', {}).get((lot['key'], index), 0)
                 + policy.get('recipeBias', {}).get(lot['ops'][index][1], 0))
        cached = index, (score, lot['fairRank'], lot['prod'], lot['id'], lot['key'])
        lot['_dispatchPriority'] = cached
    late = now + remaining > lot['monthEnd']
    if reference_tails is None:
        return (late, *cached[1])
    # A reference tail includes actual queue and setup time. Keep the
    # simulator's feasibility flag ahead of this dispatch preference.
    lot_key = lot['key']
    tail = reference_tails.get((lot_key, index))
    score, *tie = cached[1]
    credits = policy.get('monthEndLotCredits')
    if credits is None:
        slope, buffer_days, limit, missing_penalty = 0.25, 2, 4, 0.15
    else:
        slope, buffer_days, limit, missing_penalty = 0.30, 2.5, 5, 0.10
        score -= credits.get(lot_key, 0)
    if tail is None:
        return (late, score + missing_penalty, *tie)
    days_past_month = (now + tail - lot['monthEnd']) / DAY
    return (late, score - slope * min(limit, max(0, days_past_month + buffer_days)), *tie)


def initialize_resources(ctx):
    data, start = ctx['data'], ctx['start']
    cp_input = [e for e in data.get('eqp') or []
                if not re.search('OVEN', e.get('type', ''), re.I)]
    for index, e in enumerate(cp_input):
        resource = {
            'kind': 'cp', 'id': e['id'], 'eqp': e['id'], 'type': e['type'],
            'index': index, 'initialCard': e.get('card'), 'card': e.get('card'),
            'cardUpdatedAt': start - 1, 'empty': e.get('cardEmpty', False), 'lastKind': 'initial',
            'downtime': [[parse_date(d['start']), parse_date(d['end'])]
                         for d in (data.get('downtime') or []) if d['eqp'] == e['id']],
            'initialRecipe': e.get('recipe'), 'recipe': e.get('recipe'),
            'homeRecipes': set(), 'free': start, 'pm': [], 'reserved': [],
            'tasks': [], 'borrows': [], 'intervals': [], 'wip': [], 'prodMs': 0,
            'setupMs': 0, 'setupCount': 0, 'borrowMs': 0, 'pmMs': 0,
            'available': e.get('status') == 'RUN',
        }
        ctx['machines'].append(resource)
        ctx['machineMap'][resource['id']] = resource
        ctx['eqpByType'].setdefault(resource['type'], []).append(resource)

    ovens = [e for e in data.get('eqp') or []
             if re.search('OVEN', e.get('type', ''), re.I)]
    bake = data.get('bakeResources') or {}
    if ovens:
        oven_ids = [e['id'] for e in ovens]
    elif bake.get('ids') is not None:
        oven_ids = list(bake['ids'])
    else:
        oven_ids = ['BAKE-' + pad(i + 1) for i in range(int(bake.get('machines') or 7))]
    chamber_count = validate_bake_chamber_count(bake.get('chambers', BAKE_PHYSICAL_CHAMBERS))
    for oven_id in oven_ids:
        for index in range(1, chamber_count + 1):
            available = (not ovens) or any(
                e['id'] == oven_id and e.get('status') == 'RUN' for e in ovens)
            ctx['chambers'].append({
                'kind': 'bake', 'id': oven_id + '-C' + str(index), 'eqp': oven_id,
                'free': start, 'pm': [], 'reserved': [], 'batches': [], 'wip': [],
                'prodMs': 0, 'pmMs': 0, 'available': available,
            })

    for machine in ctx['machines']:
        machine['reserved'].extend(machine['downtime'])
    for w in ctx['wip']:
        if w.get('chamber'):
            resources = [c for c in ctx['chambers'] if c['id'] == w['chamber']]
        else:
            machine = ctx['machineMap'].get(w.get('eqp'))
            resources = [machine] if machine else []
        for resource in resources:
            resource['reserved'].append([parse_date(w['start']), parse_date(w['end'])])
            resource['wip'].append(w)


def local_day(value):
    return value - (value + 8 * HOUR) % DAY


def is_plan_time(value):
    return 8 * HOUR <= value - local_day(value) <= 15 * HOUR


def plan_gap(blocks, first, duration, last=float('inf'), fixed=False):
    """Find an uninterrupted slot with an eligible local start time."""
    if fixed:
        return first if gap(blocks, first, duration) == first else None
    day = local_day(first)
    current = first
    while current <= last:
        current = gap(blocks, max(current, day + 8 * HOUR), duration)
        if is_plan_time(current):
            return current if current <= last else None
        day = local_day(current)
        if current > day + 15 * HOUR:
            day += DAY
        current = day + 8 * HOUR
    return None


def place_plans(ctx):
    data = ctx['data']
    issues = []
    fixed_pm = {}
    for plan in data.get('pm') or []:
        if plan.get('start'):
            instant = parse_date(plan['start'])
            fixed_pm.setdefault(plan['eqp'], []).append([instant, instant + plan['hours'] * HOUR])
    fixed_borrows = {}
    for _, plan in ordered_plans(data.get('borrow') or [], 'borrow'):
        start = parse_date(plan.get('start'))
        machine = ctx['machineMap'].get(plan['eqp'])
        if start is None or not machine or not (machine['available'] or plan.get('executed')):
            continue
        duration = plan['hours'] * HOUR
        blocks = fixed_borrows.setdefault(machine['id'], [])
        occupied = machine['reserved'] + blocks + fixed_pm.get(machine['id'], [])
        if gap(occupied, start, duration) == start:
            blocks.append([start, start + duration])

    for index, plan in ordered_plans(data.get('pm') or [], 'pm'):
        machine = ctx['machineMap'].get(plan['eqp'])
        resources = [machine] if machine else [
            chamber for chamber in ctx['chambers'] if chamber['eqp'] == plan['eqp']]
        if not resources:
            raise ValueError('PM 未知设备：' + plan['eqp'])
        blocks = []
        for resource in resources:
            blocks.extend(resource['reserved'])
            blocks.extend(resource['pm'])
        duration = plan['hours'] * HOUR
        fixed = bool(plan.get('start'))
        early = local_day(parse_date(plan['early']))
        first = parse_date(plan['start']) if fixed else early
        latest = local_day(parse_date(plan['over'])) + DAY - duration
        if not fixed:
            blocks.extend(fixed_borrows.get(plan['eqp'], []))
        slot = plan_gap(blocks, first, duration, latest, fixed)
        if slot is None or not early <= slot <= latest:
            issues.append('PM 第 %d 条 %s：窗口内无连续空档' % (index + 1, plan['eqp']))
            continue
        record = {
            'id': 'PM-' + pad(index + 1), 'eqp': plan['eqp'], 'early': plan['early'],
            'due': plan['due'], 'over': plan['over'], 'hours': plan['hours'],
            'start': slot, 'end': slot + duration, 'status': 'window', 'fixed': fixed,
            'resources': [r['id'] for r in resources],
        }
        ctx['pmRecords'].append(record)
        for resource in resources:
            resource['pm'].append([slot, record['end']])
            resource['pmMs'] += duration

    for index, plan in ordered_plans(data.get('borrow') or [], 'borrow'):
        machine = ctx['machineMap'].get(plan['eqp'])
        duration = plan['hours'] * HOUR
        if plan.get('executed') and not plan.get('start'):
            issues.append('BR-' + pad(index + 1) + ' 已执行借机必须填写实际开始时间')
            continue
        day = local_day(parse_date(plan.get('date') or plan['start']))
        executed = plan.get('executed', False)
        fixed = bool(plan.get('start'))
        first = parse_date(plan['start']) if fixed else day
        latest = first if fixed else day + 15 * HOUR
        blocks = machine['pm'] + machine['reserved'] if machine else []
        slot = (plan_gap(blocks, first, duration, latest, fixed)
                if machine and (machine['available'] or executed) else None)
        record = {
            'id': 'BR-' + pad(index + 1), 'eqp': plan['eqp'], 'hours': plan['hours'],
            'req': plan, 'duration': duration, 'delay': 0,
        }
        if slot is not None:
            record.update({'start': slot, 'end': slot + duration, 'status': 'on-time',
                           'reserved': True})
            machine['reserved'].append([slot, record['end']])
            machine['borrows'].append(record)
            machine['borrowMs'] += duration
        else:
            record['status'] = 'cancel'
            record['reason'] = '原机台在允许开始时间内无连续空档'
            if executed:
                issues.append(record['id'] + ' 已执行借机与固定维护、在制或其他实际占用冲突')
            if machine and machine['available']:
                suggestion = plan_gap(blocks, first, duration)
                record['suggestion'] = {'eqp': plan['eqp'], 'start': suggestion,
                                        'end': suggestion + duration}
        ctx['borrows'].append(record)

    return issues


def calendar_snapshot(data):
    ctx = {'data': data, 'start': parse_date(data['meta']['start']),
           'machineMap': {}, 'machines': [], 'eqpByType': {}, 'chambers': [],
           'wip': data.get('wip') or [], 'pmRecords': [], 'borrows': []}
    initialize_resources(ctx)
    issues = place_plans(ctx)
    return ctx['borrows'], issues


def calendar_issues(data):
    return calendar_snapshot(data)[1]


def simulate(data, options, policy=None):
    temperature_minutes = data.get('temperatureSetupMinutes')
    reassign_after_decode = options.get('_reassignCpAfterDecode', False)
    block_reassign_after_decode = options.get('_reassignCpBlocksAfterDecode', False)
    start = parse_date(data['meta']['start'])
    month_end = start + data['meta']['days'] * DAY
    ctx = {
        'data': data, 'options': {key: value for key, value in options.items()
                                  if key not in ('_reassignCpAfterDecode', '_reassignCpBlocksAfterDecode',
                                                 '_captureDecodedContext')},
        'start': start, 'monthEnd': month_end,
        'horizonEnd': month_end, 'horizonDays': data['meta']['days'],
        'weekMeta': {}, 'weekEndByProd': {}, 'prodMps': {}, 'prodPlatform': {},
        'platformMps': {}, 'eqpByType': {}, 'machineMap': {}, 'machines': [],
        'chambers': [], 'cards': [], 'cardMap': {}, 'recipeCards': {}, 'lots': [],
        'batches': [], 'pmRecords': [], 'borrows': [], 'wip': data.get('wip') or [],
    }

    mps_rows = merge_mps(data.get('mps') or [])
    for m in mps_rows:
        ctx['prodMps'][m['ppn']] = m['mps']
        ctx['prodPlatform'][m['ppn']] = m['platform']
        ctx['platformMps'][m['platform']] = ctx['platformMps'].get(m['platform'], 0) + m['mps']

    cursor, week = start, 0
    while cursor < month_end:
        week += 1
        dow = datetime.fromtimestamp((cursor + 8 * HOUR) / 1000, timezone.utc).weekday()
        # JS getUTCDay(): Sunday = 0, Monday = 1.
        dow = (dow + 1) % 7
        stop = min(month_end, cursor + (((7 - dow) % 7) + 1) * DAY)
        ctx['weekMeta']['W%d' % week] = {'week': 'W%d' % week, 'start': cursor, 'end': stop}
        cursor = stop
    if data.get('weekly'):
        ctx['weekMeta'] = {}
    for w in data.get('weekly') or []:
        ctx['weekMeta'][w['week']] = {
            'week': w['week'], 'start': parse_date(w['start']),
            'end': parse_date(w['end']) + DAY,
        }

    initialize_resources(ctx)

    for recipe in data.get('recipes') or []:
        ctx['recipeCards'][recipe['recipe']] = list(recipe['cards'])
        for card_id in recipe['cards']:
            if card_id not in ctx['cardMap']:
                card = {'id': card_id, 'type': '共享类型', 'free': start, 'tasks': [],
                        'busyMs': 0, 'moves': 0, 'recipes': {}}
                ctx['cards'].append(card)
                ctx['cardMap'][card_id] = card
            ctx['cardMap'][card_id]['recipes'][recipe['recipe']] = True

    restrictions = dedicated_card_types(data)
    recipe_cards_by_type = {
        group: {recipe: [card for card in cards if card_type_allows(restrictions, card, group)]
                for recipe,cards in ctx['recipeCards'].items()}
        for group in ctx['eqpByType']
    } if restrictions else {}

    plan_issues = place_plans(ctx)
    if plan_issues:
        raise ValueError('；'.join(plan_issues))

    for resource in ctx['machines'] + ctx['chambers']:
        resource['_blocks'] = sorted(resource['pm'] + resource['reserved'])
    excluded = {w['lotKey'] for w in ctx['wip']}
    import_diagnostics = data.get('importDiagnostics') or {}
    excluded.update(row['lotKey'] for row in import_diagnostics.get('excludedLots', []))
    order = {}
    events = Heap()
    cp_queues, bake_queues, done = {}, {}, {}
    waiting_ms = ((4 if options.get('bakeWindowHours') is None
                   else options['bakeWindowHours']) * HOUR)
    forbidden = {}
    for constraint in data.get('constraints') or []:
        forbidden[str(constraint['eqp']) + '|' + str(constraint['recipe'])] = True

    flows = data.get('flows') or {}
    for row_number, row in enumerate(data.get('lots') or []):
        if row_key(row_number) in excluded:
            continue
        product = row[1]
        # Prefer the explicit Lot.PPN; fall back to the full lot id or the
        # prefix before the hyphen (PPN1-1 -> PPN1) when the source only
        # provides the lot ID.
        product = flow_product(row[0], product, flows)
        ops = _parse_route(data, product)
        rank = order.get(product, 0)
        order[product] = rank + row[3]
        cp_per_wafer = sum(
            op[2] for op in ops if str(op[0]).startswith('CP'))
        lot = {
            'key': row_key(row_number),
            'id': row[0], 'prod': product, 'platform': row[2], 'type': row[2],
            'wafer': row[3], 'release': row[4], 'week': row[5],
            'weeklyDue': row[6], 'monthlyDue': row[7], 'priority': row[8],
            'ops': ops,
            'cpCount': sum(1 for op in ops if str(op[0]).startswith('CP')),
            'cpMinutesPerWafer': cp_per_wafer,
            'cpMinutes': cp_per_wafer * row[3],
            'prodWork': cp_per_wafer * ctx['prodMps'].get(product, 0),
            'cpTasks': [], 'routeTasks': [], 'bakeTasks': [],
            'cpEnd': None, 'bakeStart': None, 'bakeEnd': None,
            'complete': float('inf'), 'monthEnd': month_end,
            'weekEnd': parse_date(row[6]) + DAY,
            'fairRank': rank / max(1, ctx['prodMps'].get(product, 0)),
            'index': 0, 'ready': parse_date(row[4]), 'status': 'pending',
        }
        ctx['lots'].append(lot)
        allowed = groups(lot['platform'])
        lot['allowedTypes'] = allowed
        cp_ops = [op for op in ops if str(op[0]).startswith('CP')]
        usable = []
        if not cp_ops:
            usable = list(allowed)
        else:
            for group in allowed:
                group_machines = ctx['eqpByType'].get(group) or []
                if not group_machines:
                    continue
                ok = True
                for op in cp_ops:
                    cards = recipe_cards_by_type.get(group, ctx['recipeCards']).get(op[1])
                    if not cards or not any(
                            m['available'] and m['type'] == group
                            and (m['id'] + '|' + str(op[1])) not in forbidden
                            for m in group_machines):
                        ok = False
                        break
                if ok:
                    usable.append(group)
        lot['usableTypes'] = usable
        if policy is not None:
            lot['remainingMs'] = _remaining_times(ops, lot['wafer'])
            # Each operation can use a different allowed group. Requiring one
            # group capable of the *whole* route rejects valid cross-group lots.
            feasible = all(ctx['recipeCards'].get(op[1]) and any(
                m['available'] and m['type'] in allowed
                and (not restrictions or recipe_cards_by_type[m['type']].get(op[1]))
                and (m['id'] + '|' + str(op[1])) not in forbidden
                for m in ctx['machines']) for op in cp_ops)
        else:
            feasible = not cp_ops or bool(usable)
        if not ops or not feasible:
            lot['unscheduledReason'] = ('缺少路线或无兼容机台及符合明确针卡 TYPE 声明的组合' if restrictions else
                                        '路线缺失或没有 RUN/兼容/非禁加工机台')
            continue
        events.push(lot['ready'], lot)

    _assign_preferred_types(ctx)
    base_affinity = policy.get('recipeAffinity', 0) if policy else 0
    late_affinity = policy.get('lateRecipeAffinity', base_affinity) if policy else base_affinity
    affinity_from = policy.get('lateRecipeAffinityFrom', math.inf) if policy else math.inf
    reference_tails = policy.get('monthEndRouteTailMs') if policy else None
    closing_affinity_from = policy.get('closingRecipeAffinityFrom', math.inf) if policy else math.inf
    closing_affinity = policy.get('closingRecipeAffinity', late_affinity) if policy else late_affinity
    post_month_affinity = policy.get('postMonthRecipeAffinity', late_affinity) if policy else late_affinity
    hold_ms = policy.get('holdHours', 0) * HOUR if policy else 0
    match_tolerance = policy.get('matchTolerance') if policy else None
    campaign_types = policy.get('_campaignCpTypes') if policy else None
    if base_affinity == 2:
        _recipe_homes(ctx, forbidden, campaign_types)
    durations = data.get('cardSetupMinutes') or {}
    explain = options.get('explainChanges', False)


    def enter(lot, when):
        if lot['index'] >= len(lot['ops']):
            lot['complete'] = when
            lot['status'] = 'on-time' if when < month_end else 'late-month'
            done[lot['prod']] = done.get(lot['prod'], 0) + (
                lot['wafer'] if when < month_end else 0)
            return
        op = lot['ops'][lot['index']]
        lot['ready'] = when
        if op[0] == 'QTIME1':
            end = when + op[2] * MIN
            lot['qtOp'] = op
            lot['routeTasks'].append({'step': op[0], 'recipe': op[1], 'start': when,
                                      'end': end, 'opIndex': lot['index']})
            lot['index'] += 1
            events.push(end, lot)
        elif op[0] == 'BAKE':
            queue = bake_queues.setdefault(op[1], [])
            queue.append(lot)
            if policy is None:
                _sort_fair(queue)
        else:
            key = lot['prod'] + '|' + str(lot['index'])
            queue = cp_queues.setdefault(key, [])
            queue.append(lot)
            if policy is None:
                _sort_fair(queue)
    now, loops = start, 0
    while (len(events) or any(cp_queues[k] for k in cp_queues)
           or any(bake_queues[k] for k in bake_queues)):
        loops += 1
        if loops > 500000:
            raise ValueError('调度事件超出保护上限')
        while len(events) and events.a[0][0] <= now:
            when, _, lot = events.pop()
            enter(lot, when)
        next_time = events.a[0][0] if len(events) else float('inf')

        dispatch = {}
        in_refinement_window = now >= affinity_from
        active_tails = reference_tails if in_refinement_window else None
        if policy is not None:
            candidates = [lot for queue in cp_queues.values() for lot in queue]
            for lot in candidates:
                dispatch[lot['key']] = _dispatch_key(lot, now, policy, month_end - start, active_tails)
            candidates.sort(key=lambda lot: dispatch[lot['key']])
            for queue in bake_queues.values():
                for lot in queue:
                    dispatch[lot['key']] = _dispatch_key(lot, now, policy, month_end - start, active_tails)
                queue.sort(key=lambda lot: dispatch[lot['key']])
            if explain:
                for queue in cp_queues.values():
                    queue.sort(key=lambda lot: dispatch[lot['key']])
        else:
            candidates = None

        recipe_policy = late_affinity if in_refinement_window else base_affinity
        if in_refinement_window:
            if now >= month_end:
                recipe_policy = post_month_affinity
            elif now >= closing_affinity_from:
                recipe_policy = closing_affinity
        by_recipe = {}
        arriving = defaultdict(list)
        if hold_ms and now < month_end:
            for when, _, lot in events.a:
                if not now < when <= min(now + hold_ms, month_end) or lot['index'] >= len(lot['ops']):
                    continue
                op = lot['ops'][lot['index']]
                if op[0].startswith('CP'):
                    arriving[op[1]].append((when, lot, op[2]))
        if recipe_policy or match_tolerance is not None:
            for lot in candidates:
                recipe = lot['ops'][lot['index']][1]
                by_recipe.setdefault(recipe, []).append(lot)
        ready_machines = []
        for machine in ctx['machines']:
            if not machine['available']:
                continue
            if machine['free'] > now:
                next_time = min(next_time, machine['free'])
                continue
            # A fixed WIP operation can finish between dispatched tasks and
            # leave a different card installed on this machine.
            released = [w for w in machine['wip']
                        if max(start, machine['cardUpdatedAt']) <= parse_date(w['end']) <= now
                        and (machine['lastKind'] == 'initial' or machine['cardUpdatedAt'] < parse_date(w['end']))]
            if released:
                last_wip = max(released, key=lambda w: parse_date(w['end']))
                machine['recipe'] = last_wip.get('recipe')
                machine['card'] = None if last_wip.get('cardInferred') else last_wip.get('card') or None
                machine['cardUpdatedAt'] = parse_date(last_wip['end'])
                machine['lastKind'] = 'wip'
                machine['empty'] = False
            if policy is not None:
                available_at = earliest_slot(machine, now, 1)
                if available_at > now:
                    next_time = min(next_time, available_at)
                    continue
            ready_machines.append(machine)

        matches = match_ready_cp(ready_machines, candidates, by_recipe, ctx['recipeCards'],
                                 forbidden, durations, dispatch, now, match_tolerance, recipe_cards_by_type,
                                 campaign_types, temperature_minutes)
        if matches:
            # Execute assignments before any unpaired machine can claim their lots.
            ready_machines.sort(key=lambda machine: machine['id'] not in matches)
        for machine in ready_machines:
            machine_cards = recipe_cards_by_type.get(machine['type'], ctx['recipeCards'])
            slot_cache = {}
            setup_cache = {}
            best, best_card, best_setup = None, None, 0
            pending = candidates if candidates is not None else [
                queue[0] for queue in cp_queues.values() if queue]
            if recipe_policy:
                primary = machine['recipe']
                homes = machine['homeRecipes'] if recipe_policy == 2 else ()
                preferred = by_recipe.get(primary, [])
                if homes:
                    preferred = preferred + sorted(
                        (lot for recipe in homes if recipe != primary
                         for lot in by_recipe.get(recipe, [])),
                        key=lambda lot: dispatch[lot['key']])
                if preferred:
                    other = (lot for lot in candidates
                             if lot['ops'][lot['index']][1] != primary
                             and lot['ops'][lot['index']][1] not in homes)
                    if 0 < recipe_policy < 1:
                        def rank(lot):
                            late, score, *tie = dispatch[lot['key']]
                            recipe = lot['ops'][lot['index']][1]
                            return late, score - (recipe_policy if recipe == primary else 0), *tie
                        pending = heapq.merge(preferred, other, key=rank)
                    else:
                        preferred = sorted(preferred, key=lambda lot: dispatch[lot['key']][0])
                        pending = heapq.merge(preferred, other, key=lambda lot: dispatch[lot['key']][0])
            if machine['id'] in matches:
                pending = (matches[machine['id']],)
            for lot in pending:
                op = lot['ops'][lot['index']]
                if policy is None and lot.get('preferredType') and machine['type'] != lot['preferredType']:
                    continue
                if machine['type'] not in lot['allowedTypes'] or (
                        machine['id'] + '|' + op[1]) in forbidden:
                    continue
                if campaign_types and machine['type'] not in _campaign_cp_types(lot, campaign_types):
                    continue
                cards = machine_cards.get(op[1]) or []
                if not cards:
                    continue
                if op[1] not in setup_cache:
                    card = min(cards, key=lambda c: (c != machine['card'], durations.get(c, 120)))
                    _, recipe_minutes, card_minutes = transition(
                        machine['recipe'], machine['card'], op[1], card, durations, machine['empty'],
                        temperature_minutes=temperature_minutes)
                    setup_cache[op[1]] = card, (recipe_minutes + card_minutes) * MIN
                card, setup = setup_cache[op[1]]
                # CP.TIME is minutes per wafer; machine time scales with lot wafers.
                process_ms = op[2] * MIN * lot['wafer']
                duration = process_ms + setup
                if duration not in slot_cache:
                    slot_cache[duration] = earliest_slot(machine, now, duration)
                slot = slot_cache[duration]
                if slot > now:
                    next_time = min(next_time, slot)
                    continue
                if policy is not None:
                    best, best_card, best_setup = lot, card, setup
                    break
                if best is None or _fair(lot, best) < 0 or (
                        _fair(lot, best) == 0 and setup < best_setup):
                    best, best_card, best_setup = lot, card, setup
            if best is None:
                continue
            lot, op = best, best['ops'][best['index']]
            previous_recipe = machine['recipe']
            keep_card = machine['card']
            if (arriving and previous_recipe and previous_recipe != op[1] and machine['lastKind'] != 'initial'
                    and keep_card in machine_cards.get(previous_recipe, [])
                    and machine['id'] + '|' + previous_recipe not in forbidden):
                arrivals = [when for when, other, minutes in arriving.get(previous_recipe, [])
                            if machine['type'] in other['allowedTypes']
                            and (not campaign_types or machine['type'] in _campaign_cp_types(other, campaign_types))
                            and earliest_slot(machine, when, minutes * MIN * other['wafer']) == when]
                if arrivals:
                    next_time = min(next_time, min(arrivals))
                    continue
            category, recipe_minutes, card_minutes = transition(
                machine['recipe'], machine['card'], op[1], best_card, durations, machine['empty'],
                temperature_minutes=temperature_minutes)
            opportunity = None
            if explain and machine['lastKind'] != 'initial' and category not in ('unchanged', 'initial-install'):
                opportunity = changeover_opportunity(
                    machine, lot, cp_queues, machine_cards, forbidden, now, policy is None)
            queue = cp_queues[lot['prod'] + '|' + str(lot['index'])]
            if candidates is not None:
                queue.remove(lot)
                candidates.remove(lot)
                if recipe_policy or match_tolerance is not None:
                    by_recipe[op[1]].remove(lot)
            else:
                queue.pop(0)
            process_ms = op[2] * MIN * lot['wafer']
            end = now + best_setup + process_ms
            task = {
                'kind': 'cp', 'lotId': lot['id'], 'lotKey': lot['key'], 'prod': lot['prod'],
                'platform': lot['platform'], 'wafer': lot['wafer'], 'step': op[0],
                'recipe': op[1], 'timePerWafer': op[2],
                'duration': process_ms, 'setup': best_setup,
                'blockStart': now, 'start': now + best_setup, 'end': end,
                'machine': machine['id'], 'eqp': machine['id'],
                'type': machine['type'], 'card': best_card, 'week': lot['week'],
                'setupChanged': category != 'unchanged' and best_setup > 0, 'opIndex': lot['index'],
                'setupCategory': category, 'fromRecipe': machine['recipe'], 'fromCard': machine['card'],
                'recipePrepMs': recipe_minutes * MIN, 'cardPrepMs': card_minutes * MIN,
                'temperature': temperature_code(op[1]), 'changeoverOpportunity': opportunity,
            }
            machine['tasks'].append(task)
            machine['intervals'].append([now, end])
            machine['free'] = end
            machine['prodMs'] += task['duration']
            machine['setupMs'] += best_setup
            if best_card != machine['card']:
                machine['setupCount'] += 1
            machine['card'] = best_card
            machine['lastKind'] = 'production'
            machine['empty'] = False
            machine['recipe'] = op[1]
            machine['cardUpdatedAt'] = end
            lot['cpTasks'].append(task)
            lot['routeTasks'].append(task)
            lot['cpEnd'] = end
            lot['index'] += 1
            events.push(end, lot)
            next_time = min(next_time, end)

        for chamber in ctx['chambers']:
            if not chamber['available']:
                continue
            if chamber['free'] > now:
                next_time = min(next_time, chamber['free'])
                continue
            best_recipe, best = None, None
            for recipe in list(bake_queues.keys()):
                queue = bake_queues[recipe]
                if not queue:
                    continue
                slot = earliest_slot(
                    chamber, now, (queue[0]['ops'][queue[0]['index']][2] + 4) * HOUR)
                if slot > now:
                    next_time = min(next_time, slot)
                    continue
                oldest = min(lot['ready'] for lot in queue)
                if len(queue) < 4 and now < oldest + waiting_ms:
                    next_time = min(next_time, oldest + waiting_ms)
                    continue
                better = best is None or (
                    dispatch[queue[0]['key']] < dispatch[best['key']]
                    if policy is not None else _fair(queue[0], best) < 0)
                if better:
                    best, best_recipe = queue[0], recipe
            if best is None:
                continue
            lots = bake_queues[best_recipe][:4]
            del bake_queues[best_recipe][:4]
            process_duration = best['ops'][best['index']][2] * HOUR
            process_start = now + 2 * HOUR
            process_end = process_start + process_duration
            end = process_end + 2 * HOUR
            batch = {
                'kind': 'bake', 'id': 'B-' + pad(len(ctx['batches']) + 1),
                'recipe': best_recipe,
                'temperature': int(str(best_recipe).split('C')[0]),
                'lots': lots, 'wafers': sum((lot.get('wafer') or 0) for lot in lots),
                'duration': process_duration + 4 * HOUR,
                'processDuration': process_duration, 'warmupHours': 2,
                'cooldownHours': 2, 'ready': max(lot['ready'] for lot in lots),
                'start': now, 'processStart': process_start, 'processEnd': process_end,
                'end': end, 'release': process_end, 'chamber': chamber['id'],
                'eqp': chamber['eqp'], 'week': lots[0]['week'],
                'platform': lots[0]['platform'],
            }
            ctx['batches'].append(batch)
            chamber['batches'].append(batch)
            chamber['prodMs'] += batch['duration']
            chamber['free'] = end
            for lot in lots:
                lot['bakeStart'] = now
                lot['bakeEnd'] = process_end
                lot['bakeChamber'] = chamber['id']
                lot['batchId'] = batch['id']
                lot['bakeTasks'].append(batch['id'])
                lot['bakeOp'] = lot['ops'][lot['index']]
                lot['routeTasks'].append({
                    'step': 'BAKE', 'recipe': best_recipe, 'start': now,
                    'processStart': process_start, 'end': process_end,
                    'resourceEnd': end, 'chamber': chamber['id'],
                    'batchId': batch['id'], 'opIndex': lot['index'],
                })
                lot['index'] += 1
                events.push(process_end, lot)
            next_time = min(next_time, process_end, end)

        if len(events):
            next_time = min(next_time, events.a[0][0])
        if not math.isfinite(next_time):
            break
        now = next_time if next_time > now else now + 1

    for lot in ctx['lots']:
        lot.pop('_dispatchPriority', None)
        if not math.isfinite(lot['complete']) and not lot.get('unscheduledReason'):
            lot['unscheduledReason'] = '无可用腔体或资源'
        if not math.isfinite(lot['complete']):
            lot['status'] = 'unscheduled'

    local_reports = {}
    if reassign_after_decode or block_reassign_after_decode:
        from cp_reassignment import reassign_cp

        for key, enabled, blocks in (('cpReassignment', reassign_after_decode, False),
                                     ('cpBlockReassignment', block_reassign_after_decode, True)):
            if not enabled:
                continue
            started = time.perf_counter()
            report = reassign_cp(ctx, gap, blocks=blocks)
            report['runtimeMs'] = round(1000 * (time.perf_counter() - started), 2)
            local_reports[key] = report
            if report['applied']:
                now = report['horizonEnd']

    result = render_decoded_schedule(ctx, now, explain)
    result.update(local_reports)
    if options.get('_captureDecodedContext'):
        result['_decodedContext'] = ctx
    return result


def render_decoded_schedule(ctx, now, explain):
    data, start, month_end = ctx['data'], ctx['start'], ctx['monthEnd']
    for machine in ctx['machines']:
        machine.pop('homeRecipes', None)
        machine.pop('recipe', None)
        machine_changeovers(machine, start, month_end, parse_date, explain,
                            count_initial=bool(ctx.get('production')))
    ctx['changeovers'] = summarize_changeovers(ctx['machines'], start, month_end, explain)
    ctx['cpOps'] = sum(len(machine['tasks']) for machine in ctx['machines'])
    ctx['horizonEnd'] = max(month_end, now)
    ctx['horizonDays'] = (ctx['horizonEnd'] - start) / DAY

    result = finalize(ctx)
    result['schemaVersion'] = 'pdf-ga-2026-12-01'
    result['productStats'] = []
    completed_by_product = defaultdict(list)
    for lot in ctx['lots']:
        if start <= lot['complete'] < month_end:
            completed_by_product[lot['prod']].append(lot)
    actual_by_product = actual_completions(data, start, month_end)
    for m in merge_mps(data.get('mps') or []):
        completed_lots = completed_by_product[m['ppn']]
        completed = sum(lot['wafer'] for lot in completed_lots)
        actual_rows = actual_by_product.pop(m['ppn'], [])
        result['productStats'].append({
            'ppn': m['ppn'], 'platform': m['platform'], 'mps': m['mps'],
            'unit': 'wafer', 'completed': completed, 'completedWafers': completed,
            'planned': m['mps'], 'predicted': completed,
            'actual': sum(row['wafers'] for row in actual_rows) if actual_rows else None,
            'actualRecords': actual_rows,
            'completedLots': len(completed_lots),
            'rate': completed / m['mps'] if m['mps'] else 1,
            'gap': m['mps'] - completed,
        })
    rates = [p['rate'] for p in result['productStats']]
    result['metrics']['minProductRate'] = min(rates) if rates else 0
    result['metrics']['meanProductRate'] = sum(rates) / len(rates) if rates else 0
    result['mpsPeriod'] = {'start': start, 'end': month_end,
                           'planned': result['metrics']['totalWafers'],
                           'predicted': result['metrics']['completedWafers'],
                           'actualSourceProvided': data.get('actuals') is not None,
                           'actualOutsideMps': actual_by_product}
    actual_products = [row for row in result['productStats'] if row['actual'] is not None]
    result['mpsPeriod'].update(
        actual=sum(row['actual'] for row in actual_products) if actual_products else None,
        actualCoverage=len(actual_products), plannedProducts=len(result['productStats']))
    return result


def match_ready_cp(machines, candidates, queues, cards, forbidden, durations, dispatch, now, tolerance,
                   cards_by_type=None, campaign_types=None, temperature_minutes=None):
    """Reserve no-setup pairs across simultaneous idle CP machines."""
    if tolerance is None or len(machines) < 2:
        return {}

    def can_start(machine, lot, setup):
        process_ms = lot['ops'][lot['index']][2] * MIN * lot['wafer']
        return earliest_slot(machine, now, process_ms + setup) == now

    limits = {}
    by_recipe = defaultdict(list)
    for machine in machines:
        machine_cards = cards_by_type.get(machine['type'], cards) if cards_by_type else cards
        recipe, installed = machine['recipe'], machine['card']
        key = machine['id']
        if not (recipe in queues and installed in machine_cards.get(recipe, ())
                and key + '|' + recipe not in forbidden):
            continue
        limit = None
        for lot in candidates:
            target = lot['ops'][lot['index']][1]
            compatible_cards = machine_cards.get(target)
            if (not compatible_cards or machine['type'] not in lot['allowedTypes']
                    or key + '|' + target in forbidden):
                continue
            if campaign_types and machine['type'] not in _campaign_cp_types(lot, campaign_types):
                continue
            prep = 0
            if target != recipe:
                next_card = min(compatible_cards, key=lambda card: (
                    card != installed, durations.get(card, 120)))
                _, recipe_minutes, card_minutes = transition(recipe, installed, target, next_card, durations,
                                                             temperature_minutes=temperature_minutes)
                prep = (recipe_minutes + card_minutes) * MIN
            if can_start(machine, lot, prep):
                late, score = dispatch[lot['key']][:2]
                limit = late, score + tolerance
                break
        if limit is not None:
            limits[key] = limit
            by_recipe[recipe].append(machine)

    matches = {}
    for recipe, keepers in by_recipe.items():
        ready = queues[recipe]
        capacity = {machine['id']: sum(machine['type'] in lot['allowedTypes'] and (
                        not campaign_types or machine['type'] in _campaign_cp_types(lot, campaign_types)) for lot in ready)
                    for machine in keepers} if len(keepers) > 1 else {}
        for lot in ready:
            priority = dispatch[lot['key']][:2]
            choices = [machine for machine in keepers
                       if priority <= limits[machine['id']]
                       and machine['type'] in lot['allowedTypes']
                       and (not campaign_types or machine['type'] in _campaign_cp_types(lot, campaign_types))
                       and can_start(machine, lot, 0)]
            if choices:
                machine = min(choices, key=lambda candidate: (capacity.get(candidate['id'], 0), candidate['id']))
                matches[machine['id']] = lot
                keepers.remove(machine)
                if not keepers:
                    break
    return matches


def actual_completions(data, start, end):
    from production_rules import completion_events
    grouped = defaultdict(list)
    for row in completion_events(data.get('actuals') or []):
        if start <= parse_date(row['completedAt']) < end:
            grouped[base_ppn(row['ppn'])].append(row)
    return grouped


def changeover_opportunity(machine, chosen, queues, recipe_cards, forbidden, now, legacy):
    recipe, card = machine['recipe'], machine['card']
    if not recipe or not card:
        return {'status': 'unknown-prior-state', 'candidate': None, 'blockers': {}}
    blockers = Counter()
    candidate = None
    for queue in queues.values():
        for lot in queue:
            if lot is chosen:
                continue
            step, candidate_recipe, minutes = lot['ops'][lot['index']]
            if candidate_recipe != recipe:
                continue
            if lot['ready'] > now:
                blockers['not-released'] += 1
            elif machine['type'] not in lot['allowedTypes']:
                blockers['platform'] += 1
            elif machine['id'] + '|' + recipe in forbidden:
                blockers['prohibited-recipe'] += 1
            elif card not in recipe_cards.get(recipe, []):
                blockers['card-incompatible'] += 1
            elif earliest_slot(machine, now, minutes * MIN * lot['wafer']) > now:
                blockers['no-continuous-slot'] += 1
            elif legacy and (lot is not queue[0] or
                             lot.get('preferredType') not in (None, machine['type'])):
                blockers['legacy-dispatch-order'] += 1
            else:
                candidate = {'lotId': lot['id'], 'lotKey': lot['key'], 'ppn': lot['prod'],
                             'step': step, 'opIndex': lot['index']}
                break
        if candidate:
            break
    if candidate:
        status = 'review-opportunity'
        blockers.clear()
    elif blockers:
        status = 'blocked'
    else:
        status = 'no-ready-match'
    return {'status': status, 'candidate': candidate, 'blockers': dict(blockers)}


def _covered_ms(spans, start, end):
    total, covered_through = 0, start
    for begin, finish in sorted(spans):
        begin, finish = max(covered_through, begin), min(end, finish)
        if begin < finish:
            total += finish - begin
            covered_through = finish
    return total


def utilization_record(processing, downtime, maintenance, start, end):
    elapsed = end - start
    produced = _covered_ms(processing, start, end)
    return {'start': start, 'end': end, 'productionMs': produced, 'denominatorMs': elapsed,
            'downtimeMs': _covered_ms(downtime, start, end),
            'maintenanceMs': _covered_ms(maintenance, start, end),
            'rate': produced / elapsed if elapsed else None}


def cp_occupied_spans(task):
    segments = task.get('processingSegments')
    if not segments:
        yield task.get('blockStart', task['start']), task['end']
        return
    for index, segment in enumerate(segments):
        yield (task['blockStart'] if index == 0 else segment['start']), segment['end']


def _cp_utilization(machine, start, end):
    fixed, unverified = [], []
    for wip in machine['wip']:
        begin, finish = parse_date(wip['start']), parse_date(wip['end'])
        if max(begin, start) >= min(finish, end):
            continue
        try:
            pure_start, pure_end = (parse_date(str(wip.get(key) or '')) for key in ('pureStart', 'pureEnd'))
        except (ValueError, OverflowError):
            pure_start = pure_end = None
        if pure_start is not None and pure_end is not None and begin <= pure_start < pure_end <= finish:
            fixed.append((pure_start, pure_end))
        else:
            unverified.append((begin, finish))
    scheduled = ((segment['start'], segment['end']) for task in machine['tasks']
                 for segment in (task.get('processingSegments') or [task]))
    stats = utilization_record(chain(scheduled, fixed), machine['downtime'], machine['pm'], start, end)
    wip_ms = _covered_ms(fixed, start, end)
    stats.update(fixedWipProductionMs=wip_ms, scheduledProductionMs=stats['productionMs'] - wip_ms,
                 unverifiedWipCount=len(unverified), unverifiedWipOccupancyMs=_covered_ms(unverified, start, end),
                 unavailableMs=0 if machine['available'] else stats['denominatorMs'])
    return stats


def _mps_utilization_end(lots, planned, month_end):
    remaining = {ppn: count for ppn, count in planned.items() if count > 0}
    for lot in sorted(lots, key=lambda lot: lot['complete']):
        ppn = lot['prod']
        if ppn not in remaining:
            continue
        remaining[ppn] -= lot['wafer']
        if remaining[ppn] <= 0:
            del remaining[ppn]
            if not remaining:
                return lot['complete']
    return month_end


def finalize(ctx):
    start, month_end = ctx['start'], ctx['monthEnd']
    month_ms = month_end - start
    total_lots = len(ctx['lots'])
    import_report = ctx['data'].get('importDiagnostics') or {}
    target_wafers = sum(m['mps'] for m in ctx['data'].get('mps') or [])
    monthly_lots = [lot for lot in ctx['lots'] if start <= lot['complete'] < month_end]
    completed_wafers = wafers(monthly_lots)
    wip_keys = {w['lotKey'] for w in ctx['wip']}
    wip_wafers = sum(row[3] for index, row in enumerate(ctx['data'].get('lots') or [])
                     if row_key(index) in wip_keys)

    utilization_start, utilization_end = start, month_end
    window_source = 'month-end'
    if target_wafers > 0 and completed_wafers >= target_wafers:
        utilization_end = _mps_utilization_end(monthly_lots, ctx['prodMps'], month_end)
        if utilization_end < month_end:
            window_source = 'mps-attained'
    window = ctx['data'].get('utilizationWindow')
    if window:
        utilization_start, utilization_end = (parse_date(window[key]) for key in ('start', 'end'))
        window_source = 'configured'
    utilization_ms = utilization_end - utilization_start

    def utilization(resources):
        return (sum(resource['utilizationProdMs'] for resource in resources)
                / (len(resources) * utilization_ms)) if resources and utilization_ms else None

    for machine in ctx['machines']:
        stats = _cp_utilization(machine, utilization_start, utilization_end)
        machine['utilizationDetails'] = stats
        machine['utilizationProdMs'] = stats['productionMs']
        machine['utilization'] = stats['rate']
        machine['daily'] = [0] * ctx['data']['meta']['days']
        for task in machine['tasks']:
            for begin, finish in cp_occupied_spans(task):
                split_load(machine['daily'], ctx['start'], begin, finish)
    for chamber in ctx['chambers']:
        chamber['utilizationProdMs'] = _busy_ms(
            ((b['processStart'], b['processEnd']) for b in chamber['batches']),
            utilization_start, utilization_end)
        chamber['utilization'] = utilization([chamber])
        chamber['daily'] = [0] * ctx['data']['meta']['days']
        for batch in chamber['batches']:
            split_load(chamber['daily'], ctx['start'], batch['start'], batch['end'])

    weekly_rows = []
    weekly_data = ctx['data'].get('weekly') or []
    has_weekly_targets = bool(weekly_data)
    by_prod_week = {(w['ppn'], w['week']): w for w in weekly_data}
    products = sorted(ctx['prodMps'].keys())
    week_keys = sorted(ctx['weekMeta'].keys(),
                       key=lambda key: ctx['weekMeta'][key]['start'])
    week_actuals = {key: actual_completions(ctx['data'], span['start'], span['end'])
                    for key, span in ctx['weekMeta'].items()}

    def completed_in_week(lot, week_key):
        meta = ctx['weekMeta'][week_key]
        return meta['start'] <= lot['complete'] < meta['end']

    if not has_weekly_targets:
        for product in products:
            product_lots = [lot for lot in ctx['lots'] if lot['prod'] == product]
            planned_cum = 0
            for week_key in week_keys:
                meta = ctx['weekMeta'][week_key]
                planned_week = wafers(
                    [lot for lot in product_lots if completed_in_week(lot, week_key)])
                planned_cum += planned_week
                weekly_rows.append({
                    'platform': ctx['prodPlatform'][product], 'ppn': product,
                    'week': week_key, 'start': meta['start'], 'end': meta['end'],
                    'target': 0, 'targetCum': 0, 'plannedWeek': planned_week,
                    'plannedCum': planned_cum, 'gap': planned_cum,
                    'attainment': 0, 'status': 'no-target',
                })
    else:
        for product in products:
            cum_target = 0
            product_lots = [lot for lot in ctx['lots'] if lot['prod'] == product]
            for week_key in week_keys:
                weekly = by_prod_week.get((product, week_key))
                if not weekly:
                    continue
                cum_target += weekly['target']
                week_start = parse_date(weekly['start'])
                week_end = parse_date(weekly['end']) + DAY
                planned_week = wafers([
                    lot for lot in product_lots
                    if week_start <= lot['complete'] < week_end])
                planned_cum = wafers(
                    [lot for lot in product_lots if lot['complete'] < week_end])
                gap_value = planned_cum - cum_target
                weekly_rows.append({
                    'platform': weekly['platform'], 'ppn': product,
                    'week': week_key, 'start': week_start, 'end': week_end,
                    'target': weekly['target'], 'targetCum': cum_target,
                    'plannedWeek': planned_week, 'plannedCum': planned_cum,
                    'gap': gap_value,
                    'attainment': planned_cum / cum_target if cum_target else 0,
                    'status': 'ahead' if gap_value >= 0 else 'gap',
                })
    for row in weekly_rows:
        records = week_actuals[row['week']].get(row['ppn'], [])
        row['planned'] = row['target'] if has_weekly_targets else None
        row['predicted'] = row['plannedWeek']
        row['actual'] = sum(item['wafers'] for item in records) if records else None
        row['actualRecords'] = records
    weekly_summary = []
    for week_key in week_keys:
        rows = [row for row in weekly_rows if row['week'] == week_key]
        meta = ctx['weekMeta'].get(week_key, {})
        target = sum(row['target'] for row in rows)
        target_cum = sum(row['targetCum'] for row in rows)
        planned_week = sum(row['plannedWeek'] for row in rows)
        planned_cum = sum(row['plannedCum'] for row in rows)
        if has_weekly_targets:
            lots_week = [lot for lot in ctx['lots'] if lot['week'] == week_key]
            on_time = sum(
                1 for lot in lots_week
                if lot['complete'] <= (
                    ctx['weekMeta'][week_key]['end']
                    if week_key in ctx['weekMeta'] else lot['weekEnd']))
        else:
            lots_week = [lot for lot in ctx['lots'] if completed_in_week(lot, week_key)]
            on_time = len(lots_week)
        weekly_summary.append({
            'week': week_key, 'start': meta.get('start'), 'end': meta.get('end'),
            'target': target, 'targetCum': target_cum, 'plannedWeek': planned_week,
            'plannedCum': planned_cum, 'gap': planned_cum - target_cum,
            'attainment': planned_cum / target_cum if target_cum else 0,
            'lots': len(lots_week), 'onTime': on_time,
            'onTimeRate': on_time / len(lots_week) if lots_week else 1,
            'hasTargets': has_weekly_targets,
        })

    platform_stats = []
    for platform in sorted(ctx['platformMps'].keys()):
        platform_type = (ctx['data'].get('platformType') or {}).get(platform)
        platform_machines = [m for m in ctx['machines'] if m['type'] in groups(platform)]
        product_lots = [lot for lot in ctx['lots']
                        if ctx['prodPlatform'].get(lot['prod']) == platform]
        done = wafers([lot for lot in product_lots
                       if lot['complete'] < ctx['monthEnd']])
        on_time = wafers([lot for lot in product_lots if lot['status'] == 'on-time'])
        util = utilization(platform_machines)
        raw_mps = ctx['platformMps'].get(platform, 0)
        mps_value = raw_mps or len(product_lots)
        entry = {
            'platform': platform, 'mps': mps_value,
            'lots': len(product_lots), 'completed': done, 'onTime': on_time,
            'onTimeRate': on_time / raw_mps if raw_mps else 0,
            'cpUtil': util, 'machines': len(platform_machines),
            'setups': sum(m['setupCount'] for m in platform_machines),
            'changeovers': sum(m['changeoverCount'] for m in platform_machines),
        }
        if platform_type is not None:
            entry['type'] = platform_type
        platform_stats.append(entry)

    cp_tasks = []
    for machine in ctx['machines']:
        cp_tasks.extend(machine['tasks'])
    ctx['cpTasks'] = cp_tasks
    ctx['weeklyRows'] = weekly_rows
    ctx['weeklySummary'] = weekly_summary
    ctx['platformStats'] = platform_stats
    completed_month = sum(1 for lot in ctx['lots']
                          if lot['complete'] < ctx['monthEnd'])
    on_time = sum(1 for lot in ctx['lots'] if lot['status'] == 'on-time')
    late_week = sum(1 for lot in ctx['lots'] if lot['status'] == 'late-week')
    late_month = sum(1 for lot in ctx['lots'] if lot['status'] == 'late-month')
    setups = sum(machine['setupCount'] for machine in ctx['machines'])
    cp_makespan = max([ctx['start']] + [m['free'] for m in ctx['machines']])
    bake_makespan = max([ctx['start']] + [c['free'] for c in ctx['chambers']])
    makespan = max(
        cp_makespan, bake_makespan,
        max([ctx['start']] + [lot['complete'] for lot in ctx['lots']
                              if math.isfinite(lot['complete'])]),
    )
    bake_load = utilization(ctx['chambers'])
    card_util = (sum(c['busyMs'] for c in ctx['cards'])
                 / (max(1, len(ctx['cards'])) * month_ms))
    pm_in_window = sum(1 for record in ctx['pmRecords']
                       if record['status'] == 'window')
    borrow_scheduled = sum(1 for record in ctx['borrows']
                           if record['status'] != 'cancel')
    borrow_canceled = len(ctx['borrows']) - borrow_scheduled
    borrow_delayed = sum(1 for record in ctx['borrows']
                         if record['status'] == 'delayed')
    borrow_max_delay = max([record.get('delay') or 0 for record in ctx['borrows']]
                           + [0])
    avg_batch_lots = (sum(len(batch['lots']) for batch in ctx['batches'])
                      / len(ctx['batches'])) if ctx['batches'] else 0
    max_batch_wafers = max([batch['wafers'] for batch in ctx['batches']] + [0])
    avg_batch_wafers = (sum(batch['wafers'] for batch in ctx['batches'])
                        / len(ctx['batches'])) if ctx['batches'] else 0

    cp_utilization = {key: sum(m['utilizationDetails'][key] for m in ctx['machines'])
                      for key in ('productionMs', 'denominatorMs', 'downtimeMs', 'maintenanceMs', 'unavailableMs',
                                  'fixedWipProductionMs', 'scheduledProductionMs', 'unverifiedWipCount',
                                  'unverifiedWipOccupancyMs')}
    cp_utilization.update(start=utilization_start, end=utilization_end, rate=utilization(ctx['machines']),
                          downtimeSourceProvided='downtime' in ctx['data'], windowSource=window_source,
                          machines=[{'machine': m['id'], **m['utilizationDetails']} for m in ctx['machines']])
    metrics = {
        'totalLots': total_lots, 'completedMonth': completed_month,
        'completedLots': completed_month, 'wipLots': len(ctx['wip']),
        'mpsUnit': 'wafer', 'totalWafers': target_wafers,
        'scheduledWafers': wafers(ctx['lots']), 'completedWafers': completed_wafers,
        'wipWafers': wip_wafers,
        'excludedMps': import_report.get('excludedMps', 0),
        'excludedWafers': import_report.get('excludedWafers', 0),
        'excludedLots': len(import_report.get('excludedLots', [])),
        'unscheduledLots': sum(1 for lot in ctx['lots']
                               if lot.get('unscheduledReason')),
        'completionRate': completed_wafers / target_wafers if target_wafers else 0,
        'onTime': on_time,
        'onTimeRate': completed_wafers / target_wafers if target_wafers else 0,
        'lateWeek': late_week, 'lateMonth': late_month,
        'cpOps': ctx.get('cpOps') or len(cp_tasks), 'cpTasks': len(cp_tasks),
        'batches': len(ctx['batches']), 'avgBatchLots': avg_batch_lots,
        'maxBatchWafers': max_batch_wafers, 'avgBatchWafers': avg_batch_wafers,
        'utilizationStart': utilization_start, 'utilizationEnd': utilization_end,
        'cpUtil': cp_utilization['rate'], 'cpUtilization': cp_utilization,
        'bakeUtil': bake_load, 'bakeLoad': bake_load,
        'cardUtil': clamp(card_util, 0, 1), 'setups': setups,
        'changeovers': ctx['changeovers']['total'],
        'setupMinutes': sum(m['setupMs'] for m in ctx['machines']) / MIN,
        'preparationWindowMinutes': _busy_ms(
            ((t['blockStart'], t['start']) for t in cp_tasks), start, month_end) / MIN,
        'pmCount': len(ctx['pmRecords']), 'pmInWindow': pm_in_window,
        'borrowTotal': len(ctx['borrows']), 'borrowScheduled': borrow_scheduled,
        'borrowCanceled': borrow_canceled, 'borrowDelayed': borrow_delayed,
        'borrowCancelRate': borrow_canceled / len(ctx['borrows'])
        if ctx['borrows'] else 0,
        'borrowMaxDelay': borrow_max_delay,
        'cpMakespan': cp_makespan, 'bakeMakespan': bake_makespan,
        'makespan': makespan, 'horizonDays': (makespan - ctx['start']) / DAY,
    }
    alerts = []
    if has_weekly_targets:
        for week in weekly_summary:
            if week['gap'] < 0:
                alerts.append({
                    'level': 'warn', 'title': week['week'] + ' 周目标缺口',
                    'text': '累计目标 %s wafer，累计完成 %s wafer，缺口 %s lot。'
                            % (week['targetCum'], week['plannedCum'], -week['gap']),
                })
    if late_month > 0:
        alerts.append({
            'level': 'danger', 'title': '月度未完成',
            'text': '当前启发式方案有 %d lot 未在月内完成；需诊断资源及时间缺口，'
                    '不能据此判定问题无解。' % late_month,
        })
    if late_week > 0 and has_weekly_targets:
        alerts.append({
            'level': 'warn', 'title': '晚于周目标',
            'text': '%d lot 晚于目标周完成，可由后续周提前完成量抵扣。' % late_week,
        })
    if metrics['borrowCancelRate'] > 0.1:
        alerts.append({
            'level': 'danger', 'title': '借机计划需协调',
            'text': '取消率 %.1f%%，请查看原机台建议时段。'
                    % (metrics['borrowCancelRate'] * 100),
        })
    elif borrow_canceled > 0:
        alerts.append({
            'level': 'info', 'title': '借机取消',
            'text': '取消 %d / %d 条，取消率 %.1f%%。'
                    % (borrow_canceled, len(ctx['borrows']),
                       metrics['borrowCancelRate'] * 100),
        })
    if (metrics['bakeLoad'] or 0) > 1:
        alerts.append({
            'level': 'danger', 'title': 'BAKE 产能不足',
            'text': '当前方案 BAKE 总占腔负荷 %.1f%%，包含跨月批次；请结合产品路线、'
                    '实际月内占用与达成率分析，不能据此认定已求得最优解。'
                    % (metrics['bakeLoad'] * 100),
        })
    elif (metrics['bakeUtil'] or 0) > 0.85:
        alerts.append({
            'level': 'warn', 'title': 'BAKE 高负荷',
            'text': 'BAKE 腔体利用率 %.1f%%，建议关注组批与 PM 窗口。'
                    % (metrics['bakeUtil'] * 100),
        })
    for machine in ctx['machines']:
        if (machine['utilization'] or 0) > 0.85:
            alerts.append({
                'level': 'warn', 'title': machine['id'] + ' 高负载',
                'text': '利用率 %.0f%%。' % (machine['utilization'] * 100),
            })
    if metrics['pmInWindow'] < metrics['pmCount']:
        alerts.append({
            'level': 'danger', 'title': 'PM 越窗',
            'text': '%d 次 PM 未落在允许窗口内。'
                    % (metrics['pmCount'] - metrics['pmInWindow']),
        })
    if not alerts and completed_wafers == target_wafers:
        alerts.append({
            'level': 'ok', 'title': '排产完成',
            'text': '全部 lot 在月度截止前完成，未发现硬约束冲突。',
        })
    if ctx['wip']:
        alerts.append({
            'level': 'info', 'title': '在制 Lot 已排除',
            'text': '%d lot 不参加本次排产及算法完成量统计，资源占用保持不变。'
                    % len(ctx['wip']),
        })
    ctx['alerts'] = alerts
    ctx['metrics'] = metrics
    return {
        'start': ctx['start'], 'monthEnd': ctx['monthEnd'],
        'horizonEnd': ctx['horizonEnd'], 'options': ctx['options'],
        'metrics': metrics, 'weekly': weekly_summary, 'weeklyRows': weekly_rows,
        'weeklyHasTargets': has_weekly_targets, 'platformStats': platform_stats,
        'alerts': alerts, 'machines': ctx['machines'],
        'chambers': ctx['chambers'], 'cards': ctx['cards'],
        'pmRecords': ctx['pmRecords'], 'borrows': ctx['borrows'],
        'batches': ctx['batches'], 'cpTasks': cp_tasks, 'lots': ctx['lots'],
        'wip': ctx['wip'], 'data': ctx['data'],
        'importDiagnostics': ctx['data'].get('importDiagnostics'),
        'changeovers': ctx['changeovers'],
    }


def split_load(values, start, begin, end):
    begin = max(begin, start)
    end = min(end, start + len(values) * DAY)
    if end <= begin:
        return
    index = int(math.floor((begin - start) / DAY))
    last = int(math.floor((end - start - 1) / DAY))
    while index <= last and index < len(values):
        slice_start = max(begin, start + index * DAY)
        slice_end = min(end, start + (index + 1) * DAY)
        if slice_end > slice_start:
            values[index] += slice_end - slice_start
        index += 1


def make_json_safe(value):
    """Convert non-finite floats to null and datetime values to ISO strings."""
    if isinstance(value, dict):
        return {str(key): make_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [make_json_safe(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def input_fingerprint(data):
    def canonical(value):
        if type(value) is float and value.is_integer():
            return int(value)
        if isinstance(value, (list, tuple)):
            return [canonical(item) for item in value]
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        return value

    keys = ('mps', 'lots', 'flows', 'recipes', 'eqp', 'bakeResources', 'pm', 'borrow', 'wip',
            'weekly', 'constraints', 'cardSetupMinutes', 'explicitCardTypes', 'downtime', 'utilizationWindow',
            'actuals', 'importDiagnostics', 'borrowTwoWaferGrace', 'asOf', 'emergency', 'lotProgress',
            'temperatureSetupMinutes', 'bakeBatchWaferLimit', 'physicalCardCapacity',
            'strictMonthlyCompletion', 'waferResume')
    fingerprint = {key: data[key] for key in keys if key in data}
    fingerprint['period'] = [data['meta']['start'], data['meta']['days']]
    encoded = json.dumps(canonical(fingerprint), sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def run(data, options=None):
    from optimizer import search_schedules

    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    options = dict(options or {})
    if options.get('optimizationObjective', PRODUCT_LEXIMIN) not in (OVERALL_MPS, PRODUCT_LEXIMIN):
        raise ValueError('optimizationObjective 须为 overall-mps 或 product-leximin')
    options['strategy'] = 'attainment'
    borrow_grace = options.get('borrowTwoWaferGrace', data.get('borrowTwoWaferGrace', False))
    if type(borrow_grace) is not bool:
        raise ValueError('borrowTwoWaferGrace 须为布尔值')
    if borrow_grace:
        options['borrowTwoWaferGrace'] = True
    raw_window = options.get('bakeWindowHours')
    if raw_window is None:
        windows = [0, 4, 8]
    elif isinstance(raw_window, (list, tuple)):
        windows = list(raw_window)
    else:
        windows = [raw_window]
    started = time.monotonic()
    if not windows:
        windows = [0]
    if len(windows) > 8 or any(
            isinstance(w, bool) or not isinstance(w, (int, float))
            or not math.isfinite(w) or not 0 <= w <= 24 for w in windows):
        raise ValueError('BAKE 等待窗口须为 0 至 24 小时，最多 8 个候选值')
    windows = list(dict.fromkeys(windows))
    best = search_schedules(data, options, windows, simulate)
    draft = best.pop('_overallDraft', None)
    decoded = best.pop('_decodedContext', None)
    if decoded is not None:
        if overall_mode(options):
            try:
                best = apply_cp_delivery_stages(best, decoded, options)
            except Exception as error:
                best['optimization']['referenceStageFailure'] = type(error).__name__
        else:
            best = apply_cp_delivery_stages(best, decoded, options)
    if overall_mode(options):
        best = _select_overall_plan(data, best, draft, options)
    best['runMs'] = int((time.monotonic() - started) * 1000)
    best['changeovers']['inputSha256'] = input_fingerprint(data)
    best['runAt'] = datetime.now(timezone.utc).isoformat(
        timespec='milliseconds').replace('+00:00', 'Z')
    return make_json_safe(best)


def _select_overall_plan(data, reference, draft, options):
    from diagnostics import inspect_run
    from optimizer import _compare_delivery, overall_objective, overall_summary

    def audit(candidate):
        findings, _ = inspect_run({'input': data, 'result': candidate})
        return [item for item in findings if item['code'].startswith('R')]

    reference_hard = audit(reference)
    reference_objective = overall_objective(reference)
    report = {'noAdditionalDecodes': True, 'referenceTrial': reference['optimization']['selectedTrial'],
              'referenceStage': reference['optimization']['selectedPlanStage'],
              'reference': overall_summary(reference), 'referenceRankKey': list(reference_objective),
              'referenceHardViolations': reference_hard}
    legacy_stages = ('cpCrossPlatformExchange', 'cpCrossPlatformSecondRound', 'cpSameMachineMerge',
                     'cp1DeadlineRefinement', 'lotDeliveryRepair', 'lotFinalCpRepair',
                     'lotSameProductFinalSwap', 'borrowTwoWaferGrace', 'cpBlockReassignment', 'cpReassignment')
    report['referenceGraphStages'] = {
        k: {field: stage[field] for field in ('applied', 'graphEvaluations', 'calibrationEvaluations',
                                             'runtimeMs', 'jointTail') if field in stage}
        for k in legacy_stages if (stage := reference['optimization'].get(k)) is not None
    }
    selected = reference
    if draft:
        candidate, ctx = dict(draft['result']), draft['decoded']
        candidate.pop('_decodedContext', None)
        policy = copy.deepcopy(draft['policy'])
        for name in ('operationBias', 'monthEndRouteTailMs'):
            if policy and name in policy:
                policy[name] = [[*key, value] for key, value in policy[name].items()]
        opt = {k: v for k, v in reference['optimization'].items() if k not in legacy_stages}
        opt.update(selected=overall_summary(candidate), selectedTrial=draft['trial'], selectedPolicyParameters=policy,
                   selectedPolicy=policy['name'] if policy else 'legacy', selectedPlanStage=draft['source'])
        candidate.update(trials=reference['trials'], optimization=opt)
        raw = dict(candidate, optimization=copy.deepcopy(opt))
        if ctx is not None:
            from cp_reassignment import reassign_cp

            ctx['options'] = dict(ctx['options'], optimizationObjective=OVERALL_MPS)
            try:
                if options.get('gaCpBlocks', True) and opt['algorithm'] == 'ga':
                    candidate, ctx = _apply_protected_cp_stage(candidate, ctx, 'cpBlockReassignment',
                                                                'cp-block-reassignment', reassign_cp, blocks=True)
                candidate = apply_cp_delivery_stages(candidate, ctx, options)
            except Exception as error:
                report.update(rawDraftFallback='post-processing-error', failedStageType=type(error).__name__)
                candidate = raw
        key = overall_objective(candidate)
        hard = audit(candidate)
        report.update(attemptedRefinementRankKey=list(key), attemptedRefinementHardViolations=hard)
        if hard or key < draft['score']:
            report.update(rawDraftFallback='post-processing-audit' if hard else 'post-processing-rank')
            candidate, key, hard = raw, draft['score'], []
        report.update(draftTrial=draft['trial'], draftSource=draft['source'], draftRankKey=list(draft['score']),
                      refinedRankKey=list(key), refinedHardViolations=hard,
                      comparison=_compare_delivery(reference, candidate, report['referenceTrial'], 'overall-mps'))
        if not hard and (reference_hard or key > reference_objective):
            selected = candidate
    if selected is reference and reference_hard:
        raise ValueError('可行候选未通过排程硬约束核验')
    report['selected'] = 'overall-ranked' if selected is not reference else 'previous-release-reference'
    if draft and selected is reference:
        report['comparedGraphStages'] = {k: candidate['optimization'][k]
                                         for k in legacy_stages if k in candidate['optimization']}
    selected['optimization']['overallComparison'] = report
    selected['optimization']['candidatePortfolioReference'] = '4dad300'
    selected['optimization']['selected'] = overall_summary(selected)
    selected['options'] = dict(selected['options'], optimizationObjective=OVERALL_MPS)
    return selected


def apply_cp_exchange(incumbent, decoded, options):
    from cp_exchange import exchange_cp

    result, _ = _apply_protected_cp_stage(
        incumbent, decoded, 'cpCrossPlatformExchange', 'cp-cross-platform-exchange',
        exchange_cp, evaluation_budget=options.get('gaCpCrossPlatformBudget', 1600))
    return result


def apply_cp_delivery_stages(incumbent, decoded, options):
    from cp_delivery import advance_cp1_deadlines, merge_cp_campaigns
    from cp_exchange import exchange_cp

    if options.get('gaCpCrossPlatformExchange'):
        incumbent, decoded = _apply_protected_cp_stage(
            incumbent, decoded, 'cpCrossPlatformExchange', 'cp-cross-platform-exchange',
            exchange_cp, evaluation_budget=options.get('gaCpCrossPlatformBudget', 1600))
        if options.get('gaCpIterativeRefinement') and incumbent['optimization']['cpCrossPlatformExchange']['applied']:
            incumbent, decoded = _apply_protected_cp_stage(
                incumbent, decoded, 'cpCrossPlatformSecondRound', 'cp-cross-platform-second-round',
                exchange_cp, evaluation_budget=450)
        elif options.get('gaCpIterativeRefinement'):
            incumbent['optimization']['cpCrossPlatformSecondRound'] = {
                'applied': False, 'graphEvaluations': 0, 'runtimeMs': 0, 'skipReason': 'first-round-unchanged'}
    if options.get('gaCpIterativeRefinement'):
        incumbent, decoded = _apply_protected_cp_stage(
            incumbent, decoded, 'cpSameMachineMerge', 'cp-same-machine-merge', merge_cp_campaigns)
    if options.get('gaCp1DeadlineRefinement'):
        incumbent, decoded = _apply_protected_cp_stage(
            incumbent, decoded, 'cp1DeadlineRefinement', 'cp1-deadline-refinement', advance_cp1_deadlines)
    if options.get('gaLotDeliveryRepair'):
        from lot_delivery_repair import DEFAULT_BUDGET, repair_lot_delivery

        final_cp = options.get('gaLotFinalCpRepair', False)
        incumbent, decoded = _apply_protected_cp_stage(
            incumbent, decoded, 'lotDeliveryRepair', 'lot-delivery-bottleneck-repair', repair_lot_delivery,
            calibration_in_budget=final_cp,
            suffix_card=options.get('gaLotSuffixCardRepair', False))
        if final_cp:
            from final_cp_repair import repair_final_cp

            prior = incumbent['optimization']['lotDeliveryRepair']
            used = prior['graphEvaluations'] + prior['calibrationEvaluations']
            aggregate = overall_mode(decoded['options'])
            protected = [row['lotKey'] for row in prior.get('newMonthLots', ())] if prior['applied'] and not aggregate else ()
            incumbent, decoded = _apply_protected_cp_stage(
                incumbent, decoded, 'lotFinalCpRepair', 'lot-final-cp-tail-repair', repair_final_cp,
                budget=DEFAULT_BUDGET - used, protected_lots=protected,
                same_state_backfill=options.get('gaLotSameStateBackfill', False),
                critical_card_reuse=options.get('gaCriticalFinishCardReuse', False))
            tail = incumbent['optimization']['lotFinalCpRepair']
            tail['sharedGraphBudget'] = DEFAULT_BUDGET
            tail['sharedGraphCalls'] = used + tail['graphEvaluations'] + tail['calibrationEvaluations']
            if options.get('gaSameProductFinalCpSwap'):
                from same_product_final_swap import repair_same_product_swap

                used = tail['sharedGraphCalls']
                if tail['applied'] and not aggregate:
                    protected = [*protected, *(row['lotKey'] for row in tail['newMonthLots'])]
                incumbent, decoded = _apply_protected_cp_stage(
                    incumbent, decoded, 'lotSameProductFinalSwap', 'lot-same-product-final-cp-swap',
                    repair_same_product_swap, budget=DEFAULT_BUDGET - used, protected_lots=protected)
                swap = incumbent['optimization']['lotSameProductFinalSwap']
                swap['sharedGraphBudget'] = DEFAULT_BUDGET
                swap['sharedGraphCalls'] = used + swap['graphEvaluations'] + swap['calibrationEvaluations']
    if options.get('borrowTwoWaferGrace'):
        from borrow_grace import repair_borrow_grace

        incumbent, _ = _apply_protected_cp_stage(
            incumbent, decoded, 'borrowTwoWaferGrace', 'borrow-two-wafer-grace', repair_borrow_grace,
            audit_alternate=True)
    return incumbent


def _apply_protected_cp_stage(incumbent, decoded, report_key, stage, search, *, audit_alternate=False, **search_options):
    from optimizer import summary

    audited_after = audited_result = audited_report = None

    def validate_joint(context, candidate_report):
        nonlocal audited_after, audited_result, audited_report
        audited_after, audited_report = candidate_report['after'], candidate_report
        audited_result = _audit_protected_cp_candidate(incumbent, context, candidate_report)
        return audited_result is not None

    if audit_alternate:
        search_options['validate_joint'] = validate_joint
    started = time.perf_counter()
    working = copy.deepcopy(decoded)
    copy_ms = round(1000 * (time.perf_counter() - started), 2)
    report = search(working, gap, **search_options)
    report['copyMs'] = copy_ms
    optimization = incumbent['optimization']
    optimization[report_key] = report
    if 'before' in report:
        report['before']['preparationWindowMinutes'] = incumbent['metrics']['preparationWindowMinutes']
        report['after']['preparationWindowMinutes'] = incumbent['metrics']['preparationWindowMinutes']
    if not report['applied']:
        report['stageRuntimeMs'] = round(1000 * (time.perf_counter() - started), 2)
        return incumbent, decoded
    if audited_result is not None and report['after'] is audited_after:
        improved = audited_result
        report.update({key: audited_report[key] for key in ('renderMs', 'auditMs', 'hardViolations')})
    else:
        improved = _audit_protected_cp_candidate(incumbent, working, report)
    report['stageRuntimeMs'] = round(1000 * (time.perf_counter() - started), 2)
    if improved is None:
        report.update(applied=False, skipReason='final-audit-failed', trialAfter=report['after'], after=report['before'])
        return incumbent, decoded
    report['after']['preparationWindowMinutes'] = improved['metrics']['preparationWindowMinutes']
    if overall_mode(working['options']):
        original = {p['ppn']: p['predicted'] for p in incumbent['productStats']}
        current = {p['ppn']: p['predicted'] for p in improved['productStats']}
        report['deliveryDeltaByPpn'] = signed_changes(original, current)
        a = {lot['key']: lot for lot in incumbent['lots'] if incumbent['start'] <= lot['complete'] < incumbent['monthEnd']}
        b = {lot['key']: lot for lot in improved['lots'] if improved['start'] <= lot['complete'] < improved['monthEnd']}
        for field, difference, rows in (('newMonthLots', b.keys() - a.keys(), b), ('lostMonthLots', a.keys() - b.keys(), a)):
            report[field] = [{'lotKey': key, 'lotId': rows[key]['id'], 'ppn': rows[key]['prod'],
                              'wafer': rows[key]['wafer'], 'complete': rows[key]['complete']} for key in sorted(difference)]
    improved.update(optimization=optimization, trials=incumbent['trials'])
    optimization.update(selected=summary(improved), selectedPlanStage=report.get('solutionStage', stage))
    return improved, working


def _audit_protected_cp_candidate(incumbent, working, report):
    from diagnostics import inspect_run
    from optimizer import _delivery_shortfalls, _schedule_ends, _whole_schedule_changeovers, overall_objective

    audit_started = time.perf_counter()
    improved = render_decoded_schedule(working, report['after']['occupiedThrough'], True)
    report['renderMs'] = round(1000 * (time.perf_counter() - audit_started), 2)
    audit_started = time.perf_counter()
    check, _ = inspect_run({'input': working['data'], 'result': improved})
    report['auditMs'] = round(1000 * (time.perf_counter() - audit_started), 2)
    hard = [item for item in check if item['code'].startswith('R')]
    report['hardViolations'] = hard
    before, after = _schedule_ends(incumbent), _schedule_ends(improved)
    types = {machine['id']: machine['type'] for machine in improved['machines']}
    if (hard or any(task['type'] != types.get(task['machine']) for task in improved['cpTasks']) or
            improved['metrics']['completedWafers'] != report['after']['completedWafers'] or
            improved['metrics']['changeovers'] != report['after']['changeovers'] or
            _whole_schedule_changeovers(improved) != report['after']['wholeScheduleChangeovers']):
        return None
    if overall_mode(working['options']):
        fixed_tie = report.get('selected', {}).get('searchScope') == 'fixed-wip'
        current, prior = overall_objective(improved), overall_objective(incumbent)
        return improved if current > prior or (fixed_tie and current == prior) else None
    if (_delivery_shortfalls(improved, incumbent) or any(after[key] > value for key, value in before.items()) or
            improved['metrics']['completedWafers'] < incumbent['metrics']['completedWafers'] or
            improved['metrics']['changeovers'] > incumbent['metrics']['changeovers'] or
            _whole_schedule_changeovers(improved) > _whole_schedule_changeovers(incumbent) or
            improved['metrics']['unscheduledLots'] != incumbent['metrics']['unscheduledLots']):
        return None
    return improved


run_schedule = run


def compact_result(result):
    """Trim duplicate references before sending the result to the browser.

    The full result stays available to Python tools and tests. The browser only
    needs one copy of each lot, task and batch; batch.lots keeps the small
    summary used by the batch drawer and diagnostics.
    """
    compact = dict(result)
    compact.pop('data', None)
    lots = []
    for source in compact.get('lots') or []:
        lot = dict(source)
        for key in ('allowedTypes', 'bakeOp', 'qtOp', 'remainingMs'):
            lot.pop(key, None)
        lots.append(lot)
    compact['lots'] = lots
    batches = []
    for source in compact.get('batches') or []:
        batch = dict(source)
        batch['lots'] = [{
            'id': lot['id'], 'key': lot.get('key'), 'prod': lot['prod'],
            'platform': lot['platform'], 'wafer': lot['wafer'],
        } for lot in source.get('lots') or []]
        batches.append(batch)
    compact['batches'] = batches
    batch_map = {batch['id']: batch for batch in batches}
    chambers = []
    for source in compact.get('chambers') or []:
        chamber = dict(source)
        chamber.pop('_blocks', None)
        chamber.pop('daily', None)
        chamber.pop('reserved', None)
        chamber['batches'] = [batch_map[batch['id']]
                              for batch in source.get('batches') or []
                              if batch['id'] in batch_map]
        chambers.append(chamber)
    compact['chambers'] = chambers
    machines = []
    for source in compact.get('machines') or []:
        machine = dict(source)
        machine.pop('_blocks', None)
        machine.pop('cardUpdatedAt', None)
        machine.pop('daily', None)
        machine.pop('intervals', None)
        machines.append(machine)
    compact['machines'] = machines
    return compact
