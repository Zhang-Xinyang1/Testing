"""Exact CP machine sequences, mounted card models and preparation times."""

from collections import defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model

from changeovers import CHANGE_TYPES, REFERENCE_MINUTES, switches_x1_x2, transition
from platforms import card_type_allows, dedicated_card_types
from scheduler import MIN, parse_date


@dataclass(frozen=True)
class CpSelection:
    machine: str
    card: str
    from_recipe: str | None
    from_card: str | None
    category: str
    recipe_prep_ticks: int
    card_prep_ticks: int


@dataclass
class _Node:
    machine: object
    recipe: str | None
    card: object
    block_start: object
    start: object
    end: object
    initial: bool = False
    empty: bool = False
    present: object = None
    predecessor: object = None


@dataclass(frozen=True)
class _PackedState:
    end_low: int
    end_high: int
    cards: int
    machines: int

    @property
    def end_range(self):
        return self.end_high - self.end_low + 1

    @property
    def maximum(self):
        return self.machines * self.cards * self.end_range - 1

    def encode(self, machine, card, end):
        return self.end_range * (machine * self.cards + card) + end - self.end_low


@dataclass
class CpResources:
    monthly_changes: object
    whole_changes: object
    _machines: list
    _cards: list
    _nodes: list
    _operations: dict
    _card_minutes: dict
    _duration_ticks: object
    reorder_stats: dict | None = None
    _temperature_minutes: float | None = None
    _uniform_setup: bool = False

    @property
    def machine_indices(self):
        return {machine['id']: index for index, machine in enumerate(self._machines)}

    def machine_assignment(self, lot_key, op_index):
        """Return the CP-SAT machine variable or fixed integer machine code."""
        return self._nodes[self._operations[lot_key, op_index]].machine

    def selected(self, solver, lot_key, op_index):
        """Read the chosen assignment and its actual predecessor from a solution."""
        node = self._nodes[self._operations[lot_key, op_index]]
        if node.present is not None and not _value(solver, node.present):
            return None
        predecessor = self._nodes[_value(solver, node.predecessor)]
        current_card = self._cards[_value(solver, node.card)]
        previous_card = self._cards[_value(solver, predecessor.card)]
        category, recipe_minutes, card_minutes = transition(
            predecessor.recipe, previous_card, node.recipe, current_card,
            self._card_minutes, predecessor.empty, temperature_minutes=self._temperature_minutes,
            uniform=self._uniform_setup,
        )
        return CpSelection(
            self._machines[_value(solver, node.machine)]['id'], current_card,
            predecessor.recipe, previous_card, category,
            self._duration_ticks(recipe_minutes * MIN),
            self._duration_ticks(card_minutes * MIN),
        )


def _value(solver, value):
    return value if isinstance(value, int) else solver.value(value)


def _bounds(value):
    if isinstance(value, int):
        return value, value
    return value.proto.domain[0], value.proto.domain[-1]


def _from_values(model, values, name):
    values = sorted(set(values))
    if len(values) == 1:
        return values[0]
    return model.new_int_var_from_domain(cp_model.Domain.from_values(values), name)


def _hint(model, variable, value):
    if variable is not None and value is not None and not isinstance(variable, int):
        model.add_hint(variable, value)


def _possible_assignments(operation, machines, recipe_cards, restrictions, forbidden):
    return [
        (index, card)
        for index, machine in enumerate(machines)
        if (machine['available'] or machine['id'] == getattr(operation, 'recovery_machine', None))
        and machine['type'] in operation.allowed_types
        and (machine['id'], operation.recipe) not in forbidden
        for card in recipe_cards.get(operation.recipe, ())
        if card_type_allows(restrictions, card, machine['type'])
    ]


def _combined_reservations(machine, to_ticks):
    blocks = machine.get('_blocks')
    if blocks is None:
        blocks = machine.get('pm', []) + machine.get('reserved', [])
    merged = []
    for begin, end in sorted(blocks):
        begin, end = to_ticks(begin), to_ticks(end)
        if end <= begin:
            continue
        if merged and begin <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([begin, end])
    return merged


def _fixed_intervals(model, machine, to_ticks, calendar_intervals):
    intervals = [model.new_fixed_size_interval_var(begin, end - begin, '')
                 for begin, end in _combined_reservations(machine, to_ticks)]
    return intervals + list(calendar_intervals.get(machine['id'], ()))


def _within_month(model, start, month_end, name, hinted_time=None):
    within = model.new_bool_var(name)
    model.add(start < month_end).only_enforce_if(within)
    model.add(start >= month_end).only_enforce_if(~within)
    if hinted_time is not None:
        model.add_hint(within, int(hinted_time < month_end))
    return within


