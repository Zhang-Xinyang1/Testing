"""Enumerate small schedules before and after CP workload cuts."""

from pathlib import Path
import sys
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_capacity_cuts import add_cp_capacity_cuts
from exact_cp_resources import add_cp_resources
from exact_scheduler import Operation
from scheduler import MIN, parse_date


ORIGIN = parse_date('2026-09-01')


def _instant(ticks):
    return ORIGIN + ticks * MIN


def _ticks(instant):
    return int((instant - ORIGIN) / MIN)


def _machine(key, group, card, blocks):
    return dict(id=key, type=group, available=True, initialRecipe='R', initialCard=card,
                _blocks=[(_instant(begin), _instant(end)) for begin, end in blocks])


def _build(model, machines, appointments, timings, cutoff, use_cuts, windows):
    pure = {}
    operations = []
    for key, groups, first, last_start, length in timings:
        block = model.new_int_var(first, last_start, key + '_block')
        start = model.new_int_var(first, last_start, key + '_start')
        end = model.new_int_var(first + length, last_start + length, key + '_end')
        model.add(end == start + length)
        operations.append(Operation(key, 0, groups, 'CP1', 'R', length, block, start, end))
        pure[key, 0] = length
    data = {'meta': {'start': '2026-09-01'}, 'eqp': machines,
            'recipes': [{'recipe': 'R', 'cards': ['C']}], 'cardSetupMinutes': {'C': 1}}
    cp = add_cp_resources(model, operations, machines, data, _ticks, lambda ms: ms // MIN,
                          cutoff, calendar_intervals=appointments)
    stats = None
    if use_cuts:
        stats = add_cp_capacity_cuts(model, cp, operations, machines, _ticks, 0, cutoff,
                                    processing_ticks=pure, calendar_intervals=appointments,
                                    group_windows=windows, max_setup_ticks=1)
    values = [value for op in operations for value in (cp.machine_assignment(op.lot_key, 0),
                                                        op.block_start, op.start, op.end)]
    return values, stats


def _enumerate(model, values):
    class Witnesses(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.rows = set()

        def on_solution_callback(self):
            self.rows.add(tuple(self.value(value) for value in values))

    assert not model.validate(), model.validate()
    solver = cp_model.CpSolver()
    solver.parameters.enumerate_all_solutions = True
    solver.parameters.num_workers = 1
    record = Witnesses()
    assert solver.solve(model, record) == cp_model.OPTIMAL
    return record.rows


class ExactCapacityCutsTest(unittest.TestCase):
    def test_setup_and_exact_month_clipping_preserve_every_schedule(self):
        results = []
        for cuts in (False, True):
            model = cp_model.CpModel()
            machines = [_machine('M1', 'A', 'C', [(0, 7)]), _machine('M2', 'A', 'X', [(0, 1)])]
            start = model.new_int_var(9, 11, 'calendar_start')
            restored = model.new_bool_var('optional_restore')
            appointments = {'M1': [model.new_optional_fixed_size_interval_var(8, 2, restored, '')],
                            'M2': [model.new_fixed_size_interval_var(start, 4, '')]}
            timings = [('U', ['A'], 0, 5, 2), ('V', ['A'], 2, 9, 3)]
            values, stats = _build(model, machines, appointments, timings, 12, cuts, ())
            results.append(_enumerate(model, [start, restored, *values]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(results[1]), 96)
        self.assertEqual(stats.removed_pairs, 1)
        self.assertEqual(stats.reused_assignments, 3)
        self.assertEqual(stats.calendar_load_variables, 3)
        self.assertGreater(stats.setup_load_variables, 0)

    def test_group_window_does_not_remove_cross_group_work(self):
        results = []
        for cuts in (False, True):
            model = cp_model.CpModel()
            machines = [_machine('M1', 'A', 'C', [(0, 1)]), _machine('M2', 'B', 'C', [])]
            timings = [('U', ['A', 'B'], 0, 3, 3), ('V', ['A', 'B'], 0, 3, 3)]
            values, stats = _build(model, machines, {}, timings, 6, cuts, ((0, 6),))
            results.append(_enumerate(model, values))
        self.assertEqual(results[0], results[1])
        self.assertGreater(len(results[1]), 0)
        self.assertEqual(stats.group_window_rows, 1)


if __name__ == '__main__':
    unittest.main()
