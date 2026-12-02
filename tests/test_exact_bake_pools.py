"""Compare explicit chamber assignment and pooled BAKE on small instances."""

from dataclasses import dataclass
from pathlib import Path
import sys
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_bake_pools import add_pooled_bake_resources
from exact_bake_resources import add_bake_resources
from scheduler import HOUR


@dataclass(frozen=True)
class _Bake:
    lot_key: str
    op_index: int
    recipe: str
    start: object
    present: object = None


def _chamber(key, oven='O', *, available=True, occupied=()):
    return dict(id=key, eqp=oven, available=available,
                reserved=[(begin * HOUR, end * HOUR) for begin, end in occupied])


def _hours(milliseconds):
    return milliseconds // HOUR


def _collect(builder, split_fixed_wip=False):
    model = cp_model.CpModel()
    chambers = [_chamber('O-C1'), _chamber('O-C2')]
    if split_fixed_wip:
        chambers.append(_chamber('O-C3', occupied=[(28, 29)]))
    start = model.new_int_var(28, 29, 'pm_start')
    extra = model.new_bool_var('optional_reservation')
    pm = model.new_fixed_size_interval_var(start, 1, 'shared_pm')
    optional = model.new_optional_fixed_size_interval_var(29, 1, extra, 'optional_shared')
    calendars = {chamber['id']: [pm, optional] for chamber in chambers}
    ops = [_Bake(str(index), 0, recipe, model.new_int_var(0, 1, str(index)))
           for index, recipe in enumerate(['R', 'R', 'R', 'S'])]
    resource = builder(model, ops, chambers, _hours, _hours, 60, calendar_intervals=calendars)

    class _Schedules(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.rows = set()

        def on_solution_callback(self):
            maint = self.value(start)
            restored = self.value(extra)
            if split_fixed_wip:
                assert maint != 28
            batches = resource.extract(self)
            by_lane = {}
            for batch in batches:
                begin, end = batch['start'], batch['end']
                assert batch['release'] - begin == 26
                assert end - begin == 28
                assert end <= maint or begin >= maint + 1
                if restored:
                    assert end <= 29 or begin >= 30
                if split_fixed_wip and batch['chamber'] == 'O-C3':
                    assert end <= 28 or begin >= 29
                for left, right in by_lane.get(batch['chamber'], ()):
                    assert end <= left or begin >= right
                by_lane.setdefault(batch['chamber'], []).append((begin, end))
            self.rows.add((maint, restored, tuple(self.value(op.start) for op in ops),
                           tuple(sorted((batch['recipe'], batch['start'], tuple(sorted(batch['members'])))
                                        for batch in batches))))

    assert not model.validate(), model.validate()
    solver = cp_model.CpSolver()
    solver.parameters.enumerate_all_solutions = True
    solver.parameters.num_workers = 1
    rows = _Schedules()
    assert solver.solve(model, rows) == cp_model.OPTIMAL
    return rows.rows, resource


class ExactBakePoolsTest(unittest.TestCase):
    def test_pool_matches_every_explicit_batch_schedule_up_to_lane_labels(self):
        expected, _ = _collect(add_bake_resources)
        actual, pool = _collect(add_pooled_bake_resources)
        self.assertEqual(expected, actual)
        self.assertGreater(len(actual), 0)
        self.assertEqual(pool.pool_sizes, (2,))
        self.assertEqual((pool.original_options, pool.pooled_options), (8, 4))

    def test_pinned_calendars_and_fixed_wip_keep_distinct_lanes(self):
        model = cp_model.CpModel()
        a = model.new_int_var(30, 31, 'pm_a')
        b = model.new_int_var(30, 31, 'pm_b')
        pa = model.new_fixed_size_interval_var(a, 1, '')
        pb = model.new_fixed_size_interval_var(b, 1, '')
        chambers = [_chamber('O-C1'), _chamber('O-C2'), _chamber('O-C3'),
                    _chamber('O-C4', occupied=[(0, 2)]), _chamber('N-C1', 'N', available=False)]
        calendars = {'O-C1': [pa], 'O-C2': [pa], 'O-C3': [pb], 'O-C4': [pa], 'N-C1': [pa]}
        pool = add_pooled_bake_resources(model, [], chambers, _hours, _hours, 60, calendar_intervals=calendars)
        self.assertEqual(pool.pool_sizes, (1, 1, 1, 2))
        self.assertFalse(model.validate())

    def test_shared_maintenance_keeps_all_pools_blocked_at_the_same_time(self):
        expected, _ = _collect(add_bake_resources, split_fixed_wip=True)
        actual, pool = _collect(add_pooled_bake_resources, split_fixed_wip=True)
        self.assertEqual(expected, actual)
        self.assertGreater(len(actual), 0)
        self.assertEqual(pool.pool_sizes, (1, 2))


if __name__ == '__main__':
    unittest.main()