def _base_nodes(machines, data, to_ticks):
    empty = {row['id']: row.get('cardEmpty', False) for row in data.get('eqp', ())}
    plan_start = to_ticks(parse_date(data['meta']['start']))
    nodes = [
        _Node(index, machine.get('initialRecipe'), machine.get('initialCard') or None,
              plan_start, plan_start, plan_start, initial=True,
              empty=empty.get(machine['id'], False))
        for index, machine in enumerate(machines)
    ]
    fixed = defaultdict(list)
    for index, machine in enumerate(machines):
        for item in machine.get('wip', ()):
            end = to_ticks(parse_date(item['end']))
            if end < plan_start:
                continue
            start = to_ticks(parse_date(item['start']))
            card = None if item.get('cardInferred') else item.get('card') or None
            fixed[index].append((start, len(nodes)))
            nodes.append(_Node(index, item.get('recipe'), card, start, start, end))
    return plan_start, nodes, fixed


def _locked_order(model, operations, machines, data, to_ticks, duration_ticks,
                  month_end, hint_tasks, calendar_intervals, reorder_machines):
    plan_start, nodes, timelines = _base_nodes(machines, data, to_ticks)
    machine_ids = {machine['id']: i for i, machine in enumerate(machines)}
    if reorder_machines - machine_ids.keys():
        raise ValueError('CP reorder selection contains an unknown machine')
    card_minutes = data.get('cardSetupMinutes') or {}
    temperature_minutes = data.get('temperatureSetupMinutes')
    uniform = True
    recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    restrictions = dedicated_card_types(data)
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    lookup, hinted_tasks = {}, {}
    for op in operations:
        key = op.lot_key, op.op_index
        task = hint_tasks.get(key)
        if task is None or op.present is not None:
            raise ValueError('Fixed CP order requires a complete incumbent and mandatory CP operations')
        machine_index = machine_ids[task['machine']]
        machine = machines[machine_index]
        card = task['card']
        if (not machine['available'] or machine['type'] not in op.allowed_types
                or card not in recipe_cards.get(op.recipe, ())
                or not card_type_allows(restrictions, card, machine['type'])
                or (machine['id'], op.recipe) in forbidden):
            raise ValueError('Incumbent has an ineligible machine/card assignment')
        index = len(nodes)
        lookup[key] = index
        hinted_tasks[index] = task
        timelines[machine_index].append((to_ticks(task['start']), index))
        nodes.append(_Node(machine_index, op.recipe, card, op.block_start, op.start, op.end))

    whole = 0
    monthly = []
    reorders = {}
    for machine_index, machine in enumerate(machines):
        previous_index = machine_index
        intervals = _fixed_intervals(model, machine, to_ticks, calendar_intervals)
        timeline = sorted(timelines[machine_index])
        if machine['id'] in reorder_machines:
            month_terms, all_terms, stats = _reordered_machine(
                model, nodes, previous_index, timeline, hinted_tasks, intervals, card_minutes,
                to_ticks, duration_ticks, plan_start, month_end, temperature_minutes, uniform,
            )
            monthly.extend(month_terms)
            whole += sum(all_terms)
            reorders[machine['id']] = stats
            continue
        for instant, index in timeline:
            previous = nodes[previous_index]
            node = nodes[index]
            node.predecessor = previous_index
            category, recipe_prep, card_prep = transition(
                previous.recipe, previous.card, node.recipe, node.card,
                card_minutes, previous.empty, temperature_minutes=temperature_minutes, uniform=uniform,
            )
            if index in hinted_tasks:
                task = hinted_tasks[index]
                setup = duration_ticks(recipe_prep * MIN) + duration_ticks(card_prep * MIN)
                model.add(node.block_start >= plan_start)
                model.add(node.start == node.block_start + setup)
                intervals.append(_interval(model, node.block_start, node.end,
                                           hinted_size=to_ticks(task['end']) - to_ticks(task['blockStart'])))
                if category in CHANGE_TYPES and not previous.initial:
                    whole += 1
                    monthly.append(_within_month(model, node.start, month_end, f'cp_month_{index}', instant))
            elif category in CHANGE_TYPES and not previous.initial and instant >= plan_start:
                whole += 1
                if instant < month_end:
                    monthly.append(1)
            if not previous.initial:
                model.add(node.block_start >= previous.end)
            previous_index = index
        if len(intervals) > 1 and (timelines[machine_index] or calendar_intervals.get(machine['id'])):
            model.add_no_overlap(intervals)

    cards = [None] + sorted({node.card for node in nodes if node.card})
    card_ids = {card: index for index, card in enumerate(cards)}
    for node in nodes:
        node.card = card_ids[node.card]
    return CpResources(sum(monthly), whole, machines, cards, nodes, lookup, card_minutes, duration_ticks,
                       reorders or None, temperature_minutes, uniform)


