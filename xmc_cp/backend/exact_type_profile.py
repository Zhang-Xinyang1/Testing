"""Apply replayed necessary recipe/CP-type profiles to a complete CP model."""

from collections import defaultdict
from math import ceil

from ortools.sat.python import cp_model


def replay_full_delivery_type_cover(data, machines, through, regions):
    """Derive type masks using origin-verified calendars, never external capacities."""
    from exact_changeover_bound import _indices, _machine_masks, _machines, _required_work
    from exact_weighted_changeover_bound import _capacities, weighted_changeover_certificate
    from exact_weighted_type_cover import pareto_type_cover
    from scheduler import DAY, parse_date

    start = parse_date(data['meta']['start'])
    stop = start + data['meta']['days'] * DAY
    capacities, _ = _capacities(data, start, stop, conservative=False)
    complete = {machine['type']: capacities.get(machine['type'], 0) for machine in machines}
    report = pareto_type_cover(data, regions, through=through, type_capacity_upper_ms=complete,
                               joint_limit=512, exact_type_introductions=through)
    installed = None
    if report.get('hasRelaxedCover'):
        saturated = report.get('pureTypeIntroductionsLowerBound') == through
        if not saturated:
            weighted = weighted_changeover_certificate(data, list(zip(regions, (65, 35))),
                                                      through=max(0, through - 1), card_prep=True)
            saturated = weighted['monthlyChangeoversLowerBound'] >= through
        if saturated:
            horizon = ceil(stop - start)
            resources, free = _machines(data, start, horizon)
            groups, eligible = _machine_masks(data, resources)
            work, _ = _required_work(data, start, horizon, free, groups, eligible)
            used = 0
            for rows in work.values():
                for job in rows:
                    used |= job.machines
            installed = {resources[index]['id']: event['recipe'] for index in _indices(used)
                         for event in resources[index]['wip']
                         if parse_date(event['end']) >= start and parse_date(event['start']) < start
                         and event.get('recipe')}
    return report, installed


def machines_for_type_profiles(operations, machines, type_order, supported, installed):
    bits = {kind: 1 << index for index, kind in enumerate(type_order)}
    carried = defaultdict(set)
    for machine in machines:
        if installed is not None and machine['id'] in installed:
            carried[installed[machine['id']], machine['type']].add(machine['id'])
    by_recipe = {}
    for recipe, profiles in supported.items():
        allowed = {kind for kind, bit in bits.items() if any(mask & bit for mask in profiles)}
        by_recipe[recipe] = {machine['id'] for machine in machines if machine['type'] in allowed and (
            not carried.get((recipe, machine['type'])) or machine['id'] in carried[recipe, machine['type']])}
    return {(op.lot_key, op.op_index): by_recipe[op.recipe] for op in operations}


def partition_type_cover(cover, decisions):
    """Take the intersection with complementary predicates on used CP types."""
    if not decisions:
        return cover
    if cover.get('jointStatus') != 'COMPLETE':
        raise ValueError('Recipe-type proof branches require a complete joint cover replay')
    recipes, kinds = cover['jointRecipeOrder'], cover['typeOrder']
    if any(item['recipe'] not in recipes or item['machineType'] not in kinds for item, _ in decisions):
        raise ValueError('Unknown recipe or CP type in proof branch')
    conditions = [(recipes.index(item['recipe']), 1 << kinds.index(item['machineType']), positive)
                  for item, positive in decisions]
    rows = [row for row in cover['jointTypeMasks']
            if all(bool(row[index] & bit) == positive for index, bit, positive in conditions)]
    return _joint_subset(cover, rows, partitionJointProfilesBefore=len(cover['jointTypeMasks']))


def _joint_subset(cover, rows, **details):
    recipes = cover['jointRecipeOrder']
    supported = {recipe: sorted({row[index] for row in rows}) for index, recipe in enumerate(recipes)}
    return dict(cover, hasRelaxedCover=bool(rows), supportedTypeMasks=supported, jointTypeMasks=rows,
                jointProfileCount=len(rows), **details)


