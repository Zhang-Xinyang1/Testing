"""Build fresh exact-solver hints with Recipe-aware production dispatch."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from statistics import median
from time import monotonic, process_time

from diagnostics import inspect_run
from input_rules import flow_product, resolve_wip, row_key
from optimizer import _month_end_policy, overall_objective
from platforms import card_type_allows, clean_type, dedicated_card_types, normalize_platforms
from schedule_ranking import OVERALL_MPS
from scheduler import (DAY, HOUR, MIN, _busy_ms, _parse_route, groups, initialize_resources,
                       input_fingerprint, make_json_safe, parse_date, place_plans, simulate)


@dataclass(frozen=True)
class _Work:
    key: tuple
    release: float
    recipe: str
    duration: float
    choices: tuple


@dataclass(frozen=True)
class _Trial:
    name: str
    allocation: str
    affinity: float
    hold: float
    work: float
    tail: float
    stage: float
    bake: str
    recipe_weight: float
    close_hours: float = 0
    close_affinity: float | None = None
    post_affinity: float | None = None


TRIALS = (
    _Trial('open-campaign', 'open', .40, 1, .26, .75, -.20, 'balanced', .04),
    _Trial('directional-campaign', 'directional', .40, .5, .28, .85, -.15, 'balanced', .04),
    _Trial('directional-feed', 'directional', .28, 0, .35, 1.20, .08, 'short', .03),
    _Trial('directional-continuity', 'directional', .68, .75, .18, .75, -.18, 'balanced', .02),
    _Trial('capacity-campaign', 'capacity', .45, .4, .30, .75, -.15, 'balanced', .04),
    _Trial('capacity-feed', 'capacity', .26, 0, .36, 1.05, .10, 'short', .02),
    _Trial('directional-homes', 'directional', 2, .5, .36, 1.05, -.15, 'short', .03),
    _Trial('capacity-wait', 'capacity', .35, 1.5, .30, .85, -.10, 'long', .05),
    _Trial('open-feed', 'open', .25, 0, .32, 1.05, .12, 'short', .03),
    _Trial('directional-low-hold', 'directional', .68, .15, .18, .75, -.18, 'balanced', .02),
    _Trial('directional-strong', 'directional', .84, .75, .18, .75, -.18, 'balanced', .02),
    _Trial('directional-urgent', 'directional', .68, .4, .15, 1.25, -.10, 'balanced', .02),
    _Trial('directional-homes-balanced', 'directional', 2, 0, .30, .85, -.10, 'balanced', .03),
    _Trial('directional-homes-feed', 'directional', 2, .4, .40, 1.15, .10, 'short', .02),
    _Trial('directional-low-hold-post', 'directional', .68, .15, .18, .75, -.18, 'balanced', .02,
           post_affinity=1),
    _Trial('directional-low-hold-close', 'directional', .68, .15, .18, .75, -.18, 'balanced', .02,
           close_hours=84, close_affinity=.42, post_affinity=1),
    _Trial('directional-homes-close', 'directional', 2, 0, .30, .85, -.10, 'balanced', .03,
           close_hours=72, close_affinity=.55, post_affinity=2),
    _Trial('directional-homes-close-early', 'directional', 2, .2, .36, .95, -.04, 'balanced', .03,
           close_hours=120, close_affinity=.65, post_affinity=2),
)


def _resources(data, start, end):
    ctx = dict(data=data, start=start, wip=data['wip'], machineMap={}, machines=[],
               eqpByType={}, chambers=[], pmRecords=[], borrows=[])
    initialize_resources(ctx)
    issues = place_plans(ctx)
    if issues:
        raise ValueError('；'.join(issues))
    machines = [machine for machine in ctx['machines'] if machine['available']]
    capacity = Counter()
    for machine in machines:
        busy = _busy_ms(machine['pm'] + machine['reserved'], start, end)
        capacity[machine['type']] += max(0, end - start - busy)
    return machines, capacity


def _recipe_groups(data, machines):
    restrictions = dedicated_card_types(data)
    denied = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    result = {}
    for row in data.get('recipes', ()):
        recipe = row['recipe']
        result[recipe] = {machine['type'] for machine in machines
                          if (machine['id'], recipe) not in denied and any(
                              card_type_allows(restrictions, card, machine['type']) for card in row['cards'])}
    return result


def _raw_work(data, recipe_groups, start, end):
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    work, bake_arrivals = [], defaultdict(list)
    for index, row in enumerate(data.get('lots') or []):
        key = row_key(index)
        if key in excluded:
            continue
        product = flow_product(row[0], row[1], flows)
        route = _parse_route(data, product)
        release = parse_date(row[4])
        ready = release
        platform = set(groups(row[2]))
        for op_index, (step, recipe, amount) in enumerate(route):
            if step.startswith('CP'):
                ready = max(start, ready)
                duration = amount * MIN * row[3]
                choices = tuple(sorted(platform & recipe_groups.get(recipe, set())))
                if choices:
                    work.append(_Work((key, op_index), release, recipe, duration, choices))
                ready += duration
            elif step == 'BAKE':
                ready = max(start, ready)
                if ready < end:
                    bake_arrivals[recipe].append(ready)
                ready += (amount + 2) * HOUR
            elif step == 'QTIME1':
                ready += amount * MIN
    return work, bake_arrivals


def _direction(work, capacity, requested):
    if any(value is not None for value in requested):
        if any(value is None for value in requested):
            raise ValueError('Bottleneck, bridge and relief must be supplied together')
        chosen = tuple(clean_type(value) for value in requested)
        if len(set(chosen)) != 3 or set(chosen) - capacity.keys():
            raise ValueError('Campaign machine groups must be distinct RUN groups')
        return chosen
    exclusive = Counter()
    joint = Counter()
    for item in work:
        if len(item.choices) == 1:
            exclusive[item.choices[0]] += item.duration
        elif len(item.choices) == 2:
            joint[item.choices] += item.duration
    if not exclusive or len(capacity) < 3:
        return ()
    bottleneck = max(sorted(exclusive), key=lambda group: exclusive[group] / max(1, capacity[group]))
    candidates = [(next(group for group in choices if group != bottleneck), amount) for choices, amount in joint.items()
                  if bottleneck in choices]
    if not candidates:
        return ()
    # Find a bridge with both the congested group's flexible work and an exit
    # to a different group. Relative spare time breaks equally plausible paths.
    paths = [(bridge, relief, min(amount, other))
             for bridge, amount in candidates
             for choices, other in joint.items() if bridge in choices and bottleneck not in choices
             for relief in choices if relief != bridge]
    if not paths:
        return ()
    bridge, relief, _ = max(sorted(paths), key=lambda path: (path[2], capacity[path[1]] - exclusive[path[1]]))
    return bottleneck, bridge, relief


def _allocate(work, capacity, direction, start):
    if not direction:
        return {}, {}
    bottleneck, bridge, relief = direction
    preferred = {frozenset((bottleneck, bridge)): bridge, frozenset((bridge, relief)): relief}
    directional, balanced = {}, {}
    remaining = capacity.copy()
    campaigns = defaultdict(list)
    for item in work:
        desired = preferred.get(frozenset(item.choices))
        if len(item.choices) == 1:
            remaining[item.choices[0]] -= item.duration
        elif desired is not None:
            directional[item.key] = (desired,)
            wave = int((item.release - start) // DAY)
            campaigns[(wave, item.recipe, item.choices)].append(item)
    for campaign, items in sorted(campaigns.items(), key=lambda row: (row[0][0], -sum(
            item.duration for item in row[1]), row[0][1:])):
        choices = campaign[2]
        desired = preferred[frozenset(choices)]
        needed = sum(item.duration for item in items)
        other = next(group for group in choices if group != desired)
        selected = desired
        if other != bottleneck and remaining[desired] < needed and remaining[other] > remaining[desired]:
            selected = other
        remaining[selected] -= needed
        balanced.update((item.key, (selected,)) for item in items)
    return directional, balanced


def _bake_waits(arrivals, options):
    configured = options.get('bakeWindowHours')
    if isinstance(configured, (int, float)):
        configured = [configured]
    if configured is not None and (not isinstance(configured, (list, tuple)) or any(
            type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 24 for value in configured)):
        raise ValueError('BAKE waiting windows must be finite hours in [0, 24]')
    fills = []
    for times in arrivals.values():
        times.sort()
        fills.extend((right - left) / HOUR for left, right in zip(times, times[3:]))
    demand_wait = max(0.5, min(4, median(fills))) if fills else 2
    if configured:
        ordered = sorted(configured)
        return dict(short=ordered[0], balanced=min(ordered, key=lambda item: abs(item - demand_wait)), long=ordered[-1])
    return dict(short=0, balanced=round(demand_wait, 2), long=round(demand_wait + 2, 2))


def _policy(trial, limits, recipes, machines, month_end):
    mounted = Counter(machine.get('initialRecipe') for machine in machines)
    top = max(recipes.values(), default=1)
    abundance = max(mounted.values(), default=1)
    # All grouping uses exact Recipe/card identity and real measured work.
    # Adjacent ordinals or synthetic Recipe naming patterns have no role.
    bias = {recipe: -trial.recipe_weight * (duration / top) * (1 + mounted[recipe] / abundance) / 2
            for recipe, duration in recipes.items()}
    policy = dict(name=trial.name, recipeAffinity=trial.affinity, holdHours=trial.hold,
                  workWeight=trial.work, tailWeight=trial.tail, stageWeight=trial.stage,
                  recipeBias=bias, _campaignCpTypes=limits)
    if trial.close_affinity is not None or trial.post_affinity is not None:
        policy['lateRecipeAffinityFrom'] = month_end - trial.close_hours * HOUR
    if trial.close_affinity is not None:
        policy['lateRecipeAffinity'] = trial.close_affinity
    if trial.post_affinity is not None:
        policy['postMonthRecipeAffinity'] = trial.post_affinity
    return policy


def _score(schedule):
    rank = overall_objective(schedule)
    return (int(rank[0]), -rank[1], -rank[2], -rank[3], -rank[4])


@dataclass
class _Campaign:
    data: dict
    settings: dict
    fingerprint: str
    direction: tuple
    allocations: dict
    recipes: Counter
    machines: list
    end: float
    waits: dict

    def dispatch(self, trial):
        policy = _policy(trial, self.allocations[trial.allocation], self.recipes, self.machines, self.end)
        return policy, self.waits[trial.bake]


def _prepare_campaign(data, options, bottleneck=None, bridge=None, relief=None):
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    fingerprint = input_fingerprint(data)
    settings = dict(options or {}, optimizationObjective=OVERALL_MPS, explainChanges=True,
                    _captureDecodedContext=False, _reassignCpAfterDecode=False, _reassignCpBlocksAfterDecode=False)
    start = parse_date(data['meta']['start'])
    end = start + data['meta']['days'] * DAY
    machines, capacity = _resources(data, start, end)
    work, arrivals = _raw_work(data, _recipe_groups(data, machines), start, end)
    direction = _direction(work, capacity, (bottleneck, bridge, relief))
    directed, balanced = _allocate(work, capacity, direction, start)
    allocations = {'open': {}, 'directional': directed, 'capacity': balanced}
    recipes = Counter()
    for item in work:
        recipes[item.recipe] += item.duration
    waits = _bake_waits(arrivals, settings)
    return _Campaign(data, settings, fingerprint, direction, allocations, recipes, machines, end, waits)


def generate_campaign_hint(data, options=None, *, max_decodes=6, wall_seconds=None, profile=None,
                           bottleneck=None, bridge=None, relief=None, progress=None,
                           operation_bias=None, priority_after_decodes=0):
    """Decode fresh candidates and return the best complete, audited schedule."""
    if type(max_decodes) is not int or not 1 <= max_decodes <= 32:
        raise ValueError('Campaign decode budget must be an integer from 1 to 32')
    if wall_seconds is not None and (not isfinite(wall_seconds) or wall_seconds <= 0):
        raise ValueError('Campaign wall budget must be positive and finite')
    operation_bias = dict(operation_bias or {})
    if any(type(index) is not int or index < 0 or not isinstance(key, str) or not isfinite(value)
           for (key, index), value in operation_bias.items()):
        raise ValueError('Invalid lot row key, operation index or dispatch bias')
    if (type(priority_after_decodes) is not int or not 0 <= priority_after_decodes < max_decodes
            or (priority_after_decodes and (not operation_bias or profile is not None))):
        raise ValueError('Delayed campaign priority needs target operations and an unpinned profile')
    known = {trial.name: trial for trial in TRIALS}
    if profile is not None and profile not in known:
        raise ValueError('Unknown campaign profile: ' + profile)
    started = monotonic()
    started_cpu = process_time()
    campaign = _prepare_campaign(data, options, bottleneck, bridge, relief)
    data, settings, fingerprint = campaign.data, campaign.settings, campaign.fingerprint
    direction, waits = campaign.direction, campaign.waits
    prepared = monotonic()
    source_trials = [known[profile]] if profile else list(TRIALS)
    attempts, best, best_policy, best_window, best_index = [], None, None, None, None
    seen = set()
    for index in range(max_decodes):
        if wall_seconds is not None and attempts:
            estimate = max(1, median(row['decodeSeconds'] + row['productionAuditSeconds'] for row in attempts))
            if monotonic() - started + estimate >= wall_seconds:
                break
        if index < len(source_trials):
            trial = source_trials[index]
            policy, window = campaign.dispatch(trial)
            label = trial.name
            allocation = trial.allocation
        elif profile is not None:
            break
        elif best is not None:
            policy = _month_end_policy(best, best_policy) or dict(best_policy)
            # Vary only around a schedule produced from this source invocation.
            bake_choices = tuple(dict.fromkeys([best_window, *waits.values()]))
            phase = index - len(source_trials)
            window = bake_choices[phase % len(bake_choices)]
            policy['holdHours'] = (0, .3, .8, 1.5)[phase // len(bake_choices) % 4]
            label = 'fresh-campaign-refinement'
            allocation = 'refinement'
        else:
            break
        bias_scale = None
        if operation_bias and index >= priority_after_decodes:
            if priority_after_decodes and best is not None:
                policy = dict(best_policy)
                window = best_window
                label, allocation = 'targeted-campaign-refinement', 'refinement'
            offset = index - priority_after_decodes
            bias_scale = (0.5, 1, 2, 4)[offset % 4] if priority_after_decodes else 1
            if priority_after_decodes and offset >= 4:
                policy['holdHours'] = (0, .25, .5, 1)[(offset - 4) % 4]
            policy['operationBias'] = dict(policy.get('operationBias', {})) | {
                key: bias * bias_scale for key, bias in operation_bias.items()}
        identity = (label, window, policy.get('holdHours'), bias_scale)
        if identity in seen:
            continue
        seen.add(identity)
        if progress:
            progress(dict(event='campaignDecodeStarted', trial=len(attempts) + 1, profile=label,
                          bakeWindowHours=window, elapsedSeconds=monotonic()-started))
        decode_started = monotonic()
        schedule = simulate(data, dict(settings, bakeWindowHours=window), policy)
        decoded = monotonic()
        schedule['changeovers']['inputSha256'] = fingerprint
        findings, audited_wafers = inspect_run({'input': data, 'result': schedule})
        hard = [finding['code'] for finding in findings if finding['code'].startswith('R')]
        score = _score(schedule)
        ok = not hard and not schedule['metrics']['unscheduledLots'] and score[0] == audited_wafers
        assignments = Counter(task['type'] for task in schedule['cpTasks'])
        row = dict(profile=label, allocation=allocation, bakeWindowHours=window, score=score,
                   decodeSeconds=decoded-decode_started, productionAuditSeconds=monotonic()-decoded,
                   assignedCpOperations=dict(assignments), plannedCpAssignments=len(policy['_campaignCpTypes']),
                   hardViolations=hard, completeVerified=ok, priorityScale=bias_scale)
        attempts.append(row)
        if ok and (best is None or overall_objective(schedule) > overall_objective(best)):
            best, best_policy, best_window, best_index = schedule, policy, window, len(attempts)
        if progress:
            progress(dict(row, event='campaignDecodeFinished', trial=len(attempts)))
    if best is None:
        raise ValueError('Campaign dispatch produced no complete schedule passing production checks')
    elapsed = monotonic() - started
    best['runMs'] = round(elapsed * 1000)
    best['runAt'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    best['optimization'] = dict(algorithm='campaign-hint', objective=OVERALL_MPS, totalDecodes=len(attempts),
                                evaluations=len(attempts), selectedTrial=best_index)
    best['campaignHint'] = dict(direction=list(direction), candidateDecodes=len(attempts), chosenTrial=best_index,
                                wallSeconds=elapsed, cpuSeconds=process_time()-started_cpu,
                                preparationSeconds=prepared-started, requestedDecodeBudget=max_decodes,
                                targetedOperations=len(operation_bias),
                                priorityAfterDecodes=priority_after_decodes,
                                wallBudget=wall_seconds, withinWallBudget=wall_seconds is None or elapsed <= wall_seconds,
                                trials=attempts)
    return make_json_safe(best)