def _reordered_machine(model, nodes, machine_index, timeline, tasks, intervals, card_minutes,
                       to_ticks, duration_ticks, plan_start, month_end, temperature_minutes, uniform):
    """Use a path circuit on one machine with constant recipe and card states."""
    head, timed_nodes = machine_index, []
    for instant, index in timeline:
        node = nodes[index]
        if index in tasks:
            task = tasks[index]
            model.add(node.block_start >= plan_start)
            intervals.append(_interval(model, node.block_start, node.end,
                                       hinted_size=to_ticks(task['end']) - to_ticks(task['blockStart'])))
        if index not in tasks and instant < plan_start:
            node.predecessor = head
            if not nodes[head].initial:
                model.add(node.block_start >= nodes[head].end)
            head = index
        else:
            timed_nodes.append((instant, index))
    num_operations = sum(index in tasks for _, index in timeline)
    if not num_operations:
        raise ValueError('A reordered CP machine must have scheduled production')
    if len(intervals) > 1:
        model.add_no_overlap(intervals)

    path = [head, *(index for _, index in timed_nodes)]
    earliest_end = {index: _bounds(nodes[index].end)[0] for index in path}
    arcs, monthly, whole = [], [], []
    for tail in range(1, len(path)):
        terminal = model.new_bool_var('')
        arcs.append((tail, 0, terminal))
        model.add_hint(terminal, int(tail == len(path)-1))
    for current, (instant, index) in enumerate(timed_nodes, 1):
        node = nodes[index]
        production = index in tasks
        first_block, last_block = _bounds(node.block_start)
        first_start, last_start = _bounds(node.start)
        incoming, setups, changes = [], [], []
        for prior, previous_index in enumerate(path):
            if prior == current:
                continue
            previous = nodes[previous_index]
            if not previous.initial and earliest_end[previous_index] > last_block:
                continue
            category, recipe_prep, card_prep = transition(
                previous.recipe, previous.card, node.recipe, node.card, card_minutes, previous.empty,
                temperature_minutes=temperature_minutes, uniform=uniform)
            setup = 0
            if production:
                setup = duration_ticks(recipe_prep * MIN) + duration_ticks(card_prep * MIN)
                if max(first_block + setup, first_start) > min(last_block + setup, last_start):
                    continue
            selected = model.new_bool_var('')
            model.add_hint(selected, int(prior == current-1))
            arcs.append((prior, current, selected))
            incoming.append((previous_index, selected))
            if not previous.initial:
                model.add(node.block_start >= previous.end).only_enforce_if(selected)
            if setup:
                setups.append(setup * selected)
            if category in CHANGE_TYPES and not previous.initial:
                changes.append(selected)
        if not incoming:
            model.add(False)
            continue
        codes = [prior for prior, _ in incoming]
        node.predecessor = _from_values(model, codes, '')
        if len(codes) > 1:
            model.add(node.predecessor == sum(prior * selected for prior, selected in incoming))
            if path[current-1] in codes:
                model.add_hint(node.predecessor, path[current-1])
        if production:
            model.add(node.start == node.block_start + sum(setups))
        if changes:
            whole.extend(changes)
            if last_start < month_end:
                monthly.extend(changes)
            elif first_start < month_end:
                changed = model.new_bool_var('')
                model.add(changed == sum(changes))
                previous = nodes[path[current-1]]
                category = transition(previous.recipe, previous.card, node.recipe, node.card,
                                      card_minutes, previous.empty)[0]
                hinted_change = int(not previous.initial and category in CHANGE_TYPES)
                model.add_hint(changed, hinted_change)
                inside = _within_month(model, node.start, month_end, '', instant)
                monthly.append(_when_all(model, [changed, inside], '', int(instant < month_end) * hinted_change))
    model.add_circuit(arcs)
    return monthly, whole, dict(operations=num_operations, fixedEvents=len(path)-1-num_operations, arcs=len(arcs))


def _interval(model, begin, end, present=None, size=None, hinted_size=None):
    if size is None:
        size = model.new_int_var(1, max(1, _bounds(end)[1] - _bounds(begin)[0]), '')
        _hint(model, size, hinted_size)
    if present is None:
        return model.new_interval_var(begin, size, end, '')
    return model.new_optional_interval_var(begin, size, end, present, '')


def _incumbent_predecessors(machine_count, fixed, known, to_ticks):
    timelines = {machine: timeline.copy() for machine, timeline in fixed.items()}
    for index, task in known.items():
        timelines.setdefault(task['machine_index'], []).append((to_ticks(task['start']), index))
    predecessor = {}
    for machine in range(machine_count):
        previous = machine
        for _, index in sorted(timelines.get(machine, ())):
            predecessor[index] = previous
            previous = index
        predecessor[machine] = previous
    return predecessor


def _encode_card_choices(model, index, assignments):
    machine = _from_values(model, (choice[0] for choice in assignments), f'cp_machine_{index}')
    card = _from_values(model, (choice[1] for choice in assignments), f'cp_card_{index}')
    if not isinstance(machine, int) and not isinstance(card, int):
        model.add_allowed_assignments([machine, card], assignments)
    return machine, card


