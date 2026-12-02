"""Check that a local BAKE solve can regroup movable lots around frozen batches."""

from types import SimpleNamespace
import unittest

from test_exact_scheduler import ortools

from scheduler import HOUR

if ortools is not None:
    from ortools.sat.python import cp_model
    from exact_bake_resources import add_bake_resources


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactBakeNeighborhoodTest(unittest.TestCase):
    def test_movable_batches_regroup_without_absorbing_frozen_members(self):
        chamber = 'O-C1'
        recipe = '210C24H'
        rows = [('F1', 0, 0), ('A', 28, 28), ('F2', 56, 56), ('B', 28, 84)]
        hint = {
            'lots': [{'key': key, 'routeTasks': [{'step': 'BAKE', 'opIndex': 0, 'batchId': key}]}
                     for key, _, _ in rows],
            'batches': [dict(id=key, chamber=chamber, start=start, end=start + 28)
                        for key, _, start in rows],
        }
        chambers = [dict(id=chamber, eqp='O', available=True)]

        def solve(movable):
            model = cp_model.CpModel()
            operations = [SimpleNamespace(lot_key=key, op_index=0, recipe=recipe, present=None,
                                          start=model.new_int_var(release, 120, key))
                          for key, release, _ in rows]
            bake = add_bake_resources(model, operations, chambers, int, lambda ms: ms // HOUR, 148,
                                      hint=hint, movable_keys=movable)
            end = model.new_int_var(0, 148, 'last_end')
            model.add_max_equality(end, bake.resource_ends)
            model.minimize(end)
            solver = cp_model.CpSolver()
            solver.parameters.num_search_workers = 1
            self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
            return solver.value(end), bake.extract(solver)

        # With the frozen order, four 28 h batches are consecutive. Regrouping
        # A and B fits one batch between F1 and F2, whose release is at hour 56.
        frozen_end, _ = solve(set())
        flexible_end, batches = solve({('A', 0), ('B', 0)})
        self.assertEqual(frozen_end, 112)
        self.assertEqual(flexible_end, 84)
        self.assertEqual([batch['members'] for batch in batches], [
            [('F1', 0)], [('A', 0), ('B', 0)], [('F2', 0)]])


if __name__ == '__main__':
    unittest.main()
