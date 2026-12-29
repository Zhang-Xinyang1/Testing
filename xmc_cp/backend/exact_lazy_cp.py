"""A CP master that links predecessor attributes only for requested arcs."""

from collections import defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model

from changeovers import REFERENCE_MINUTES
from exact_cp_resources import (CpResources, _Node, _any_difference, _base_nodes,
                                _bounds, _encode_card_choices, _fixed_intervals,
                                _from_values, _hint, _incumbent_predecessors, _interval,
                                _known_difference, _neighborhood_order, _possible_assignments, _value,
                                _when_all, _within_month)
from platforms import dedicated_card_types
from scheduler import MIN


@dataclass(frozen=True)
class _InState:
    card: object
    recipe_changed: object
    follows_work: object


def _predecessor_allows(value, previous):
    if isinstance(value, int):
        return value == previous
    domain = value.proto.domain
    return any(left <= previous <= right for left, right in zip(domain[::2], domain[1::2]))


@dataclass
class LazyCpResources:
    """Use ``refine`` before consuming a master solution as a schedule.

    A master infeasibility proves infeasibility for the same modeled cutoff and
    bounds. A feasible/optimal result is a complete CP witness only when every
    selected arc is linked. After adding any links, solve the master again.
    """

    _model: object
    _cp: CpResources
    _incoming: list
    _plan_start: int
    _linked: dict
    _claims: dict | None
    monthly_recipe_rows: int

    @property
    def monthly_changes(self):
        return self._cp.monthly_changes

    @property
    def whole_changes(self):
        return self._cp.whole_changes

    @property
    def machine_indices(self):
        return self._cp.machine_indices

    @property
    def linked_arcs(self):
        return len(self._linked)

    def refinement_snapshot(self):
        return list(self._linked)

    def active_link_count(self):
        terms = [self._model.get_bool_var_from_proto_index(index) if index >= 0 else 1
                 for index in self._linked.values()]
        return cp_model.LinearExpr.Sum(terms)

    def replay_refinements(self, arcs):
        nodes = self._cp._nodes
        for index, previous in arcs:
            if not all(type(code) is int and 0 <= code < len(nodes) for code in (index, previous)):
                raise ValueError('Invalid CP predecessor arc in refinement snapshot')
            if _predecessor_allows(nodes[index].predecessor, previous):
                self._link(index, previous)

    def machine_assignment(self, lot_key, op_index):
        return self._cp.machine_assignment(lot_key, op_index)

    def selected(self, solver, lot_key, op_index):
        index = self._cp._operations[lot_key, op_index]
        node = self._cp._nodes[index]
        if node.present is not None and not _value(solver, node.present):
            return None
        previous = _value(solver, node.predecessor)
        size = len(solver.response_proto.solution)
        if self._linked.get((index, previous), size) >= size:
            raise ValueError('Unlinked CP predecessor in master solution')
        return self._cp.selected(solver, lot_key, op_index)

    def missing_arcs(self, solver):
        size = len(solver.response_proto.solution)
        return [(index, previous) for index, node in enumerate(self._cp._nodes)
                if self._linked.get((index, previous := _value(solver, node.predecessor)), size) >= size]

    def refine(self, solver, limit=None):
        """Add valid conditional arc links and return the number added."""
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError('An arc refinement limit must be a positive integer')
        missing = self.missing_arcs(solver)
        if any(pair in self._linked for pair in missing):
            raise ValueError('Solve the master again after linking its selected arcs')
        for index, previous in missing[:limit]:
            self._link(index, previous)
        return len(missing[:limit])

    def refine_physical_order(self, solver):
        """Materialize admissible adjacent arcs from a solved machine timeline.

        Returns the number of new links and a map from existing predecessor
        variable indices to physical predecessor node codes. These values are
        hints only. ``refine`` and a fresh solve still certify the selected arcs.
        Call this after ``refine`` to use both on the same solver response.
        """
        solved = solver.response_proto
        if solved.status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            raise ValueError('Physical CP order requires a feasible solver response')
        response = solved.solution

        def value(attribute):
            if isinstance(attribute, int):
                return attribute
            index = attribute.index
            variable = index if index >= 0 else -index - 1
            if not 0 <= variable < len(response):
                raise ValueError('Physical CP order requires the original node variables in the response')
            return response[variable] if index >= 0 else 1 - response[variable]

        nodes = self._cp._nodes
        timelines = [[] for _ in self._cp._machines]
        for index in range(len(timelines), len(nodes)):
            node = nodes[index]
            if node.present is not None and not value(node.present):
                continue
            machine = value(node.machine)
            if not 0 <= machine < len(timelines):
                raise ValueError('Solver response selected an unknown physical CP machine')
            timelines[machine].append((value(node.block_start), value(node.start), value(node.end), index))

        links, hints = [], {}
        for machine, entries in enumerate(timelines):
            entries.sort()
            # Abutting intervals give an unambiguous order. A zero-length or
            # overlapping fixed observation does not establish a physical chain.
            if (any(not begin <= start < end for begin, start, end, _ in entries)
                    or any(prior[2] > current[0] for prior, current in zip(entries, entries[1:]))):
                continue
            order = [machine, *(entry[3] for entry in entries), machine]
            for previous, index in zip(order, order[1:]):
                predecessor = nodes[index].predecessor
                if not _predecessor_allows(predecessor, previous):
                    continue
                if not isinstance(predecessor, int):
                    hints[predecessor.index] = previous
                if (index, previous) not in self._linked:
                    links.append((index, previous))
        for index, previous in links:
            self._link(index, previous)
        return len(links), hints

    def _link(self, index, previous, hint=None):
        if (index, previous) in self._linked:
            return
        nodes = self._cp._nodes
        node, prior = nodes[index], nodes[previous]
        model = self._model
        if isinstance(node.predecessor, int):
            active = 1
        else:
            active = model.new_bool_var('lazy_cp_arc')
            model.add(node.predecessor == previous).only_enforce_if(active)
            model.add(node.predecessor != previous).only_enforce_if(~active)
            _hint(model, active, hint)
        self._linked[index, previous] = -1 if isinstance(active, int) else active.index
        if self._claims is not None:
            self._claim(previous, active)
        # An absent operation consumes its own predecessor code. It has no
        # incoming transition and cannot provide state to any other node.
        if index == previous and node.present is not None:
            return
        if prior.present is not None:
            model.add_implication(active, prior.present)
        model.add(node.machine == prior.machine).only_enforce_if(active)
        if node.initial:
            return
        if not isinstance(node.start, int) or node.start >= self._plan_start:
            model.add(node.block_start >= prior.end).only_enforce_if(active)
        state = self._incoming[index]
        model.add(state.card == prior.card).only_enforce_if(active)
        recipe_diff = bool(prior.recipe and node.recipe and prior.recipe != node.recipe)
        model.add(state.recipe_changed == int(recipe_diff)).only_enforce_if(active)
        model.add(state.follows_work == int(not prior.initial)).only_enforce_if(active)

    def _claim(self, previous, active):
        first = self._claims.get(previous)
        if first is None:
            self._claims[previous] = active
        elif isinstance(first, int):
            self._model.add(active == 0)
        elif isinstance(active, int):
            self._model.add(first == 0)
            self._claims[previous] = active
        else:
            either = self._model.new_bool_var('lazy_cp_has_follower')
            self._model.add(first + active == either)
            self._claims[previous] = either