def _configure_calendars(model, nodes, assignments, known, calendars, to_ticks):
    for index, choices in assignments.items():
        node = nodes[index]
        task = known.get(index)
        used_machines = sorted({machine for machine, _ in choices if calendars[machine]})
        if not used_machines:
            continue
        size = model.new_int_var(1, max(1, _bounds(node.end)[1] - _bounds(node.block_start)[0]), '')
        if task is not None:
            _hint(model, size, to_ticks(task['end']) - to_ticks(task['blockStart']))
        for machine in used_machines:
            if isinstance(node.machine, int):
                active = node.present
            else:
                active = model.new_bool_var(f'cp_calendar_{index}_{machine}')
                model.add(node.machine == machine).only_enforce_if(active)
                if node.present is None:
                    model.add(node.machine != machine).only_enforce_if(~active)
                else:
                    model.add_implication(active, node.present)
                    model.add(node.machine != machine).only_enforce_if(node.present, ~active)
                if task is not None:
                    _hint(model, active, int(task['machine_index'] == machine))
            calendars[machine].append(_interval(model, node.block_start, node.end, active, size))
    for calendar in calendars.values():
        if len(calendar) > 1:
            model.add_no_overlap(calendar)


def _previous_value(model, index_expression, entries, target=None, bounds=None, hinted=None):
    if isinstance(index_expression, int):
        result = entries[index_expression]
        if target is not None:
            model.add(target == result)
        return result
    first = entries[0]
    if isinstance(first, int) and all(isinstance(entry, int) and entry == first for entry in entries):
        if target is not None:
            model.add(target == first)
        return first
    if target is None:
        target = model.new_int_var(*bounds, '')
        _hint(model, target, hinted)
    model.add_element(index_expression, entries, target)
    return target


def _known_difference(model, previous, current, name, hinted=None):
    if isinstance(previous, int) and isinstance(current, int):
        return int(previous != current)
    result = model.new_bool_var(name)
    model.add(previous != current).only_enforce_if(result)
    model.add(previous == current).only_enforce_if(~result)
    _hint(model, result, hinted)
    return result


def _in_values(model, variable, candidates, yes_values, name, hinted=None):
    if isinstance(variable, int):
        return int(variable in yes_values)
    no_values = [candidate for candidate in candidates if candidate not in yes_values]
    if not yes_values or not no_values:
        return int(bool(yes_values))
    selected = model.new_bool_var(name)
    model.add_linear_expression_in_domain(
        variable, cp_model.Domain.from_values(sorted(yes_values)),
    ).only_enforce_if(selected)
    model.add_linear_expression_in_domain(
        variable, cp_model.Domain.from_values(no_values),
    ).only_enforce_if(~selected)
    _hint(model, selected, hinted)
    return selected


def _when_all(model, conditions, name, hinted=None):
    if any(isinstance(item, int) and not item for item in conditions):
        return 0
    conditions = [item for item in conditions if not isinstance(item, int)]
    if not conditions:
        return 1
    if len(conditions) == 1:
        return conditions[0]
    result = model.new_bool_var(name)
    model.add_bool_and(conditions).only_enforce_if(result)
    model.add_bool_or([~condition for condition in conditions]).only_enforce_if(~result)
    _hint(model, result, hinted)
    return result


def _any_difference(model, recipe_changed, card_changed, name, hinted=None):
    if isinstance(recipe_changed, int):
        return 1 if recipe_changed else card_changed
    if isinstance(card_changed, int):
        return 1 if card_changed else recipe_changed
    different = model.new_bool_var(name)
    model.add_max_equality(different, [recipe_changed, card_changed])
    _hint(model, different, hinted)
    return different


def _build_predecessor(model, index, nodes, eligible, ends_min, operation_keys):
    node = nodes[index]
    current_key = operation_keys.get(index)
    latest = _bounds(node.block_start)[1]
    candidates = []
    for previous in eligible:
        if index == previous:
            if node.initial or node.present is not None:
                candidates.append(previous)
            continue
        if not node.initial and not nodes[previous].initial and ends_min[previous] > latest:
            continue
        other_key = operation_keys.get(previous)
        if current_key is not None and other_key is not None and current_key[0] == other_key[0] and other_key[1] > current_key[1]:
            continue
        candidates.append(previous)
    if not candidates:
        raise ValueError('CP sequence has no feasible predecessor')
    predecessor = _from_values(model, candidates, f'cp_previous_{index}')
    node.predecessor = predecessor
    if node.present is not None:
        model.add(predecessor == index).only_enforce_if(~node.present)
        model.add(predecessor != index).only_enforce_if(node.present)
    if isinstance(predecessor, int):
        return 0, candidates, candidates, None
    first, last = candidates[0], candidates[-1]
    if last - first + 1 <= 2 * len(candidates):
        return predecessor - first, candidates, range(first, last + 1), None
    position = model.new_int_var(0, len(candidates) - 1, '')
    model.add_element(position, candidates, predecessor)
    return position, candidates, candidates, position


