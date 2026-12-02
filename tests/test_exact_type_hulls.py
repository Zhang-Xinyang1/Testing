"""Compare saturated recipe hulls with physical small CP sequences."""

from itertools import groupby, product
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_cp_resources import add_cp_resources
from exact_scheduler import Operation
from exact_type_hulls import add_saturated_recipe_hulls
from scheduler import MIN, parse_date


def _operation(key, recipe, block, start, end):
    return Operation(key, 0, ['A'], 'CP1', recipe, end-start, block, start, end)


def _solve(model, callback=None):
    error = model.validate()
    if error:
        raise AssertionError(error)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.enumerate_all_solutions = callback is not None
    return solver.solve(model, callback), solver


class SaturatedRecipeHullsTest(unittest.TestCase):
    def test_hull_does_not_reserve_the_calendar_and_allows_touching_endpoints(self):
        model = cp_model.CpModel()
        ops = [_operation('one', 'R', 0, 0, 4), _operation('two', 'R', 6, 6, 8),
               _operation('three', 'S', 8, 128, 130)]
        machine = dict(id='A1', type='A', available=True, initialRecipe='R', initialCard='C')
        machines = [machine]
        data = {'meta': {'start': '2026-09-01'}, 'eqp': machines,
                'recipes': [{'recipe': 'R', 'cards': ['C']}, {'recipe': 'S', 'cards': ['C']}]}
        origin = parse_date(data['meta']['start'])
        appointment = model.new_fixed_size_interval_var(4, 2, 'maintenance')
        cp = add_cp_resources(model, ops, machines, data, lambda instant: int((instant-origin)/MIN),
                              lambda ms: ms // MIN, 400, calendar_intervals={'A1': [appointment]})
        model.add(cp.monthly_changes == 1)
        stats = add_saturated_recipe_hulls(model, cp, ops, machines, {'A1': 'R'})
        status, _ = _solve(model)
        self.assertEqual(status, cp_model.OPTIMAL)
        self.assertEqual((stats['hulls'], stats['machineRows'], stats['carryBeforeRows']), (2, 1, 1))

    def test_recipe_return_and_late_carry_are_rejected(self):
        for path, installed in ((('R', 'S', 'R'), 'R'), (('S', 'R'), 'R')):
            with self.subTest(path=path):
                model = cp_model.CpModel()
                operations = [_operation(str(i), recipe, i*2, i*2, i*2+2) for i, recipe in enumerate(path)]
                cp = SimpleNamespace(machine_indices={'A1': 0}, machine_assignment=lambda _key, _index: 0)
                self.assertEqual(_solve(model)[0], cp_model.OPTIMAL)
                add_saturated_recipe_hulls(model, cp, operations, [{'id': 'A1'}], {'A1': installed})
                self.assertEqual(_solve(model)[0], cp_model.INFEASIBLE)

    def test_variable_assignments_equal_independent_sequence_filter(self):
        model = cp_model.CpModel()
        recipes = ('R', 'S', 'R', 'T')
        machines = [{'id': 'A1'}, {'id': 'A2'}]
        installed = {'A1': 'R', 'A2': 'S'}
        ops = [_operation(str(i), recipe, i, i, i+1) for i, recipe in enumerate(recipes)]
        choices = [model.new_int_var(0, 1, name) for name in ('r0', 's0', 'r1', 't0')]
        known = (0, 1, 0, 1)
        for variable, device in zip(choices, known):
            model.add_hint(variable, device)
        previous = model.new_bool_var('existing_calendar_machine_selector')
        model.add(choices[0] == 0).only_enforce_if(previous)
        model.add(choices[0] != 0).only_enforce_if(~previous)
        cp = SimpleNamespace(machine_indices={'A1': 0, 'A2': 1},
                             machine_assignment=lambda key, _index: choices[int(key)])
        stats = add_saturated_recipe_hulls(model, cp, ops, machines, installed)
        self.assertEqual((stats['reusedMachineSelectors'], stats['newMachineSelectors']), (1, 7))
        self.assertEqual(stats['optionalHulls'], 6)
        self.assertEqual(len(set(model.proto.solution_hint.vars)), len(model.proto.variables))

        class Witnesses(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__()
                self.assignments = set()

            def on_solution_callback(self):
                self.assignments.add(tuple(self.value(variable) for variable in choices))

        def supported(assignments):
            for code, carry in enumerate(installed.values()):
                used = [recipe for recipe, device in zip(recipes, assignments) if device == code]
                campaigns = [recipe for recipe, _members in groupby(used)]
                if len(set(campaigns)) != len(campaigns) or (carry in campaigns and campaigns[0] != carry):
                    return False
            return True

        collected = Witnesses()
        self.assertEqual(_solve(model, collected)[0], cp_model.OPTIMAL)
        self.assertEqual(collected.assignments,
                         {assignment for assignment in product(range(2), repeat=len(ops)) if supported(assignment)})
        self.assertIn(known, collected.assignments)
        self.assertNotIn((0, 0, 0, 1), collected.assignments)

    def test_requires_known_carry_for_every_candidate(self):
        model = cp_model.CpModel()
        cp = SimpleNamespace(machine_indices={'A1': 0}, machine_assignment=lambda _key, _index: 0)
        with self.assertRaisesRegex(ValueError, 'known recipe'):
            add_saturated_recipe_hulls(model, cp, [_operation('one', 'R', 0, 0, 1)], [{'id': 'A1'}], {})


if __name__ == '__main__':
    unittest.main()
