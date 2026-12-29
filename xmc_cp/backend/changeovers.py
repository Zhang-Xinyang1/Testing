"""CP setup and monthly transition accounting for the XMC work-time rules."""
from collections import Counter
from functools import lru_cache
import re

CHANGE_TYPES = ('recipe-only', 'card-only', 'recipe-and-card', 'unclassified')
REFERENCE_MINUTES = 120


@lru_cache(maxsize=4096)
def temperature_code(recipe):
    codes = set(re.findall(r'(?<![A-Z0-9])X[0-9]+(?![A-Z0-9])', recipe or ''))
    return next(iter(codes)) if len(codes) == 1 else None


def switches_x1_x2(previous_recipe, recipe):
    return {temperature_code(previous_recipe), temperature_code(recipe)} == {'X1', 'X2'}


def transition(previous_recipe, previous_card, recipe, card, card_minutes, empty=False, *,
               temperature_minutes=None, uniform=True):
    recipe_known = bool(previous_recipe and recipe)
    card_known = bool(previous_card and card)
    recipe_changed = previous_recipe != recipe if recipe_known else None
    card_changed = previous_card != card if card_known else None
    if recipe_known and card_known:
        category = {
            (True, False): 'recipe-only', (False, True): 'card-only',
            (True, True): 'recipe-and-card', (False, False): 'unchanged',
        }[recipe_changed, card_changed]
    else:
        category = 'initial-install' if empty else (
            'unclassified' if recipe_changed or card_changed else 'unknown')
    changed = any(flag is not False for flag in (recipe_changed, card_changed))
    minutes = REFERENCE_MINUTES if changed else 0
    if temperature_minutes is not None and switches_x1_x2(previous_recipe, recipe):
        minutes = temperature_minutes
    recipe_setup, card_setup = minutes, 0
    return category, recipe_setup, card_setup


def operation_snapshot(source, kind, timestamp=None):
    return {
        'kind': kind, 'start': timestamp, 'lotId': source.get('lotId'),
        'lotKey': source.get('lotKey'), 'ppn': source.get('prod'),
        'step': source.get('step'), 'opIndex': source.get('opIndex'),
        'recipe': source.get('recipe') or None,
        'card': None if source.get('cardInferred') else source.get('card') or None,
        'temperature': temperature_code(source.get('recipe')),
    }


def machine_changeovers(machine, start, end, parse_time, explain, *, count_initial=False):
    previous = operation_snapshot({'recipe': machine['initialRecipe'], 'card': machine['initialCard']}, 'initial')
    instant_key = 'blockStart' if count_initial else 'start'
    production = [(task[instant_key], 'production', task) for task in machine['tasks']
                  if task[instant_key] < end]
    production.extend((parse_time(wip['start']), 'wip', wip) for wip in machine['wip']
                      if parse_time(wip['end']) >= start and parse_time(wip['start']) < end)
    counts = dict.fromkeys(CHANGE_TYPES, 0)
    statuses = Counter()
    preparation = 0
    events = []
    for instant, kind, source in sorted(production, key=lambda op: op[0]):
        current = operation_snapshot(source, kind, instant)
        if kind == 'production':
            category = source['setupCategory']
            minutes = source['setup'] / 60000
        else:
            category, _, _ = transition(previous['recipe'], previous['card'], current['recipe'], current['card'], {})
            minutes = None
        if instant >= start:
            counted = (count_initial or previous['kind'] != 'initial') and category in counts
            if counted:
                counts[category] += 1
                preparation += minutes or 0
            if counted:
                status = 'counted'
            elif previous['kind'] == 'initial':
                status = 'initial'
            elif category == 'unknown':
                status = 'unknown'
            else:
                status = 'unchanged'
            if status != 'unchanged':
                statuses[status] += 1
                if explain:
                    from_temp, to_temp = previous['temperature'], current['temperature']
                    events.append({
                        'machine': machine['id'], 'start': instant, 'category': category,
                        'status': status, 'counted': counted, 'before': previous, 'after': current,
                        'decisionTime': source.get('blockStart'), 'prepMinutes': minutes,
                        'temperatureChanged': from_temp != to_temp if from_temp and to_temp else None,
                        'opportunity': source.get('changeoverOpportunity'),
                        'knownDifference': bool(
                            (previous['recipe'] and current['recipe'] and previous['recipe'] != current['recipe'])
                            or (previous['card'] and current['card'] and previous['card'] != current['card'])),
                    })
        previous = current
    machine['changeoverCounts'] = counts
    machine['changeoverCount'] = sum(counts.values())
    machine['changeoverStatuses'] = dict(statuses)
    machine['changeoverEvents'] = events
    machine['changeoverPrepMinutes'] = preparation