def prune_typed_card_profiles(data, complete_cover, branch_cover, *, prefix_idle_anchor=None, grid_prefix=False,
                              calendar_propagation=False, owner_separation=None, owner_chain=None,
                              propagate_owner_mounts=False):
    """Filter the branch using a replay of a stronger original-capacity test."""
    if (not branch_cover.get('hasRelaxedCover') or complete_cover.get('jointStatus') != 'COMPLETE'
            or complete_cover.get('pureTypeIntroductionsLowerBound') != complete_cover['through']):
        return branch_cover, {'status': 'not-applicable'}
    from exact_profile_anchor_certificate import EXCLUDED, joint_profile_anchor_certificate
    from exact_joint_profile_identity import require_joint_profile

    parameters = dict(threshold=complete_cover['through'], regions=complete_cover['regions'],
                      prefix_idle_anchor=prefix_idle_anchor)
    if calendar_propagation:
        from exact_profile_calendar_pruning import joint_profile_calendar_certificate

        certificate = joint_profile_calendar_certificate(data, **parameters, include_domains=True, cohort_losses=True,
                                                          owner_separation=owner_separation, owner_chain=owner_chain,
                                                          propagate_owner_mounts=propagate_owner_mounts)
    else:
        certificate = joint_profile_anchor_certificate(data, **parameters, typed_card_cover=True, grid_prefix=grid_prefix)
    profiles = {tuple(require_joint_profile(complete_cover, row['fixedJointProfile'])): row
                for row in certificate['profiles']}
    if profiles.keys() != {tuple(row) for row in complete_cover['jointTypeMasks']}:
        raise ValueError('The typed card-capacity evidence changed the base joint type table')
    base_rows = branch_cover['jointTypeMasks']
    allowed = [row for row in base_rows if profiles[tuple(row)]['outcome'] != EXCLUDED]
    machine_domains = defaultdict(set)
    if calendar_propagation:
        for row in allowed:
            for lot, operation, machines in profiles[tuple(row)]['operationMachineDomains']:
                machine_domains[lot, operation].update(machines)
    separated = ()
    if owner_separation and allowed and all(profiles[tuple(row)]['iterations'][-1].get('ownerSeparation')
                                           for row in allowed):
        separated = (tuple(owner_separation[:3]),)
    chains = ()
    if owner_chain and allowed and all(profiles[tuple(row)]['iterations'][-1].get('orderedOwnerChain') for row in allowed):
        chains = (tuple(owner_chain[:5]),)
    subset = _joint_subset(branch_cover, allowed, calendarMachineDomains=dict(machine_domains),
                           separatedOwners=separated, ownerChains=chains)
    return subset, {
        'status': 'verified', 'certificateSha256': certificate['certificateSha256'],
        'globallyExcludedProfiles': certificate['excludedProfileCount'],
        'branchProfilesBefore': len(base_rows), 'branchProfilesAfter': len(allowed),
        'prefixIdleAnchor': certificate.get('prefixIdleAnchor'),
        'lastMonthlyFinishMs': certificate.get('lastMonthlyFinishMs',
                                                certificate.get('gridPrefixCapacity', {}).get('lastMonthlyFinishMs')),
        'calendarDomainRows': len(machine_domains),
        'separatedOwners': [list(rule) for rule in separated],
        'ownerChains': [list(rule) for rule in chains],
        'propagateOwnerMounts': propagate_owner_mounts,
    }


