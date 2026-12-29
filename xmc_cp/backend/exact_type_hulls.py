"""Per-machine production hulls when recipe introductions exhaust the budget."""

from collections import defaultdict

from exact_capacity_cuts import _bounds, _conditional_equivalences, _machine_domain


def _hint_value(value, hints):
    if isinstance(value, int):
        return value
    left, right = _bounds(value)
    return left if left == right else hints.get(value.index)


def _add_hull(model, operations, selectors, hints):
    active = None
    made_active = False
    if all(selector is not None for selector in selectors):
        if len(selectors) == 1:
            active = selectors[0]
        else:
            active = model.new_bool_var('cp_recipe_hull_used')
            model.add_max_equality(active, selectors)
            made_active = True
    first_min = min(_bounds(op.block_start)[0] for op in operations)
    first_max = max(_bounds(op.block_start)[1] for op in operations)
    last_min = min(_bounds(op.end)[0] for op in operations)
    last_max = max(_bounds(op.end)[1] for op in operations)
    first = model.new_int_var(first_min, first_max, 'cp_recipe_hull_first')
    last = model.new_int_var(last_min, last_max, 'cp_recipe_hull_last')
    span = model.new_int_var(0, max(0, last_max - first_min), 'cp_recipe_hull_length')
    for op, selector in zip(operations, selectors):
        before = model.add(first <= op.block_start)
        after = model.add(last >= op.end)
        if selector is not None:
            before.only_enforce_if(selector)
            after.only_enforce_if(selector)
    if active is None:
        interval = model.new_interval_var(first, span, last, 'cp_recipe_hull')
    else:
        interval = model.new_optional_interval_var(first, span, last, active, 'cp_recipe_hull')

    selected = [1 if selector is None else hints.get(selector.index) for selector in selectors]
    if made_active and (1 in selected or None not in selected):
        model.add_hint(active, int(1 in selected))
    if None not in selected:
        members = [op for op, present in zip(operations, selected) if present]
        starts = [_hint_value(op.block_start, hints) for op in members]
        ends = [_hint_value(op.end, hints) for op in members]
        if not members:
            model.add_hint(first, first_min)
            model.add_hint(last, last_min)
            model.add_hint(span, 0)
        elif None not in starts and None not in ends:
            model.add_hint(first, min(starts))
            model.add_hint(last, max(ends))
            model.add_hint(span, max(ends) - min(starts))
    return interval, first, last, active


def add_saturated_recipe_hulls(model, cp, operations, machines, installed):
    """Add hulls after a caller verifies the full-delivery saturation theorem.

    Every candidate machine must have a known recipe at the origin and no
    later fixed recipe event. The caller must prove that new recipe/type
    entries consume the full changeover budget. Then a physical machine
    cannot return to a departed recipe, and its carry-in recipe, when used
    for production, must precede every other recipe.

    The hulls are compared only with one another. Operation intervals retain
    their original machine calendar, so a hull may span idle time, maintenance,
    borrowing or downtime. Add this after the original timing hints to also
    extend a complete applicable hint to the new variables.
    """
    if installed is None:
        raise ValueError('Saturated recipe hulls require the origin recipe mapping')
    variable_count, constraint_count = len(model.proto.variables), len(model.proto.constraints)
    machine_indices = cp.machine_indices
    machine_ids = {machine_indices[machine['id']]: machine['id'] for machine in machines}
    recipes = defaultdict(lambda: defaultdict(list))
    assignment_indices = set()
    for operation in operations:
        if getattr(operation, 'present', None) is not None:
            raise ValueError('Saturated recipe hulls require mandatory CP operations')
        assignment = cp.machine_assignment(operation.lot_key, operation.op_index)
        codes = _machine_domain(assignment)
        if len(codes) == 1:
            assignment = codes[0]
        else:
            assignment_indices.add(assignment.index)
        for code in codes:
            if code not in machine_ids or not installed.get(machine_ids[code]):
                raise ValueError('Saturated recipe hulls require a known recipe on every candidate machine')
            recipes[code][operation.recipe].append((operation, assignment))

    hints = dict(zip(model.proto.solution_hint.vars, model.proto.solution_hint.values))
    existing = _conditional_equivalences(model, assignment_indices) if assignment_indices else {}
    selectors = {}
    stats = dict(hulls=0, optionalHulls=0, machineRows=0, carryBeforeRows=0, candidateAssignments=0,
                 reusedMachineSelectors=0, newMachineSelectors=0)
    for code, by_recipe in sorted(recipes.items()):
        if len(by_recipe) < 2:
            continue
        hulls = {}
        for recipe, members in sorted(by_recipe.items()):
            member_operations, member_selectors = [], []
            for operation, assignment in members:
                stats['candidateAssignments'] += 1
                selector = None
                if not isinstance(assignment, int):
                    key = assignment.index, code
                    if key not in selectors:
                        selector = existing.get(key)
                        if selector is None:
                            selector = model.new_bool_var('cp_recipe_hull_on_machine')
                            model.add(assignment == code).only_enforce_if(selector)
                            model.add(assignment != code).only_enforce_if(~selector)
                            stats['newMachineSelectors'] += 1
                        else:
                            stats['reusedMachineSelectors'] += 1
                        selected_machine = _hint_value(assignment, hints)
                        if selected_machine is not None and selector.index not in hints:
                            hints[selector.index] = int(selected_machine == code)
                            model.add_hint(selector, hints[selector.index])
                        selectors[key] = selector
                    selector = selectors[key]
                member_operations.append(operation)
                member_selectors.append(selector)
            hull = _add_hull(model, member_operations, member_selectors, hints)
            hulls[recipe] = hull
            stats['hulls'] += 1
            stats['optionalHulls'] += int(hull[3] is not None)
        model.add_no_overlap([interval for interval, _, _, _ in hulls.values()])
        stats['machineRows'] += 1
        carry = hulls.get(installed[machine_ids[code]])
        if carry is not None:
            for hull in hulls.values():
                if hull is carry:
                    continue
                guards = [active for active in (carry[3], hull[3]) if active is not None]
                model.add(carry[2] <= hull[1]).only_enforce_if(guards)
                stats['carryBeforeRows'] += 1
    return dict(stats, variablesAdded=len(model.proto.variables) - variable_count,
                constraintsAdded=len(model.proto.constraints) - constraint_count)