def _candidates(index, nodes, masks, eligible, ends_min, keys, plan_start):
    node = nodes[index]
    if not node.initial and index not in keys and node.start < plan_start:
        return [node.machine]
    latest = _bounds(node.block_start)[1]
    current = keys.get(index)
    result = []
    for other in eligible[masks[index]]:
        prior = nodes[other]
        if index == other:
            if node.initial or node.present is not None:
                result.append(other)
            continue
        if not node.initial and not prior.initial and ends_min[other] > latest:
            continue
        prior_key = keys.get(other)
        if current and prior_key and current[0] == prior_key[0] and prior_key[1] > current[1]:
            continue
        result.append(other)
    return result


def _calendar_intervals(model, machines, nodes, choices, to_ticks, appointment_vars, known, recipe_entries):
    calendars = [_fixed_intervals(model, machine, to_ticks, appointment_vars) for machine in machines]
    for index, allowed in choices.items():
        node = nodes[index]
        task = known.get(index)
        size = model.new_int_var(1, max(1, _bounds(node.end)[1] - _bounds(node.block_start)[0]), '')
        if task is not None:
            _hint(model, size, to_ticks(task['end']) - to_ticks(task['blockStart']))
        for machine in allowed:
            selected = node.present
            if not isinstance(node.machine, int):
                selected = model.new_bool_var('lazy_cp_machine')
                model.add(node.machine == machine).only_enforce_if(selected)
                if node.present is None:
                    model.add(node.machine != machine).only_enforce_if(~selected)
                else:
                    model.add_implication(selected, node.present)
                    model.add(node.machine != machine).only_enforce_if(node.present, ~selected)
                if task is not None and node.present is None:
                    _hint(model, selected, int(task['machine_index'] == machine))
            calendars[machine].append(_interval(model, node.block_start, node.end, selected, size))
            if recipe_entries is not None:
                if not node.recipe or node.present is not None:
                    raise ValueError('Monthly recipe cuts require mandatory CP operations with known recipes')
                recipe_entries[machine, node.recipe].append((
                    1 if selected is None else selected,
                    int(task['machine_index'] == machine) if task is not None else None,
                ))
    for calendar in calendars:
        if len(calendar) > 1:
            model.add_no_overlap(calendar)