def _pack_values(model, nodes, state, hints):
    packed = []
    for index, node in enumerate(nodes):
        value = state.encode(node.machine, node.card, node.end)
        if isinstance(value, int):
            packed.append(value)
            continue
        low = state.encode(_bounds(node.machine)[0], _bounds(node.card)[0], _bounds(node.end)[0])
        high = state.encode(_bounds(node.machine)[1], _bounds(node.card)[1], _bounds(node.end)[1])
        variable = model.new_int_var(low, high, '')
        model.add(variable == value)
        if index in hints:
            _hint(model, variable, state.encode(*hints[index]))
        packed.append(variable)
    return packed


def _read_predecessor(model, expression, entries, node, nodes, end_bounds, card_count,
                      packed_state, packed, hinted_previous):
    previous_card = hinted_previous[1] if hinted_previous else None
    previous_end = hinted_previous[2] if hinted_previous else None
    if packed is not None and not isinstance(expression, int):
        packed_previous = _previous_value(
            model, expression, [packed[entry] for entry in entries],
            bounds=(0, packed_state.maximum),
            hinted=packed_state.encode(*hinted_previous) if hinted_previous else None,
        )
        card = model.new_int_var(0, card_count - 1, '')
        end = model.new_int_var(*end_bounds, '')
        _hint(model, card, previous_card)
        _hint(model, end, previous_end)
        model.add(packed_previous == packed_state.encode(node.machine, card, end))
        return card, end
    _previous_value(model, expression, [nodes[entry].machine for entry in entries], target=node.machine)
    if node.initial:
        return None, None
    card = _previous_value(model, expression, [nodes[entry].card for entry in entries],
                           bounds=(0, card_count - 1), hinted=previous_card)
    end = _previous_value(model, expression, [nodes[entry].end for entry in entries],
                          bounds=end_bounds, hinted=previous_end)
    return card, end


def _prep_and_changes(model, node, index, candidates, nodes, previous_card, previous_end,
                      recipe_setup_ticks, durations, plan_start, month_end,
                      hinted_start, hinted_node, hinted_previous, previous_index, count_initial=False,
                      temperature_extra_ticks=0, uniform=False):
    if node.initial:
        return 0, 0
    previous = nodes[previous_index] if hinted_previous is not None else None
    after_work = int(not previous.initial) if previous is not None else None
    card_prior_known = int(hinted_previous[1] != 0) if hinted_previous is not None else None
    card_mount = int(hinted_previous[1] != hinted_node[1]) if previous is not None and hinted_node is not None else None
    card_change = card_mount and card_prior_known if card_mount is not None else None
    initial_ids = {i for i in candidates if nodes[i].initial}
    production_predecessor = _in_values(model, node.predecessor, candidates, set(candidates) - initial_ids,
                                        f'cp_after_work_{index}', after_work)
    present = 1 if node.present is None else node.present
    if isinstance(node.start, int) and node.start < plan_start:
        model.add(production_predecessor == 0)
        return 0, 0
    model.add(node.block_start >= previous_end).only_enforce_if(present)

    different_recipe_indices = {i for i in candidates if nodes[i].recipe and node.recipe and nodes[i].recipe != node.recipe}
    recipe_change = int(previous_index in different_recipe_indices) if previous is not None else None
    recipe_diff = _in_values(
        model, node.predecessor, candidates, different_recipe_indices, f'cp_recipe_change_{index}', recipe_change,
    )
    mount_card = _known_difference(model, previous_card, node.card, f'cp_mount_card_{index}', card_mount)
    known_card = _known_difference(model, previous_card, 0, f'cp_prior_card_known_{index}', card_prior_known)
    if isinstance(node.card, int) and node.card == 0:
        card_change = 0
        card_diff = 0
    else:
        card_diff = _when_all(model, [mount_card, known_card], f'cp_card_change_{index}', card_change)
    different = int(bool(recipe_change or card_change)) if recipe_change is not None and card_change is not None else None
    any_difference = _any_difference(model, recipe_diff, card_diff, f'cp_any_change_{index}', different)
    has_change = after_work and different if after_work is not None and different is not None else None
    if count_initial:
        change = _when_all(model, [any_difference, present], f'cp_change_{index}')
    else:
        change = _when_all(model, [production_predecessor, any_difference, present], f'cp_change_{index}', has_change)

    if not isinstance(node.block_start, int) and uniform:
        prep_hint = (int(bool(recipe_change or card_mount))
                     if recipe_change is not None and card_mount is not None else None)
        needs_setup = _any_difference(model, recipe_diff, mount_card, f'cp_needs_setup_{index}', prep_hint)
        temperature_switch = 0
        if temperature_extra_ticks:
            switching_indices = {i for i in different_recipe_indices
                                 if switches_x1_x2(nodes[i].recipe, node.recipe)}
            switching_hint = int(previous_index in switching_indices) if previous is not None else None
            temperature_switch = _in_values(model, node.predecessor, candidates, switching_indices,
                                            f'cp_x1_x2_switch_{index}', switching_hint)
        model.add(node.start == node.block_start + needs_setup * recipe_setup_ticks
                  + temperature_switch * temperature_extra_ticks).only_enforce_if(present)
    elif not isinstance(node.block_start, int):
        setup_options = durations[node.recipe]
        hinted_duration = setup_options[hinted_node[1]] if hinted_node is not None else None
        if isinstance(node.card, int):
            mount_duration = setup_options[node.card]
        else:
            mount_duration = _from_values(model, setup_options.values(), f'cp_mount_duration_{index}')
            if not isinstance(mount_duration, int):
                model.add_allowed_assignments([node.card, mount_duration], sorted(setup_options.items()))
            _hint(model, mount_duration, hinted_duration)
        mounting = mount_card * mount_duration if isinstance(mount_card, int) or isinstance(mount_duration, int) else None
        if mounting is None:
            mounting = model.new_int_var(0, max(setup_options.values()), f'cp_mount_time_{index}')
            model.add(mounting == mount_duration).only_enforce_if(mount_card)
            model.add(mounting == 0).only_enforce_if(~mount_card)
            if card_mount is not None:
                _hint(model, mounting, card_mount * hinted_duration)
        setup = recipe_diff * recipe_setup_ticks + mounting
        if temperature_extra_ticks:
            switching_indices = {i for i in different_recipe_indices if switches_x1_x2(nodes[i].recipe, node.recipe)}
            if switching_indices:
                switches = int(previous_index in switching_indices) if previous is not None else None
                temperature_diff = _in_values(model, node.predecessor, candidates, switching_indices,
                                              f'cp_temperature_switch_{index}', switches)
                extra = model.new_int_var(0, temperature_extra_ticks, f'cp_temperature_time_{index}')
                model.add_max_equality(extra, [0, temperature_diff * temperature_extra_ticks - mounting])
                if switches is not None and card_mount is not None:
                    _hint(model, extra, max(0, switches * temperature_extra_ticks - card_mount * hinted_duration))
                setup += extra
        model.add(node.start == node.block_start + setup).only_enforce_if(present)

    if isinstance(change, int) and change == 0:
        return 0, 0
    if isinstance(node.start, int):
        return change if node.start < month_end else 0, change
    instant = node.block_start if count_initial else node.start
    inside = _within_month(model, instant, month_end, f'cp_month_{index}', hinted_start)
    month_change = int(hinted_start < month_end and has_change) if not count_initial and hinted_start is not None and has_change is not None else None
    monthly_change = _when_all(model, [inside, change], f'cp_month_change_{index}', month_change)
    return monthly_change, change