def add_monthly_type_profiles(model, cp, operations, machines, type_order, supported,
                              installed=None, introduction_cap=None, joint=None, owner_hints=(), separated_owners=(),
                              owner_chains=()):
    """Restrict the set of production types, independent of machine order."""
    type_index = {kind: index for index, kind in enumerate(type_order)}
    machine_types = {cp.machine_indices[machine['id']]: type_index[machine['type']]
                     for machine in machines}
    devices_by_type, carried = defaultdict(list), defaultdict(set)
    for machine, kind in machine_types.items():
        devices_by_type[kind].append(machine)
    for machine, recipe in (installed or {}).items():
        code = cp.machine_indices[machine]
        carried[recipe, machine_types[code]].add(code)
    new_owners = {}
    by_recipe_type = defaultdict(list)
    selectors = 0
    for op in operations:
        if op.present is not None or op.recipe not in supported:
            raise ValueError('Type profiles require all mandatory CP operations and every known recipe')
        assignment = cp.machine_assignment(op.lot_key, op.op_index)
        if isinstance(assignment, int):
            codes = {assignment}
        else:
            domain = assignment.proto.domain
            codes = {value for start, stop in zip(domain[::2], domain[1::2]) for value in range(start, stop + 1)}
        if installed is not None:
            retained = {code for code in codes if not carried.get((op.recipe, machine_types[code]))
                        or code in carried[op.recipe, machine_types[code]]}
            if not retained:
                model.add(False)
                continue
            if retained != codes:
                model.add_linear_expression_in_domain(assignment, cp_model.Domain.from_values(sorted(retained)))
            codes = retained
        type_codes = defaultdict(list)
        for code in sorted(codes):
            type_codes[machine_types[code]].append(code)
        for kind, members in sorted(type_codes.items()):
            selected = 1
            if len(type_codes) > 1:
                selected = model.new_bool_var('cp_selected_type')
                inside = cp_model.Domain.from_values(members)
                complement = sorted(codes - set(members))
                outside = cp_model.Domain.from_values(complement)
                model.add_linear_expression_in_domain(assignment, inside).only_enforce_if(selected)
                model.add_linear_expression_in_domain(assignment, outside).only_enforce_if(~selected)
                selectors += 1
            if installed is not None and not carried.get((op.recipe, kind)):
                key = op.recipe, kind
                if key not in new_owners:
                    new_owners[key] = model.new_int_var_from_domain(
                        cp_model.Domain.from_values(sorted(devices_by_type[kind])), 'new_recipe_type_machine')
                model.add(assignment == new_owners[key]).only_enforce_if(selected)
            by_recipe_type[op.recipe, kind].append(selected)

    introductions, footprints = [], {}
    for recipe, profiles in sorted(supported.items()):
        mask = []
        for kind in range(len(type_order)):
            choices = by_recipe_type.get((recipe, kind), ())
            if not choices:
                continue
            if any(isinstance(value, int) for value in choices):
                observed = 1
            else:
                observed = model.new_bool_var('cp_recipe_used_type')
                model.add_max_equality(observed, choices)
            if introduction_cap is not None and not carried.get((recipe, kind)):
                introductions.append(observed)
            mask.append((1 << kind) * observed)
        if profiles:
            footprint = model.new_int_var_from_domain(cp_model.Domain.from_values(sorted(profiles)), 'required_cp_type_profile')
            model.add(footprint == sum(mask))
            footprints[recipe] = footprint
        else:
            model.add(False)
    if introduction_cap is not None:
        model.add(sum(introductions) == introduction_cap)
    if joint is not None:
        order, rows = joint
        if rows and footprints:
            model.add_allowed_assignments([footprints[recipe] for recipe in order], rows)
        elif not rows:
            model.add(False)
    for kind, first, second in separated_owners:
        index = type_index[kind]
        if (first, index) in new_owners and (second, index) in new_owners:
            model.add(new_owners[first, index] != new_owners[second, index])
        else:
            raise ValueError('The separation certificate requires both active recipe owners on every remaining row')
    for kind, first, second, third, fourth in owner_chains:
        index = type_index[kind]
        keys = [(recipe, index) for recipe in (first, second, third, fourth)]
        if any(key not in new_owners for key in keys):
            raise ValueError('An ordered chain requires all four active recipe owners on every remaining row')
        a, b, c, d = (new_owners[key] for key in keys)
        split = model.new_bool_var('owner_chain_split')
        model.add(a != b).only_enforce_if(split)
        model.add(c != d).only_enforce_if(~split)
    hinted = set()
    for item in owner_hints:
        if not isinstance(item, dict) or set(item) != {'recipe', 'machineType', 'machine'}:
            raise ValueError('A CP owner hint must name a recipe, type and machine')
        key = item['recipe'], type_index.get(item['machineType'])
        machine = cp.machine_indices.get(item['machine'])
        if key in hinted or key not in new_owners or machine_types.get(machine) != key[1]:
            raise ValueError('A CP owner hint must uniquely name an eligible new type owner')
        model.add_hint(new_owners[key], machine)
        hinted.add(key)
    return {'recipes': len(supported), 'machineTypeSelectors': selectors,
            'supportedProfiles': sum(len(profiles) for profiles in supported.values()),
            'jointProfiles': len(joint[1]) if joint is not None else None,
            'hintedTypeOwners': len(hinted),
            'typeIntroductionsUseEntireBudget': installed is not None, 'sharedTypeMachineVariables': len(new_owners)}