def _add_monthly_recipe_bound(model, fixed, nodes, entries, plan_start, month_end, monthly_changes):
    # Count distinct known recipes introduced by each machine's monthly events.
    # A recipe first seen in the month needs a known-to-known change, except
    # for the first counted-period event and after unknown fixed WIP recipes.
    by_machine = defaultdict(dict)
    for (machine, recipe), assignments in entries.items():
        by_machine[machine][recipe] = assignments
    required = []
    for machine in sorted(set(fixed) | set(by_machine)):
        observed = [nodes[index] for start, index in fixed.get(machine, ()) if start < month_end]
        before = {node.recipe for node in observed if node.start < plan_start and node.recipe}
        after = {node.recipe for node in observed if node.start >= plan_start and node.recipe} - before
        free = int(not any(node.start < plan_start for node in observed)) + sum(not node.recipe for node in observed)
        constant, seen, hinted_count, complete_hint = len(after) - free, [], 0, True
        for recipe, assignments in sorted(by_machine.get(machine, {}).items()):
            if recipe in before or recipe in after:
                continue
            if any(isinstance(selected, int) for selected, _ in assignments):
                constant += 1
                continue
            visited = model.new_bool_var('lazy_cp_monthly_recipe')
            model.add_max_equality(visited, [selected for selected, _ in assignments])
            hints = [value for _, value in assignments]
            if None in hints:
                complete_hint = False
            else:
                used = int(any(hints))
                _hint(model, visited, used)
                hinted_count += used
            seen.append(visited)
        if constant + len(seen) <= 0:
            continue
        if not seen:
            required.append(constant)
            continue
        counted = model.new_int_var(max(0, constant), constant + len(seen), 'lazy_cp_monthly_recipe_bound')
        model.add(counted >= constant + sum(seen))
        if complete_hint:
            _hint(model, counted, max(0, constant + hinted_count))
        required.append(counted)
    if required:
        model.add(monthly_changes >= sum(required))
    return len(required)