def _neighborhood_order(model, nodes, keys, known, movable_keys, machine_count):
    fixed = set()
    timelines = defaultdict(list)
    for index, key in keys.items():
        if key in movable_keys:
            continue
        fixed.add(index)
        task = known[index]
        timelines[task['machine_index']].append((task['start'], index))

    anchors = {}
    for machine, timeline in timelines.items():
        previous = machine
        for _, index in sorted(timeline):
            anchors[index] = previous
            if previous != machine:
                model.add(nodes[index].block_start >= nodes[previous].end)
            previous = index
        anchors[machine] = previous
    # Movable operations and fixed-clock WIP can sit between two consecutive
    # retained operations. Another retained operation cannot be interposed.
    insertable = set(range(machine_count, len(nodes))) - fixed
    return anchors, insertable


def _variable_order(model, operations, machines, data, to_ticks, duration_ticks,
                    month_end, hint_tasks, lock_assignments, calendar_intervals, movable_keys, movable_machines):
    plan_start, nodes, fixed = _base_nodes(machines, data, to_ticks)
    machine_ids = {machine['id']: index for index, machine in enumerate(machines)}
    movable_machine_ids = None
    if movable_machines is not None:
        if set(movable_machines) - machine_ids.keys():
            raise ValueError('CP neighborhood contains an unknown destination machine')
        movable_machine_ids = {machine_ids[name] for name in movable_machines}
    restrictions = dedicated_card_types(data)
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    cards = [None] + sorted({card for options in recipe_cards.values() for card in options}
                           | {node.card for node in nodes if node.card})
    card_ids = {card: index for index, card in enumerate(cards)}
    card_minutes = data.get('cardSetupMinutes') or {}
    reference_ticks = duration_ticks(REFERENCE_MINUTES * MIN)
    temperature_minutes = data.get('temperatureSetupMinutes')
    uniform = True
    temperature_extra_ticks = duration_ticks((temperature_minutes - REFERENCE_MINUTES) * MIN) if temperature_minutes else 0
    durations = {
        recipe: {card_ids[card]: duration_ticks(card_minutes.get(card, REFERENCE_MINUTES) * MIN) for card in choices}
        for recipe, choices in recipe_cards.items()
    }
    masks = [1 << node.machine for node in nodes]
    for node in nodes:
        node.card = card_ids[node.card]

    lookup, keys, known, assignment_options = {}, {}, {}, {}
    for operation in operations:
        index = len(nodes)
        key = operation.lot_key, operation.op_index
        task = hint_tasks.get(key)
        choices = _possible_assignments(operation, machines, recipe_cards, restrictions, forbidden)
        if movable_machine_ids is not None and key in movable_keys:
            choices = [(machine, card) for machine, card in choices if machine in movable_machine_ids]
        if task and (machine_ids.get(task['machine']), task['card']) in choices:
            task = dict(task, machine_index=machine_ids[task['machine']])
            known[index] = task
        else:
            task = None
        retain_assignment = lock_assignments or (movable_keys is not None and key not in movable_keys)
        if retain_assignment:
            if task is None:
                raise ValueError(f'Fixed CP assignment requires an eligible incumbent assignment for {key}')
            if movable_keys is not None and operation.present is not None:
                raise ValueError('A CP operation retained in the neighborhood must be mandatory')
            choices = [(task['machine_index'], task['card'])]
        if not choices:
            raise ValueError(f'CP operation has no eligible machine/card assignment: {key}')
        choices = [(machine, card_ids[card]) for machine, card in choices]
        machine, card = _encode_card_choices(model, index, choices)
        if task is not None:
            _hint(model, machine, task['machine_index'])
            _hint(model, card, card_ids[task['card']])
        lookup[key] = index
        keys[index] = key
        assignment_options[index] = choices
        masks.append(sum(1 << machine_index for machine_index in {choice[0] for choice in choices}))
        nodes.append(_Node(machine, operation.recipe, card, operation.block_start,
                           operation.start, operation.end, present=operation.present))
        model.add(operation.block_start >= plan_start).only_enforce_if(
            1 if operation.present is None else operation.present,
        )

    predecessor_hint = _incumbent_predecessors(len(machines), fixed, known, to_ticks) if known else {}
    state_hints = {index: (node.machine, node.card, node.end)
                   for index, node in enumerate(nodes) if isinstance(node.end, int)}
    state_hints.update({index: (task['machine_index'], card_ids[task['card']], to_ticks(task['end']))
                       for index, task in known.items()})
    ends_min = [_bounds(node.end)[0] for node in nodes]
    end_bounds = min(ends_min, default=plan_start), max((_bounds(node.end)[1] for node in nodes), default=plan_start)
    packed_state = _PackedState(*end_bounds, len(cards), len(machines))
    # A single Element retrieves all predecessor state in large flexible cases.
    # The mixed radix keeps the machine, card and finish uniquely decodable.
    pack = (len(nodes) > 256 and not lock_assignments and movable_keys is None
            and packed_state.maximum < 10**15)
    packed = _pack_values(model, nodes, packed_state, state_hints) if pack else None
    eligible_by_mask = {mask: [index for index, other in enumerate(masks) if mask & other]
                        for mask in set(masks)}
    anchors, insertable = ({}, set()) if movable_keys is None else _neighborhood_order(
        model, nodes, keys, known, movable_keys, len(machines),
    )
    monthly, whole = [], []
    for index, node in enumerate(nodes):
        eligible = eligible_by_mask[masks[index]]
        if index in anchors:
            anchor = anchors[index]
            eligible = [other for other in eligible if other == anchor or (
                other in insertable and (index < len(machines) or anchor < len(machines)
                                         or _bounds(nodes[other].end)[1] > ends_min[anchor]))]
        expression, candidates, entries, position = _build_predecessor(
            model, index, nodes, eligible, ends_min, keys,
        )
        previous = predecessor_hint.get(index)
        if previous in candidates:
            _hint(model, node.predecessor, previous)
            if position is not None:
                _hint(model, position, candidates.index(previous))
        else:
            previous = None
        hinted_previous = state_hints.get(previous)
        previous_card, previous_end = _read_predecessor(
            model, expression, entries, node, nodes, end_bounds, len(cards), packed_state, packed, hinted_previous,
        )
        changes = _prep_and_changes(
            model, node, index, candidates, nodes, previous_card, previous_end, reference_ticks,
            durations, plan_start, month_end,
            to_ticks(known[index]['start']) if index in known else None,
            state_hints.get(index), hinted_previous, previous, data.get('_rollingChangeovers', False),
            temperature_extra_ticks, uniform,
        )
        monthly.append(changes[0])
        whole.append(changes[1])

    # The predecessor permutation closes each machine at its own initial
    # node. Positive operation lengths make every production-only cycle
    # impossible, so there is exactly one chronological chain per machine.
    if lock_assignments:
        for eligible in eligible_by_mask.values():
            if len(eligible) > 1:
                model.add_all_different(nodes[index].predecessor for index in eligible)
    elif len(nodes) > 1:
        model.add_all_different(node.predecessor for node in nodes)

    calendars = {index: _fixed_intervals(model, machine, to_ticks, calendar_intervals)
                 for index, machine in enumerate(machines)}
    _configure_calendars(model, nodes, assignment_options, known, calendars, to_ticks)
    return CpResources(sum(monthly), sum(whole), machines, cards, nodes, lookup, card_minutes, duration_ticks,
                       _temperature_minutes=temperature_minutes, _uniform_setup=uniform)


