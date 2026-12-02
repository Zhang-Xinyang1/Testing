"""Check canonical sorted BAKE against an explicit membership model."""

from dataclasses import dataclass
from pathlib import Path
import sys
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_bake_pools import add_pooled_bake_resources
from exact_bake_sorted import add_sorted_bake_resources
from scheduler import HOUR


@dataclass(frozen=True)
class _Bake:
    lot_key: str
    op_index: int
    recipe: str
    start: object
    present: object = None


def _hours(milliseconds):
    return milliseconds // HOUR


def _chamber(key, fixed=()):
    return dict(id=key, eqp='O', available=True,
                reserved=[(begin * HOUR, end * HOUR) for begin, end in fixed])


def _operations(model, rows):
    return [_Bake(lot, index, recipe, model.new_int_var(first, last, lot + '_' + str(index)))
            for lot, index, recipe, first, last in rows]


def _collect(builder, optimize=False):
    model = cp_model.CpModel()
    chambers = [_chamber('C1'), _chamber('C2'), _chamber('C3', [(28, 29)])]
    pm_start = model.new_int_var(28, 30, 'pm_start')
    pm = model.new_fixed_size_interval_var(pm_start, 1, '')
    calendar = {chamber['id']: [pm] for chamber in chambers}
    operations = _operations(model, [('U', 0, 'R', 0, 2), ('V', 0, 'R', 0, 1),
                                      ('W', 0, 'R', 1, 3), ('X', 0, 'S', 0, 1),
                                      ('Y', 0, 'S', 0, 2)])
    resource = builder(model, operations, chambers, _hours, _hours, 60, calendar_intervals=calendar)
    last_release = model.new_int_var(0, 60, '')
    occupied = model.new_int_var(0, 60, '')
    model.add_max_equality(last_release, [op.start+26 for op in operations])
    model.add_max_equality(occupied, resource.resource_ends)
    if optimize:
        model.minimize(100*last_release + occupied)

    class _Records(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.points = set()

        def on_solution_callback(self):
            records = resource.extract(self)
            start_by_op = {(op.lot_key, op.op_index): self.value(op.start) for op in operations}
            seen = set()
            end_by_lane = {}
            maintenance = self.value(pm_start)
            for batch in records:
                begin, end = batch['start'], batch['end']
                assert maintenance != 28
                assert begin >= maintenance+1 or end <= maintenance
                assert batch['process_start'] == begin+2
                assert batch['release'] == begin+26
                assert end == begin+28
                if batch['chamber'] == 'C3':
                    assert begin >= 29 or end <= 28
                assert end_by_lane.get(batch['chamber'], 0) <= begin
                end_by_lane[batch['chamber']] = end
                assert 1 <= len(batch['members']) <= 4
                for member in batch['members']:
                    assert member not in seen and start_by_op[member] == begin
                    seen.add(member)
            assert seen == start_by_op.keys()
            self.points.add((maintenance, self.value(last_release), self.value(occupied),
                             tuple(start_by_op.values())))

    assert not model.validate(), model.validate()
    solver = cp_model.CpSolver()
    solver.parameters.enumerate_all_solutions = not optimize
    solver.parameters.num_workers = 1
    records = _Records()
    assert solver.solve(model, records) == cp_model.OPTIMAL
    return (solver.objective_value if optimize else records.points), resource


def _collect_optional(builder, optimize=False):
    model = cp_model.CpModel()
    chambers = [_chamber('C1'), _chamber('C2'), _chamber('C3', [(28, 29)])]
    pm_start = model.new_int_var(28, 30, 'shared_pm_start')
    pm = model.new_fixed_size_interval_var(pm_start, 1, 'shared_pm')
    operations = [
        _Bake('A', 0, 'R', model.new_int_var(0, 1, 'A')),
        _Bake('B', 0, 'R', model.new_int_var(0, 1, 'B'), model.new_bool_var('keep_B')),
        _Bake('C', 0, 'S', model.new_int_var(0, 1, 'C'), model.new_bool_var('keep_C')),
        _Bake('D', 0, 'R', model.new_int_var(42, 42, 'D'), model.new_bool_var('keep_D')),
    ]
    resource = builder(model, operations, chambers, _hours, _hours, 60,
                       calendar_intervals={chamber['id']: [pm] for chamber in chambers})
    cutoff = 27
    monthly = []
    for op in operations:
        done = model.new_bool_var('monthly_' + op.lot_key)
        model.add(op.start + 26 < cutoff).only_enforce_if(done)
        if op.present is None:
            model.add(op.start + 26 >= cutoff).only_enforce_if(~done)
        else:
            model.add_implication(done, op.present)
            model.add(op.start + 26 >= cutoff).only_enforce_if(op.present, ~done)
        monthly.append(done)
    occupancy = model.new_int_var(0, 60, 'occupancy')
    model.add_max_equality(occupancy, [0, *resource.resource_ends])
    if optimize:
        model.maximize(100 * sum(monthly) - occupancy)

    class _Records(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.points = set()

        def on_solution_callback(self):
            starts = {(op.lot_key, op.op_index): self.value(op.start)
                      for op in operations if op.present is None or self.value(op.present)}
            occupancy_end = self.value(occupancy)
            rows = resource.extract(self)
            occupied = {}
            seen = set()
            for row in rows:
                begin, release, end = row['start'], row['release'], row['end']
                assert release == begin + 26 and end == begin + 28
                assert end <= self.value(pm_start) or begin >= self.value(pm_start) + 1
                if row['chamber'] == 'C3':
                    assert end <= 28 or begin >= 29
                assert begin >= occupied.get(row['chamber'], 0)
                occupied[row['chamber']] = end
                for key in row['members']:
                    assert key not in seen and starts[key] == begin
                    seen.add(key)
            assert seen == starts.keys()
            assert occupancy_end == max(occupied.values(), default=0)
            self.points.add((self.value(pm_start), tuple(starts.items()), self.value(sum(monthly)), occupancy_end))

    assert not model.validate(), model.validate()
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.enumerate_all_solutions = not optimize
    records = _Records()
    assert solver.solve(model, records) == cp_model.OPTIMAL
    return solver.objective_value if optimize else records.points


class ExactBakeSortedTest(unittest.TestCase):
    def test_pool_and_sorted_models_have_equal_timing_projection_and_optimum(self):
        expected, _ = _collect(add_pooled_bake_resources)
        actual, resource = _collect(add_sorted_bake_resources)
        self.assertEqual(expected, actual)
        self.assertGreater(len(actual), 0)
        self.assertGreater(resource.comparators, 0)
        self.assertEqual(resource.pool_sizes, (1, 2))
        self.assertEqual(_collect(add_pooled_bake_resources, True)[0],
                         _collect(add_sorted_bake_resources, True)[0])

    def test_five_equal_arrivals_fill_two_real_batches(self):
        model = cp_model.CpModel()
        operations = _operations(model, [(str(i), 0, 'R', 0, 0) for i in range(5)])
        resource = add_sorted_bake_resources(model, operations, [_chamber('C1'), _chamber('C2')],
                                             _hours, _hours, 30)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        result = resource.extract(solver)
        self.assertEqual(sorted(len(row['members']) for row in result), [1, 4])
        self.assertEqual({row['chamber'] for row in result}, {'C1', 'C2'})
        self.assertEqual({(row['release'], row['end']) for row in result}, {(26, 28)})

        model = cp_model.CpModel()
        operations = _operations(model, [(str(i), 0, 'R', 0, 0) for i in range(9)])
        add_sorted_bake_resources(model, operations, [_chamber('C1'), _chamber('C2')], _hours, _hours, 30)
        self.assertEqual(solver.solve(model), cp_model.INFEASIBLE)

    def test_warm_start_from_extra_same_time_batches_canonicalizes_hints(self):
        model = cp_model.CpModel()
        operations = _operations(model, [(str(i), 0, 'R', 0, 2) for i in range(5)])
        lanes = ['C1', 'C2', 'C3']
        hint = {'lots': [dict(key=op.lot_key, routeTasks=[dict(step='BAKE', opIndex=0, start=0)])
                         for op in operations],
                'batches': [dict(recipe='R', start=0, chamber=lane) for lane in lanes]}
        for operation in operations:
            model.add_hint(operation.start, 0)
        resource = add_sorted_bake_resources(model, operations, [_chamber(lane) for lane in lanes],
                                             _hours, _hours, 60, hint=hint)
        self.assertGreater(resource.comparators, 0)
        hinted = set(model.proto.solution_hint.vars)
        self.assertTrue(all(index in hinted or var.domain[0] == var.domain[-1]
                            for index, var in enumerate(model.proto.variables)))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.fix_variables_to_their_hinted_value = True
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        result = resource.extract(solver)
        self.assertEqual(sorted(len(row['members']) for row in result), [1, 4])
        self.assertEqual({row['chamber'] for row in result}, {'C1', 'C2'})

    def test_repeated_bake_of_one_lot_follows_release_and_can_change_chamber(self):
        model = cp_model.CpModel()
        operations = _operations(model, [('LOT', 0, 'R', 0, 0), ('LOT', 2, 'R', 0, 28)])
        resource = add_sorted_bake_resources(model, operations, [_chamber('C1'), _chamber('C2')],
                                             _hours, _hours, 60)
        model.minimize(operations[1].start)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        result = resource.extract(solver)
        self.assertEqual([row['start'] for row in result], [0, 26])
        self.assertEqual([row['members'] for row in result], [[('LOT', 0)], [('LOT', 2)]])
        self.assertNotEqual(result[0]['chamber'], result[1]['chamber'])

    def test_optional_projection_and_optimum_match_pool_with_wip_and_whole_pool_pm(self):
        expected = _collect_optional(add_pooled_bake_resources)
        actual = _collect_optional(add_sorted_bake_resources)
        self.assertEqual(expected, actual)
        self.assertTrue(any(len(starts) == 1 for _, starts, _, _ in actual))
        self.assertTrue(any(monthly == 3 and occupancy == 28 for _, _, monthly, occupancy in actual))
        self.assertTrue(all(not any(key == ('D', 0) for key, _ in starts) for _, starts, _, _ in actual))
        self.assertEqual(_collect_optional(add_pooled_bake_resources, True), 272)
        self.assertEqual(_collect_optional(add_sorted_bake_resources, True), 272)

    def test_missing_lots_use_no_slot_among_equal_arrivals_and_no_phantom_end(self):
        for retained in (0, 4, 5):
            with self.subTest(retained=retained):
                model = cp_model.CpModel()
                operations = [_Bake(str(index), 0, 'R', model.new_int_var(0, 0, str(index)),
                                    model.new_bool_var('keep_' + str(index))) for index in range(10)]
                for index, op in enumerate(operations):
                    model.add(op.present == (index < retained))
                chambers = [_chamber('C1'), _chamber('C2')][:int(retained > 0) + int(retained > 4)]
                resource = add_sorted_bake_resources(model, operations, chambers, _hours, _hours, 30)
                solver = cp_model.CpSolver()
                solver.parameters.num_workers = 1
                self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
                batches = resource.extract(solver)
                self.assertEqual({key for batch in batches for key, _ in batch['members']},
                                 {str(index) for index in range(retained)})
                self.assertEqual(sorted(len(row['members']) for row in batches),
                                 {0: [], 4: [4], 5: [1, 4]}[retained])
                self.assertEqual(max((solver.value(end) for end in resource.resource_ends), default=0),
                                 28 if retained else 0)

    def test_prefix_hint_ignores_late_archive_batch_missing_from_prefix(self):
        model = cp_model.CpModel()
        operations = [_Bake(str(index), 0, 'R', model.new_int_var(0, 32, str(index)),
                            model.new_bool_var('keep_' + str(index))) for index in range(3)]
        for index, operation in enumerate(operations):
            model.add_hint(operation.start, 0 if index < 2 else 30)
            model.add_hint(operation.present, int(index < 2))
        hint = dict(lots=[dict(key=operation.lot_key, routeTasks=[
            dict(step='BAKE', opIndex=0, start=0 if index < 2 else 30 * HOUR)])
                          for index, operation in enumerate(operations)],
            batches=[dict(recipe='R', start=0, chamber='C1')])
        resource = add_sorted_bake_resources(model, operations, [_chamber('C1'), _chamber('C2')],
                                             _hours, _hours, 60, hint=hint)
        hinted = set(model.proto.solution_hint.vars)
        self.assertTrue(all(index in hinted or var.domain[0] == var.domain[-1]
                            for index, var in enumerate(model.proto.variables)))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.fix_variables_to_their_hinted_value = True
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        self.assertEqual([row['members'] for row in resource.extract(solver)], [[('0', 0), ('1', 0)]])

    def test_repeated_optional_bakes_keep_release_order_across_a_missing_operation(self):
        model = cp_model.CpModel()
        operations = [_Bake('LOT', index, 'R', model.new_int_var(0, upper, str(index)),
                            model.new_bool_var('keep_' + str(index))) for index, upper in enumerate((0, 10, 30))]
        for index, op in enumerate(operations):
            model.add(op.present == (index != 1))
        resource = add_sorted_bake_resources(model, operations, [_chamber('C1'), _chamber('C2')],
                                             _hours, _hours, 60)
        model.minimize(operations[-1].start)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        self.assertEqual([(row['start'], row['members']) for row in resource.extract(solver)],
                         [(0, [('LOT', 0)]), (26, [('LOT', 2)])])


if __name__ == '__main__':
    unittest.main()
