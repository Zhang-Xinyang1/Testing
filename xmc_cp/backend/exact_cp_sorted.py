"""Exact CP state transitions from adjacent jobs in a physical sorting network."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache

from changeovers import REFERENCE_MINUTES, transition
from exact_bake_sorted import _ClockWire, _SortingNetwork, _clock
from exact_cp_resources import (
    CpSelection, _Node, _any_difference, _base_nodes, _bounds, _configure_calendars,
    _encode_card_choices, _fixed_intervals, _hint, _known_difference, _possible_assignments,
    _value, _when_all, _within_month,
)
from platforms import dedicated_card_types
from scheduler import MIN


_INITIAL, _WIP, _PRODUCTION = range(3)
# The compare exchanges sum two packed values on each side of an equality.
_PACK_LIMIT = (1 << 59) - 1
_DOMAIN_BUDGET = (1 << 63) * 4 // 5


@dataclass(frozen=True)
class _Record:
    key: _ClockWire
    state: _ClockWire


class _RecordNetwork(_SortingNetwork):
    """Two-channel sorting when the state does not fit in the clock word."""

    def __init__(self, model, wires):
        self._model = model
        self._real = len(wires)
        size = 1 << (len(wires)-1).bit_length()
        top = max(wire.key.high for wire in wires) + 1
        pad = _Record(_ClockWire(top, top, top, top), _ClockWire(0, 0, 0, 0))
        self._wires = wires + [pad] * (size-len(wires))
        self.comparators = 0
        self._sort(0, size)

    def _compare(self, left, right):
        a, b = self._wires[left], self._wires[right]
        if a.key.high <= b.key.low:
            return
        if b.key.high < a.key.low:
            self._wires[left], self._wires[right] = b, a
            return
        model = self._model
        first, second = a.key, b.key
        keep = model.new_bool_var('')
        model.add(first.value <= second.value).only_enforce_if(keep)
        model.add(first.value > second.value).only_enforce_if(~keep)
        order = None if first.hint is None or second.hint is None else first.hint <= second.hint
        _hint(model, keep, int(order) if order is not None else None)
        left_key = _clock(model, min(first.low, second.low), min(first.high, second.high),
                          min(first.hint, second.hint) if order is not None else None)
        right_key = _clock(model, max(first.low, second.low), max(first.high, second.high),
                           max(first.hint, second.hint) if order is not None else None)
        model.add_max_equality(right_key.value, [first.value, second.value])
        model.add(left_key.value + right_key.value == first.value + second.value)
        lo, hi = min(a.state.low, b.state.low), max(a.state.high, b.state.high)
        left_hint = (a.state.hint if order else b.state.hint) if order is not None else None
        right_hint = (b.state.hint if order else a.state.hint) if order is not None else None
        left_state, right_state = _clock(model, lo, hi, left_hint), _clock(model, lo, hi, right_hint)
        model.add(left_state.value == a.state.value).only_enforce_if(keep)
        model.add(left_state.value == b.state.value).only_enforce_if(~keep)
        model.add(left_state.value + right_state.value == a.state.value + b.state.value)
        self._wires[left], self._wires[right] = _Record(left_key, left_state), _Record(right_key, right_state)
        self.comparators += 1


class _NetworkSize(_SortingNetwork):
    def _compare(self, left, right):
        a, b = self._wires[left], self._wires[right]
        if a.high <= b.low:
            return
        if b.high <= a.low:
            self._wires[left], self._wires[right] = b, a
            return
        self._wires[left] = _ClockWire(None, min(a.low, b.low), min(a.high, b.high))
        self._wires[right] = _ClockWire(None, max(a.low, b.low), max(a.high, b.high))
        self.comparators += 1


def estimate_cp_sorting_network(bounds):
    """Count exchanges for supplied clock bounds without building a solver model."""
    wires = [_ClockWire(None, low, high) for low, high in bounds]
    if not wires:
        return 0
    return _NetworkSize(None, wires, max(wire.high for wire in wires)+1).comparators


@lru_cache(maxsize=16)
def _wire_count(size):
    return size + 2 * estimate_cp_sorting_network([(0, 1)] * size)


@dataclass(frozen=True)
class _Layout:
    machine_count: int
    first: int
    span: int
    card_delays: tuple
    preparations: tuple
    durations: tuple
    recipe_count: int
    compact_signatures: tuple = ()

    @property
    def signature_count(self):
        return len(self.compact_signatures) or 3 * self.recipe_count * len(self.durations)

    @property
    def radix(self):
        return len(self.card_delays) * len(self.preparations) * self.signature_count

    @property
    def maximum_key(self):
        return self.machine_count * self.span - 1

    def key(self, machine, begin):
        return machine * self.span + (begin - self.first)

    def state(self, signature, card, prep):
        return (signature * len(self.card_delays) + card) * len(self.preparations) + prep

    def signature(self, kind, recipe, duration_code):
        return (kind * self.recipe_count + recipe) * len(self.durations) + duration_code


@dataclass(frozen=True)
class _Slot:
    machine: _ClockWire
    block: _ClockWire
    recipe: _ClockWire
    card: _ClockWire
    production: _ClockWire
    real: _ClockWire
    preparation: _ClockWire
    duration: _ClockWire
    card_delay: _ClockWire

    @property
    def end(self):
        return self.block.value + self.preparation.value + self.duration.value

    @property
    def start(self):
        return self.block.value + self.preparation.value

    @property
    def start_hint(self):
        return None if self.block.hint is None or self.preparation.hint is None else self.block.hint+self.preparation.hint


def _linear_wire(model, expression, lo, hi, hint):
    wire = _clock(model, lo, hi, hint)
    if not isinstance(expression, int) or wire.value != expression:
        model.add(wire.value == expression)
    return wire


def _lookup(model, index, values):
    if isinstance(index.value, int):
        value = values[index.value]
        return _ClockWire(value, value, value, value)
    found = values[index.low:index.high+1]
    result = _clock(model, min(found), max(found), values[index.hint] if index.hint is not None else None)
    if not isinstance(result.value, int):
        model.add_element(index.value, values, result.value)
    return result


def _components(model, value, radix, hi_first):
    """Split a nonnegative word into quotient/remainder with one equality."""
    first_hint, rest_hint = divmod(value.hint, radix) if value.hint is not None else (None, None)
    lower, upper = value.low // radix, min(hi_first, value.high // radix)
    rest_low, rest_high = (value.low % radix, value.high % radix) if lower == upper else (0, radix-1)
    first = _clock(model, lower, upper, first_hint)
    rest = _clock(model, rest_low, rest_high, rest_hint)
    if not isinstance(value.value, int):
        model.add(value.value == first.value * radix + rest.value)
    return first, rest


def _decode(model, word, layout):
    machine, bin_begin = _components(model, word.key, layout.span, layout.machine_count-1)
    begin = _ClockWire(bin_begin.value + layout.first, bin_begin.low+layout.first, bin_begin.high+layout.first,
                       bin_begin.hint+layout.first if bin_begin.hint is not None else None)
    token, prep = _components(model, word.state, len(layout.preparations),
                              layout.signature_count*len(layout.card_delays)-1)
    signature, card = _components(model, token, len(layout.card_delays), layout.signature_count-1)
    if layout.compact_signatures:
        signature = _lookup(model, signature, layout.compact_signatures)
    tag, duration_code = _components(model, signature, len(layout.durations), 3*layout.recipe_count-1)
    kind, recipe = _components(model, tag, layout.recipe_count, _PRODUCTION)
    duration = _lookup(model, duration_code, layout.durations)
    production = _lookup(model, kind, (0, 0, 1))
    real = _lookup(model, kind, (0, 1, 1))
    return _Slot(machine, begin, recipe, card, production, real, _lookup(model, prep, layout.preparations),
                 duration, _lookup(model, card, layout.card_delays))


def _changed(model, previous, current, *, known_pair):
    a, b = previous.value, current.value
    hint = int(previous.hint != current.hint) if previous.hint is not None and current.hint is not None else None
    different = _known_difference(model, a, b, '', hint)
    if not known_pair:
        return different
    above = [_known_difference(model, part.value, 0, '', int(part.hint > 0) if part.hint is not None else None)
             for part in (previous, current)]
    if hint is not None:
        hint = int(bool(hint and previous.hint and current.hint))
    return _when_all(model, [different, *above], '', hint)


def _relation_count(model, before, after, plan_start, month_end, recipe_setup):
    unequal_machine = _changed(model, before.machine, after.machine, known_pair=False)
    # Every real record follows another record of its machine, at least the
    # dummy placed strictly before all physical clocks. Dummies need no link.
    if not isinstance(unequal_machine, int):
        model.add(unequal_machine == 0).only_enforce_if(after.real.value)
    elif unequal_machine:
        model.add(after.real.value == 0)
    model.add(after.block.value >= before.end).only_enforce_if(after.real.value)

    recipe = _changed(model, before.recipe, after.recipe, known_pair=True)
    card_mount = _changed(model, before.card, after.card, known_pair=False)
    if isinstance(card_mount, int) or isinstance(after.card_delay.value, int):
        mounting = card_mount * after.card_delay.value
    else:
        amount = _clock(model, 0, after.card_delay.high,
                        after.card_delay.hint if (before.card.hint is not None and after.card.hint is not None
                                                  and before.card.hint != after.card.hint) else
                        (0 if before.card.hint is not None and after.card.hint is not None else None))
        model.add(amount.value == after.card_delay.value).only_enforce_if(card_mount)
        model.add(amount.value == 0).only_enforce_if(~card_mount)
        mounting = amount.value
    model.add(after.preparation.value == recipe * recipe_setup + mounting).only_enforce_if(after.production.value)

    card = _changed(model, before.card, after.card, known_pair=True)
    different = _any_difference(model, recipe, card, '')
    earliest = after.block.low+after.preparation.low
    if earliest >= plan_start:
        in_run = 1
    else:
        in_run = model.new_bool_var('')
        model.add(after.start >= plan_start).only_enforce_if(in_run)
        model.add(after.start < plan_start).only_enforce_if(~in_run)
        _hint(model, in_run, int(after.start_hint >= plan_start) if after.start_hint is not None else None)
    whole = _when_all(model, [before.real.value, after.real.value, different, in_run], '')
    if earliest >= month_end:
        return 0, whole
    latest = after.block.high+after.preparation.high
    if latest < month_end:
        return whole, whole
    inside = _within_month(model, after.start, month_end, '', after.start_hint)
    return _when_all(model, [whole, inside], ''), whole


def _fixed_machine_recipe_floors(model, nodes, plan_start, month_end, known, to_ticks, monthly, whole):
    """Expose a small globally valid lower bound without decoding the sort."""
    by_recipe = defaultdict(list)
    unknown = defaultdict(int)
    for index, node in enumerate(nodes):
        if node.initial or not isinstance(node.machine, int) or _bounds(node.start)[1] < plan_start:
            continue
        if node.recipe:
            by_recipe[node.machine, node.recipe].append((index, node.start))
        else:
            unknown[node.machine] += 1
    by_machine = defaultdict(list)
    for (machine, _), uses in by_recipe.items():
        by_machine[machine].append(uses)
    floor, maximum_offset = [], 0
    whole_floor = 0
    for machine, recipes in by_machine.items():
        free = 1 + unknown[machine]
        if len(recipes) <= free:
            continue
        whole_floor += len(recipes) - free
        maximum_offset += free
        for uses in recipes:
            if any(_bounds(start)[1] < month_end for _, start in uses):
                floor.append(1)
                continue
            possible = []
            for index, start in uses:
                if _bounds(start)[0] >= month_end:
                    continue
                observed = to_ticks(known[index]['start']) if index in known else None
                possible.append(_within_month(model, start, month_end, '', observed))
            if possible:
                flag = model.new_bool_var('')
                model.add_max_equality(flag, possible)
                floor.append(flag)
    if whole_floor:
        model.add(whole >= whole_floor)
        model.add(monthly >= sum(floor) - maximum_offset)


def _packing_safe(layout, size, existing):
    largest = (layout.maximum_key+1) * layout.radix
    # CP-SAT also checks the aggregate of variable domains, even when every
    # individual packing equality fits. Reserve room for leaf/slot auxiliaries
    # and resources added by the enclosing model after this module returns.
    other = 64 * size * max(layout.maximum_key, layout.radix, layout.durations[-1])
    return largest <= _PACK_LIMIT and _wire_count(size) * largest + existing + other <= _DOMAIN_BUDGET


@dataclass
class SortedCpResources:
    monthly_changes: object
    whole_changes: object
    comparators: int
    wire_mode: str
    machine_indices: dict
    _nodes: list
    _keys: dict
    _machines: list
    _cards: list
    _card_minutes: dict
    _duration_ticks: object
    _solution: object = field(default=None, init=False)
    _selections: dict = field(default_factory=dict, init=False)

    def machine_assignment(self, lot_key, op_index):
        return self._nodes[self._keys[lot_key, op_index]].machine

    def selected(self, solver, lot_key, op_index):
        """Recover original identity on the independently ordered physical path."""
        response = solver.response_proto
        if self._solution is not response:
            entries = defaultdict(list)
            for index, node in enumerate(self._nodes[len(self._machines):], len(self._machines)):
                entries[_value(solver, node.machine)].append((_value(solver, node.block_start), index))
            selections = {}
            for machine, records in entries.items():
                previous = self._nodes[machine]
                for _, index in sorted(records):
                    current = self._nodes[index]
                    card = self._cards[_value(solver, current.card)]
                    previous_card = self._cards[_value(solver, previous.card)]
                    category, recipe_minutes, card_minutes = transition(
                        previous.recipe, previous_card, current.recipe, card, self._card_minutes, previous.empty)
                    selections[index] = CpSelection(self._machines[machine]['id'], card, previous.recipe, previous_card,
                                                    category, self._duration_ticks(recipe_minutes * MIN),
                                                    self._duration_ticks(card_minutes * MIN))
                    previous = current
            self._solution, self._selections = response, selections
        return self._selections[self._keys[lot_key, op_index]]


def add_sorted_cp_resources(model, operations, machines, data, to_ticks, duration_ticks, month_end, *,
                            processing_ticks, hint=None, calendar_intervals=None, force_two_channels=False):
    """Sort mandatory CP work, fixed WIP and one initial dummy per machine."""
    operations = list(operations)
    plan_start, nodes, _ = _base_nodes(machines, data, to_ticks)
    machines_by_id = {row['id']: index for index, row in enumerate(machines)}
    if not nodes:
        if operations:
            raise ValueError('Sorted CP requires an eligible machine for every operation')
        return SortedCpResources(0, 0, 0, 'empty', {}, [], {}, [], [], {}, duration_ticks)
    card_minutes = data.get('cardSetupMinutes') or {}
    recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    recipe_labels = [None, *sorted(set(recipe_cards) | {node.recipe for node in nodes if node.recipe})]
    cards = [None, *sorted({card for options in recipe_cards.values() for card in options}
                           | {node.card for node in nodes if node.card})]
    recipe_codes = {recipe: index for index, recipe in enumerate(recipe_labels)}
    card_codes = {card: index for index, card in enumerate(cards)}
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    restrictions = dedicated_card_types(data)
    raw_hints = {(task['lotKey'], task['opIndex']): task for task in (hint or {}).get('cpTasks', ())}
    known, key_map, assignments = {}, {}, {}
    fixed_end = len(nodes)
    states = []
    for node in nodes:
        node.card = card_codes[node.card]
        kind = _INITIAL if node.initial else _WIP
        duration = node.end-node.start
        if kind == _WIP and duration <= 0:
            raise ValueError('Sorted CP requires positive fixed WIP occupancy')
        states.append((kind, recipe_codes[node.recipe or None], duration))
    for operation in operations:
        if operation.present is not None:
            raise ValueError('Sorted CP prototype requires mandatory operations')
        index, key = len(nodes), (operation.lot_key, operation.op_index)
        duration = processing_ticks[key]
        if type(duration) is not int or duration <= 0 or key in key_map:
            raise ValueError('Sorted CP requires unique keys and exact positive processing ticks')
        choices = _possible_assignments(operation, machines, recipe_cards, restrictions, forbidden)
        if not choices:
            raise ValueError('Sorted CP operation has no eligible machine/card assignment')
        original = raw_hints.get(key)
        if original and (machines_by_id.get(original['machine']), original['card']) in choices:
            known[index] = dict(original, machine_index=machines_by_id[original['machine']])
        allowed = [(code, card_codes[card]) for code, card in choices]
        machine, card = _encode_card_choices(model, index, allowed)
        nodes.append(_Node(machine, operation.recipe, card, operation.block_start, operation.start, operation.end))
        key_map[key], assignments[index] = index, allowed
        states.append((_PRODUCTION, recipe_codes[operation.recipe], duration))
        model.add(operation.block_start >= plan_start)
        model.add(operation.end == operation.start + duration)
        if index in known:
            _hint(model, machine, known[index]['machine_index'])
            _hint(model, card, card_codes[known[index]['card']])

    actual = nodes[len(machines):]
    first = min([plan_start, *(_bounds(node.block_start)[0] for node in actual)])-1
    last = max([first, *(_bounds(node.block_start)[1] for node in actual)])
    recipe_setup = duration_ticks(REFERENCE_MINUTES * MIN)
    card_delays = tuple(duration_ticks(card_minutes.get(card, REFERENCE_MINUTES) * MIN) if card else 0 for card in cards)
    preparation = tuple(sorted({delay + reference for delay in card_delays for reference in (0, recipe_setup)}))
    durations = tuple(sorted({duration for _, _, duration in states}))
    duration_code = {value: code for code, value in enumerate(durations)}
    layout = _Layout(len(machines), first, last-first+1, card_delays, preparation, durations, len(recipe_labels))
    if layout.maximum_key + 1 > _PACK_LIMIT or layout.radix > _PACK_LIMIT:
        raise ValueError('Sorted CP integer clock or state exceeds its safe encoding range')
    signatures = [layout.signature(kind, recipe, duration_code[duration]) for kind, recipe, duration in states]
    existing = sum(max(abs(var.domain[0]), abs(var.domain[-1]), var.domain[-1]-var.domain[0])+1
                   for var in model.proto.variables)
    single = not force_two_channels and _packing_safe(layout, len(nodes), existing)
    if not single and not force_two_channels:
        compact = tuple(sorted(set(signatures)))
        compressed = replace(layout, compact_signatures=compact)
        if _packing_safe(compressed, len(nodes), existing):
            codes = {signature: index for index, signature in enumerate(compact)}
            signatures = [codes[signature] for signature in signatures]
            layout, single = compressed, True
    wires = []
    for index, (node, signature) in enumerate(zip(nodes, signatures)):
        if index < fixed_end:
            begin = first if node.initial else node.block_start
            key_hint = layout.key(node.machine, begin)
            clock = _ClockWire(key_hint, key_hint, key_hint, key_hint)
            prep_code = 0
            state_hint = layout.state(signature, node.card, prep_code)
        else:
            observed = known.get(index)
            machine_lo, machine_hi = _bounds(node.machine)
            begin_lo, begin_hi = _bounds(node.block_start)
            key_hint = (layout.key(observed['machine_index'], to_ticks(observed['blockStart'])) if observed else None)
            clock = _linear_wire(model, layout.key(node.machine, node.block_start),
                                 layout.key(machine_lo, begin_lo), layout.key(machine_hi, begin_hi), key_hint)
            prep_delta = to_ticks(observed['start'])-to_ticks(observed['blockStart']) if observed else None
            code_hint = preparation.index(prep_delta) if prep_delta in preparation else None
            code = _clock(model, 0, len(preparation)-1, code_hint)
            prep_code = code.value
            prep_time = _lookup(model, code, preparation)
            model.add(node.start == node.block_start + prep_time.value)
            state_hint = (layout.state(signature, card_codes[observed['card']], code_hint)
                          if code_hint is not None else None)
        card_lo, card_hi = _bounds(node.card)
        prep_max = 0 if index < fixed_end else len(preparation)-1
        state_lo, state_hi = layout.state(signature, card_lo, 0), layout.state(signature, card_hi, prep_max)
        state_expr = layout.state(signature, node.card, prep_code)
        if single:
            value = clock.value * layout.radix + state_expr
            value_hint = clock.hint*layout.radix + state_hint if clock.hint is not None and state_hint is not None else None
            wires.append(_linear_wire(model, value, clock.low*layout.radix+state_lo,
                                      clock.high*layout.radix+state_hi, value_hint))
        else:
            state_wire = _linear_wire(model, state_expr, state_lo, state_hi, state_hint)
            wires.append(_Record(clock, state_wire))
    if single:
        sorter = _SortingNetwork(model, wires, max(wire.high for wire in wires)+1)
        records = [_Record(*_components(model, wire, layout.radix, layout.maximum_key)) for wire in sorter.clocks]
    else:
        sorter = _RecordNetwork(model, wires)
        records = sorter.clocks
    slots = [_decode(model, token, layout) for token in records]
    monthly, whole = [], []
    for before, after in zip(slots, slots[1:]):
        in_month, all_time = _relation_count(model, before, after, plan_start, month_end, recipe_setup)
        monthly.append(in_month)
        whole.append(all_time)
    monthly, whole = sum(monthly), sum(whole)
    _fixed_machine_recipe_floors(model, nodes, plan_start, month_end, known, to_ticks, monthly, whole)
    calendars = {index: _fixed_intervals(model, machine, to_ticks, calendar_intervals or {})
                 for index, machine in enumerate(machines)}
    _configure_calendars(model, nodes, assignments, known, calendars, to_ticks)
    wire_mode = ('packed-compact' if layout.compact_signatures else 'packed') if single else 'two-channel'
    return SortedCpResources(monthly, whole, sorter.comparators, wire_mode,
                             machines_by_id, nodes, key_map, machines, cards, card_minutes, duration_ticks)