def _add_physical_card_capacity(model, resources, operations, data, to_ticks, hint_tasks):
    cards_by_recipe = {row['recipe']: row['cards'] for row in data['recipes']}
    card_ids = {card: index for index, card in enumerate(resources._cards)}
    intervals = defaultdict(list)
    for row in data.get('wip') or ():
        if row.get('card') and row.get('start') and row.get('end'):
            start, end = (to_ticks(parse_date(row[key])) for key in ('start', 'end'))
            intervals[row['card']].append(model.new_fixed_size_interval_var(start, end - start, ''))
    for operation in operations:
        key = operation.lot_key, operation.op_index
        node = resources._nodes[resources._operations[key]]
        task = hint_tasks.get(key)
        size = model.new_int_var(1, max(1, _bounds(node.end)[1] - _bounds(node.block_start)[0]), '')
        if task is not None:
            model.add_hint(size, to_ticks(task['end']) - to_ticks(task['blockStart']))
        for card in cards_by_recipe[operation.recipe]:
            card_id = card_ids[card]
            active = operation.present
            if isinstance(node.card, int):
                if node.card != card_id:
                    continue
            else:
                active = model.new_bool_var('')
                model.add(node.card == card_id).only_enforce_if(active)
                if operation.present is None:
                    model.add(node.card != card_id).only_enforce_if(~active)
                else:
                    model.add_implication(active, operation.present)
                    model.add(node.card != card_id).only_enforce_if(operation.present, ~active)
                if task is not None:
                    model.add_hint(active, int(task['card'] == card))
            intervals[card].append(_interval(model, node.block_start, node.end, active, size))
    for tasks in intervals.values():
        model.add_no_overlap(tasks)


