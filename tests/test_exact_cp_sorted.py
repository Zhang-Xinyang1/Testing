"""Cross-check physical CP sorting with production timing and a small enumeration."""

from contextlib import nullcontext
from functools import partial
from itertools import permutations, product
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from ortools.sat.python import cp_model

from exact_cp_resources import add_cp_resources
from exact_cp_sorted import add_sorted_cp_resources, estimate_cp_sorting_network
from scheduler import MIN, parse_date
from test_exact_lazy_cp import _build, _machine, _solver
from test_exact_scheduler import START, data_for


def _exhaustive_score():
    work = {'A': ('R', 'C1', 8, 0), 'B': ('S', 'C2', 10, 1430), 'C': ('R', 'C1', 4, 0)}
    observations = {'first': (-5, 0, None, None), 'middle': (80, 90, 'S', 'C2'),
                    'closing': (1440, 1450, 'R', 'C1')}
    best = None
    for sequence in permutations([*work, *observations]):
        for hold in product((False, True), repeat=len(work)):
            previous, previous_card, free = 'S', 'C2', None
            complete, monthly, whole, last = 0, 0, 0, 0
            for key in sequence:
                if key in observations:
                    start, end, recipe, card = observations[key]
                    if free is not None and free > start:
                        break
                else:
                    recipe, card, duration, ready = work[key]
                    setup = 120 if previous and previous != recipe else 0
                    if previous_card != card:
                        setup += {'C1': 10, 'C2': 30}[card]
                    start = max(0, ready, free if free is not None else 0) + setup
                    if hold['ABC'.index(key)]:
                        start = max(start, 1440)
                    end = start + duration
                    complete += end < 1440
                    last = max(last, end)
                changed = (free is not None and start >= 0
                           and (bool(previous and recipe and previous != recipe)
                                or bool(previous_card and card and previous_card != card)))
                whole += changed
                monthly += changed and start < 1440
                free, previous, previous_card = end, recipe, card
            else:
                score = (complete, -monthly, -whole, -last, -last)
                best = max(score, best) if best is not None else score
    return best