def _transition_state(model, node, plan_start, month_end, cards, setup, card_setup, hint_node, hint_prior,
                      production):
    if node.initial:
        return None, 0, 0
    previous_card = model.new_int_var(0, len(cards) - 1, 'lazy_cp_previous_card')
    recipe_changed = model.new_bool_var('lazy_cp_recipe_change')
    follows_work = model.new_bool_var('lazy_cp_after_work')
    state = _InState(previous_card, recipe_changed, follows_work)
    if hint_prior is not None:
        prior_node, prior_card = hint_prior
        _hint(model, previous_card, prior_card)
        _hint(model, recipe_changed, int(bool(prior_node.recipe and node.recipe and prior_node.recipe != node.recipe)))
        _hint(model, follows_work, int(not prior_node.initial))
    if not production and node.start < plan_start:
        return state, 0, 0

    prior_code = hint_prior[1] if hint_prior is not None else None
    current_code = hint_node[0] if hint_node is not None else None
    mount_hint = int(prior_code != current_code) if prior_code is not None and current_code is not None else None
    mount = _known_difference(model, previous_card, node.card, 'lazy_cp_mount', mount_hint)
    known = _known_difference(model, previous_card, 0, 'lazy_cp_prior_known',
                              int(prior_code != 0) if prior_code is not None else None)
    card_change_hint = int(bool(prior_code and current_code and mount_hint)) if mount_hint is not None else None
    card_change = (0 if isinstance(node.card, int) and node.card == 0 else
                   _when_all(model, [known, mount], 'lazy_cp_card_change', card_change_hint))
    any_hint = None
    if hint_prior is not None and card_change_hint is not None:
        prior_node = hint_prior[0]
        any_hint = int(bool((prior_node.recipe and node.recipe and prior_node.recipe != node.recipe) or card_change_hint))
    different = _any_difference(model, recipe_changed, card_change, 'lazy_cp_any_change', any_hint)
    changed_hint = int(bool(any_hint and not hint_prior[0].initial)) if any_hint is not None else None
    present = 1 if node.present is None else node.present
    changed = _when_all(model, [follows_work, different, present], 'lazy_cp_counted_change', changed_hint)

    if production:
        options = card_setup[node.recipe]
        duration = options[node.card] if isinstance(node.card, int) else _from_values(model, options.values(), '')
        if not isinstance(duration, int):
            model.add_allowed_assignments([node.card, duration], sorted(options.items()))
            _hint(model, duration, options.get(current_code))
            mounting = model.new_int_var(0, max(options.values()), '')
            model.add(mounting == duration).only_enforce_if(mount)
            model.add(mounting == 0).only_enforce_if(~mount)
            if mount_hint is not None:
                _hint(model, mounting, mount_hint * options[current_code])
        else:
            mounting = mount * duration
        model.add(node.start == node.block_start + recipe_changed * setup + mounting).only_enforce_if(present)
    first, last = _bounds(node.start)
    if first >= plan_start and last < month_end:
        return state, changed, changed
    if first >= month_end:
        return state, 0, changed
    hinted_time = hint_node[1] if hint_node is not None else None
    in_month = _within_month(model, node.start, month_end, 'lazy_cp_month', hinted_time)
    monthly_hint = (int(bool(changed_hint and hinted_time < month_end))
                    if changed_hint is not None and hinted_time is not None else None)
    return state, _when_all(model, [in_month, changed], 'lazy_cp_month_change', monthly_hint), changed