def add_cp_resources(model, operations, machines, data, to_ticks, duration_ticks,
                     month_end, hint=None, lock_incumbent_assignments=False,
                     lock_incumbent_order=False, *, calendar_intervals=None,
                     movable_keys=None, frozen_time_keys=None, reorder_machines=(), movable_machines=None):
    """Constrain CP routes to legal machines, card models and setup sequences.

    ``machines`` holds production resource records with fixed reservations in
    ``_blocks``. Extra variable calendar intervals can be supplied by machine ID.
    In a neighborhood, only ``movable_keys`` can change assignment or reorder
    freely. ``movable_machines`` limits destinations of those operations.
    ``frozen_time_keys`` locks individual incumbent operation times.
    ``reorder_machines`` thaws order only on named fixed-assignment machines.
    """
    operations = list(operations)
    hint_tasks = {(task['lotKey'], task['opIndex']): task for task in (hint or {}).get('cpTasks', ())}
    calendar_intervals = calendar_intervals or {}
    reorder_machines = set(reorder_machines)
    if reorder_machines and not lock_incumbent_order:
        raise ValueError('CP machine reorder requires fixed incumbent assignments and other orders')
    if movable_machines is not None and movable_keys is None:
        raise ValueError('CP destination limits require a selected operation neighborhood')
    if movable_keys is not None or frozen_time_keys:
        keys = {(op.lot_key, op.op_index) for op in operations}
        for selection in (movable_keys, frozen_time_keys):
            if selection is not None and set(selection) - keys:
                raise ValueError('CP neighborhood contains an unknown operation key')
    if movable_keys is not None:
        if lock_incumbent_order or lock_incumbent_assignments:
            raise ValueError('CP neighborhood cannot also lock all incumbent assignments or order')
        movable_keys = set(movable_keys)
    if frozen_time_keys:
        for op in operations:
            key = op.lot_key, op.op_index
            if key not in frozen_time_keys:
                continue
            task = hint_tasks.get(key)
            if task is None:
                raise ValueError(f'Fixed CP timing requires an incumbent task for {key}')
            model.add(op.block_start == to_ticks(task['blockStart']))
            model.add(op.start == to_ticks(task['start']))
            model.add(op.end == to_ticks(task['end']))
            if op.present is not None:
                model.add(op.present == 1)
    if lock_incumbent_order:
        resources = _locked_order(model, operations, machines, data, to_ticks, duration_ticks,
                                  month_end, hint_tasks, calendar_intervals, reorder_machines)
    else:
        resources = _variable_order(model, operations, machines, data, to_ticks, duration_ticks,
                                    month_end, hint_tasks, lock_incumbent_assignments, calendar_intervals, movable_keys,
                                    movable_machines)
    if data.get('physicalCardCapacity'):
        _add_physical_card_capacity(model, resources, operations, data, to_ticks, hint_tasks)
    return resources