class SortedCpTest(unittest.TestCase):
    def test_five_objectives_match_exhaustive_and_explicit_with_known_unknown_wip(self):
        import exact_scheduler as exact

        routes = {'A': [['CP1', 'R', 8]], 'B': [['CP1', 'S', 10]], 'C': [['CP1', 'R', 4]]}
        routes.update({name: [['CP1', 'R', 1]] for name in ('W1', 'W2', 'W3')})
        data = data_for(routes, [('A', 1, START), ('B', 1, '2026-09-01 23:50:00'), ('C', 1, START),
                                 ('W1', 1, START), ('W2', 1, START), ('W3', 1, START)])
        data['meta']['days'] = 1
        data['eqp'][0].update(recipe='S', card='C2')
        data['wip'] = [dict(lotId=name, eqp='CP-A', step='CP1', start=begin, end=end, recipe=recipe, card=card)
                       for name, begin, end, recipe, card in [
                           ('W1', '2026-08-31 23:55:00', START, None, None),
                           ('W2', '2026-09-01 01:20:00', '2026-09-01 01:30:00', 'S', 'C2'),
                           ('W3', '2026-09-02 00:00:00', '2026-09-02 00:10:00', 'R', 'C1')]]
        expected = _exhaustive_score()
        origin = parse_date(START)
        expected = (*expected[:3], *(value * MIN - origin for value in expected[3:]))
        explicit = exact.solve_exact(data, wall_seconds=8)
        self.assertEqual(explicit['rank'], expected)
        for two in (False, True):
            builder = partial(add_sorted_cp_resources, force_two_channels=two)
            with self.subTest(two_channels=two), patch.object(exact, 'add_sorted_cp_resources', builder):
                # Leave time to prove the third tier on a shared test runner.
                result = exact.solve_exact(data, wall_seconds=18, hint=explicit['schedule'], cp_encoding='sorted')
                self.assertTrue(result['optimal'], result['stages'])
                self.assertEqual(result['rank'], expected)
                self.assertEqual(result['cpSorting']['wireMode'], 'two-channel' if two else 'packed')
                self.assertEqual([row['status'] for row in result['stages']], ['OPTIMAL'] * 5)

    def test_wip_and_production_abut_with_pure_start_at_the_month_fence(self):
        before = dict(start='2026-08-31T23:58:00+08:00', end='2026-09-01T00:03:00+08:00', recipe='R', card='C')
        after = dict(start='2026-09-01T02:12:00+08:00', end='2026-09-01T02:15:00+08:00', recipe='R', card='C')
        machines = [_machine('M', 'R', 'C', [(-2, 3, before), (132, 135, after)])]
        for builder in (add_cp_resources, partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5})):
            model, cp, (op,) = _build(builder, machines, [('X', 'S', 5)], 127, 168)
            model.add(op.block_start == 3)
            solver = _solver()
            self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
            self.assertEqual((solver.value(op.start), solver.value(op.end)), (127, 132))
            self.assertEqual((solver.value(cp.monthly_changes), solver.value(cp.whole_changes)), (0, 2))
            self.assertEqual(cp.selected(solver, 'X', 0).from_recipe, 'R')

    def test_same_begins_keep_payloads_on_distinct_machines(self):
        machines = [_machine('M1', 'R', 'C'), _machine('M2', 'S', 'F')]
        work = [('Y', 'S', 5), ('X', 'R', 4)]
        durations = {(key, 0): span for key, _, span in work}
        builder = partial(add_sorted_cp_resources, processing_ticks=durations)
        for mode, sparse in (('packed', False), ('packed-compact', False), ('two-channel', True)):
            # Exercise compressed signatures without enlarging this small clock.
            selection = (patch('exact_cp_sorted._packing_safe', side_effect=lambda layout, *_: bool(layout.compact_signatures))
                         if mode == 'packed-compact' else nullcontext())
            with self.subTest(wire_mode=mode), selection:
                forced = partial(builder, force_two_channels=sparse)
                model, cp, ops = _build(forced, machines, work, 140, 160)
                self.assertEqual(cp.wire_mode, mode)
                for op in ops:
                    model.add(op.block_start == 10)
                x = cp.machine_assignment('X', 0)
                y = cp.machine_assignment('Y', 0)
                model.add(x == 0)
                model.add(y == 1)
                solved = _solver()
                self.assertEqual(solved.solve(model), cp_model.OPTIMAL)
                self.assertEqual([solved.value(op.start) for op in ops], [10, 10])
                self.assertEqual([cp.selected(solved, key, 0).from_recipe for key in ('X', 'Y')], ['R', 'S'])
                self.assertEqual((solved.value(cp.monthly_changes), solved.value(cp.whole_changes)), (0, 0))

                collided, cp, ops = _build(forced, machines, work, 140, 160)
                for op in ops:
                    collided.add(op.block_start == 10)
                    collided.add(cp.machine_assignment(op.lot_key, 0) == 0)
                self.assertEqual(_solver().solve(collided), cp_model.INFEASIBLE)

    def test_wip_ending_at_origin_sets_first_state_but_older_wip_does_not(self):
        for after, time, prep, counted in ((-1, '2026-08-31T23:59:00+08:00', 0, 0),
                                           (0, '2026-09-01T00:00:00+08:00', 123, 1)):
            observation = dict(start='2026-08-31T23:56:00+08:00', end=time, recipe='S', card='F')
            machines = [_machine('M1', 'R', 'C', [(-4, after, observation)])]
            for builder in (add_cp_resources, partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5})):
                model, cp, (op,) = _build(builder, machines, [('X', 'R', 5)], 150, 160)
                model.add(op.block_start == 0)
                solved = _solver()
                self.assertEqual(solved.solve(model), cp_model.OPTIMAL)
                self.assertEqual(solved.value(op.start), prep)
                self.assertEqual((solved.value(cp.monthly_changes), solved.value(cp.whole_changes)), (counted, counted))

    def test_zero_length_physical_records_are_rejected(self):
        zero = dict(start=START, end=START, recipe='R', card='C')
        builder = partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5})
        with self.assertRaisesRegex(ValueError, 'positive fixed WIP occupancy'):
            _build(builder, [_machine('M1', 'R', 'C', [(0, 0, zero)])], [('X', 'R', 5)], 150, 160)
        builder = partial(add_sorted_cp_resources, processing_ticks={('X', 0): 0})
        with self.assertRaisesRegex(ValueError, 'positive processing ticks'):
            _build(builder, [_machine('M1', 'R', 'C')], [('X', 'R', 0)], 150, 160)

    def test_full_render_preserves_bake_cooldown_decision(self):
        import exact_scheduler as exact

        data = data_for({'A': [['CP1', 'R', 15], ['BAKE', '210C24H', 24]], 'B': [['CP1', 'S', 20]]},
                        [('A', 1, START), ('B', 1, START)], wip=[])
        old = exact.solve_exact(data, wall_seconds=8)
        new = exact.solve_exact(data, wall_seconds=8, hint=old['schedule'], cp_encoding='sorted')
        self.assertTrue(new['optimal'], new['stages'])
        self.assertEqual(new['rank'], old['rank'])
        self.assertEqual(new['rank'][3]-new['rank'][4], 2*60*MIN)

    def test_active_calendars_follow_the_original_machine_assignment(self):
        machines = [_machine('M1', 'R', 'C'), _machine('M2', 'S', 'F')]
        recipes = [('X', 'S', 5)]
        builders = (add_cp_resources, partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5}),
                    partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5}, force_two_channels=True))
        for builder in builders:
            for begin, expected in ((16, cp_model.OPTIMAL), (20, cp_model.INFEASIBLE)):
                model, cp, (operation,) = _build(builder, machines, recipes, 40, 180, borrow=True)
                model.add(operation.block_start == begin)
                model.add(cp.machine_assignment('X', 0) == 1)
                solved = _solver()
                self.assertEqual(solved.solve(model), expected)
                if expected == cp_model.OPTIMAL:
                    self.assertEqual(cp.selected(solved, 'X', 0).machine, 'M2')

    def test_network_estimator_prunes_pad_and_separated_bounds(self):
        self.assertEqual(estimate_cp_sorting_network([(2, 3), (5, 6), (10, 15)]), 0)
        count = estimate_cp_sorting_network([(0, 500)] * 1547)
        self.assertLess(count, 60_000)
        self.assertGreater(count, 30_000)

    def test_clock_precision_switches_encoding_before_int64_overflow(self):
        machines = [_machine('M1', 'R', 'C'), _machine('M2', 'S', 'F')]
        builder = partial(add_sorted_cp_resources, processing_ticks={('X', 0): 5})
        for horizon, mode in ((2_000_000_000_000_000, 'packed-compact'), (8_000_000_000_000_000, 'two-channel')):
            model, cp, _ = _build(builder, machines, [('X', 'S', 5)], 180, horizon)
            self.assertEqual(cp.wire_mode, mode)
            self.assertEqual(model.validate(), '')

    def test_full_entry_retains_scheduled_borrow_grace(self):
        from diagnostics import inspect_run
        from exact_scheduler import solve_exact
        from test_borrow_grace import fixture

        data = fixture()
        options = {'borrowTwoWaferGrace': True}
        explicit = solve_exact(data, options, wall_seconds=10)
        sorted_cp = solve_exact(data, options, wall_seconds=10, hint=explicit['schedule'], cp_encoding='sorted')
        self.assertTrue(sorted_cp['optimal'], sorted_cp['stages'])
        self.assertEqual(sorted_cp['rank'], explicit['rank'])
        schedule = sorted_cp['schedule']
        self.assertEqual(schedule['borrows'][0]['grace']['remainingWafers'], 2)
        findings, wafers = inspect_run({'input': data, 'result': schedule})
        self.assertEqual(wafers, 22)
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)


if __name__ == '__main__':
    unittest.main()