def add_lazy_cp_resources(model, operations, machines, data, to_ticks, duration_ticks,
                          month_end, *, hint=None, calendar_intervals=None, seed_hint_arcs=True,
                          lazy_uniqueness=False, machine_domains=None, all_operations_monthly=False,
                          movable_keys=None):
    """Build a relaxed master for CP operations using machine NoOverlap.

    This keeps predecessor domains and their global permutation. In place of
    dense Elements, each used arc gets conditional machine, clock and state
    links. ``lazy_uniqueness`` also enforces predecessor uniqueness only
    among materialized arcs, avoiding eager permutation expansion. Call
    ``refine`` after solving. With ``all_operations_monthly``, the calling
    model must require all production CP start times to be in the month.
    In a neighborhood, retained assignments and relative orders come from the hint.
    """
    plan_start, nodes, fixed = _base_nodes(machines, data, to_ticks)
    machine_ids = {machine['id']: idx for idx, machine in enumerate(machines)}
    allowed_machines = {key: {machine_ids[name] for name in values}
                        for key, values in (machine_domains or {}).items()}
    restrictions = dedicated_card_types(data)
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    cards = [None] + sorted({card for choices in recipe_cards.values() for card in choices}
                           | {node.card for node in nodes if node.card})
    ids = {card: idx for idx, card in enumerate(cards)}
    card_minutes = data.get('cardSetupMinutes') or {}
    setup = duration_ticks(REFERENCE_MINUTES * MIN)
    card_setup = {recipe: {ids[card]: duration_ticks(card_minutes.get(card, REFERENCE_MINUTES) * MIN)
                           for card in choices} for recipe, choices in recipe_cards.items()}
    masks = [1 << node.machine for node in nodes]
    hinted = {}
    for index, node in enumerate(nodes):
        node.card = ids[node.card]
        hinted[index] = node.card, node.start
    tasks = {(task['lotKey'], task['opIndex']): task for task in (hint or {}).get('cpTasks', ())}
    known, keys, lookup, choices = {}, {}, {}, {}
    for operation in operations:
        index = len(nodes)
        key = operation.lot_key, operation.op_index
        candidates = _possible_assignments(operation, machines, recipe_cards, restrictions, forbidden)
        if not candidates:
            raise ValueError(f'CP operation has no eligible machine/card assignment: {key}')
        if key in allowed_machines:
            restricted = [pair for pair in candidates if pair[0] in allowed_machines[key]]
            if restricted:
                candidates = restricted
            else:
                model.add(False if operation.present is None else operation.present == 0)
        task = tasks.get(key)
        if movable_keys is not None and key not in movable_keys:
            if not task or (machine_ids.get(task['machine']), task['card']) not in candidates:
                raise ValueError(f'Fixed lazy CP assignment requires an eligible incumbent assignment for {key}')
            candidates = [(machine_ids[task['machine']], task['card'])]
        if task and (machine_ids.get(task['machine']), task['card']) in candidates:
            known[index] = dict(task, machine_index=machine_ids[task['machine']])
            hinted[index] = ids[task['card']], to_ticks(task['start'])
        machine, card = _encode_card_choices(model, index, [(code, ids[card]) for code, card in candidates])
        if index in known:
            _hint(model, machine, known[index]['machine_index'])
            _hint(model, card, hinted[index][0])
        nodes.append(_Node(machine, operation.recipe, card, operation.block_start, operation.start, operation.end,
                           present=operation.present))
        model.add(operation.block_start >= plan_start).only_enforce_if(
            1 if operation.present is None else operation.present,
        )
        keys[index] = key
        lookup[key] = index
        choices[index] = tuple(sorted({code for code, _ in candidates}))
        masks.append(sum(1 << code for code in choices[index]))

    if movable_keys is not None and set(movable_keys) - lookup.keys():
        raise ValueError('Lazy CP neighborhood contains an unknown operation key')
    anchors, insertable = ({}, set()) if movable_keys is None else _neighborhood_order(
        model, nodes, keys, known, movable_keys, len(machines))
    incumbent = _incumbent_predecessors(len(machines), fixed, known, to_ticks) if known else {}
    ends_min = [_bounds(node.end)[0] for node in nodes]
    eligible = {mask: [idx for idx, other in enumerate(masks) if mask & other] for mask in set(masks)}
    incoming, monthly, whole = [], [], []
    seeds = []
    for index, node in enumerate(nodes):
        candidates = _candidates(index, nodes, masks, eligible, ends_min, keys, plan_start)
        if not candidates:
            raise ValueError('Empty lazy CP predecessor domain')
        if index in anchors:
            anchor = anchors[index]
            compatible = [other for other in candidates if other == anchor or other in insertable]
            if compatible:
                candidates = compatible
            else:
                model.add(False)
        node.predecessor = _from_values(model, candidates, 'lazy_cp_predecessor')
        if node.present is not None:
            model.add(node.predecessor == index).only_enforce_if(~node.present)
            model.add(node.predecessor != index).only_enforce_if(node.present)
        prior = incumbent.get(index)
        if prior not in candidates:
            prior = None
        if prior is not None:
            _hint(model, node.predecessor, prior)
        if isinstance(node.predecessor, int):
            seeds.append((index, node.predecessor, None))
        elif seed_hint_arcs and prior is not None:
            seeds.append((index, prior, 1))
        state_prior = node.predecessor if isinstance(node.predecessor, int) else prior
        hinted_prior = (nodes[state_prior], hinted[state_prior][0]) if state_prior in hinted else None
        state, in_month, all_time = _transition_state(
            model, node, plan_start, month_end, cards, setup, card_setup, hinted.get(index), hinted_prior,
            index in keys,
        )
        incoming.append(state)
        monthly.append(in_month)
        whole.append(all_time)
    if len(nodes) > 1 and not lazy_uniqueness:
        model.add_all_different(node.predecessor for node in nodes)
    entries = defaultdict(list) if all_operations_monthly else None
    _calendar_intervals(model, machines, nodes, choices, to_ticks, calendar_intervals or {}, known, entries)
    cp = CpResources(sum(monthly), sum(whole), machines, cards, nodes, lookup, card_minutes, duration_ticks)
    recipe_rows = (_add_monthly_recipe_bound(model, fixed, nodes, entries, plan_start, month_end, cp.monthly_changes)
                   if entries is not None else 0)
    lazy = LazyCpResources(model, cp, incoming, plan_start, {}, {} if lazy_uniqueness else None, recipe_rows)
    for index, previous, selected in seeds:
        lazy._link(index, previous, selected)
    return lazy