def summarize_changeovers(machines, start, end, explain):
    counts = {key: sum(machine['changeoverCounts'][key] for machine in machines) for key in CHANGE_TYPES}
    report = {
        'start': start, 'end': end, 'total': sum(counts.values()), 'categories': counts,
        'initialEvents': sum(m['changeoverStatuses'].get('initial', 0) for m in machines),
        'unknownEvents': sum(m['changeoverStatuses'].get('unknown', 0) for m in machines),
        'confirmedPreparationMinutes': sum(m['changeoverPrepMinutes'] for m in machines),
    }
    if not explain:
        return report
    routes = Counter()
    short_runs, reversal_rows = [], []
    hotspots = []
    opportunities = 0
    all_events = []
    for machine in machines:
        events = machine['changeoverEvents']
        all_events.extend(events)
        counted = [event for event in events if event['counted']]
        for event in counted:
            before, after = event['before'], event['after']
            if event['category'] != 'unclassified':
                routes[before['recipe'], before['card'], after['recipe'], after['card']] += 1
            opportunity = event['opportunity'] or {}
            opportunities += opportunity.get('status') == 'review-opportunity'
        short, reversals = 0, 0
        for first, second in zip(counted, counted[1:]):
            # A missing intervening decision invalidates a sequence inference.
            if (first['category'] == 'unclassified' or second['category'] == 'unclassified'
                    or any(first['start'] < item['start'] < second['start'] and not item['counted']
                           for item in events)):
                continue
            a, b, c = first['before'], first['after'], second['after']
            state = lambda op: (op['recipe'], op['card'])
            if state(b) != state(second['before']):
                continue
            between = [task for task in machine['tasks'] if first['start'] <= task['start'] < second['start']]
            if len(between) == 1 and b['kind'] == 'production' and second['before']['kind'] == 'production':
                short += 1
                run = {'machine': machine['id'], 'start': first['start'], 'end': second['start'],
                       'before': a, 'middle': b, 'after': c}
                short_runs.append(run)
                if state(a) == state(c):
                    reversals += 1
                    reversal_rows.append(run)
        hotspots.append({'machine': machine['id'], 'count': machine['changeoverCount'],
                         'categories': machine['changeoverCounts'], 'shortRuns': short, 'reversals': reversals})
    report.update(
        events=sorted(all_events, key=lambda item: (item['start'], item['machine'])),
        hotspots=sorted(hotspots, key=lambda item: (-item['count'], item['machine'])),
        topTransitions=[{'fromRecipe': a, 'fromCard': b, 'toRecipe': c, 'toCard': d, 'count': quantity}
                        for (a, b, c, d), quantity in routes.most_common(20)],
        shortRuns=short_runs, reversals=reversal_rows, opportunities=opportunities,
        temperatureChanges=sum(event['counted'] and event['temperatureChanged'] is True for event in all_events),
        unknownTemperature=sum(event['counted'] and event['temperatureChanged'] is None for event in all_events),
    )
    return report


def diagnostic_export(result):
    return {key: result.get(key) for key in
            ('changeovers', 'metrics', 'optimization', 'trials', 'runMs', 'runAt',
             'mpsPeriod', 'productStats', 'weeklyRows', 'importDiagnostics')}
