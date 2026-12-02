"""Selective CP machine order with fixed assignments and active calendars."""

from itertools import permutations
from pathlib import Path
import sys
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from diagnostics import inspect_run
from exact_cp_resources import add_cp_resources
from exact_scheduler import Operation, solve_exact
from scheduler import MIN, parse_date
from test_exact_scheduler import START, data_for


def _physical_run(thaw):
    origin = parse_date(START)
    machines = []
    operations, tasks = [], []
    model = cp_model.CpModel()
    reservations = {}
    for device in ('A1', 'A2'):
        machines.append(dict(id=device, type='A', available=True, initialRecipe=None, initialCard=None,
                             wip=[dict(recipe='R', card='C1', start='2026-08-31 23:45:00', end=START)]))
        reservations[device] = [model.new_fixed_size_interval_var(100, 20, 'movable appointment placeholder')]
        for position, (recipe, card) in enumerate((('R', 'C1'), ('S', 'C2'), ('R', 'C1'))):
            key = f'{device}-{position}'
            block = model.new_int_var(0, 699, '')
            start = model.new_int_var(0, 699, '')
            end = model.new_int_var(1, 700, '')
            model.add(end == start + 1)
            operations.append(Operation(key, 0, ['A'], 'CP1', recipe, 1, block, start, end))
            instant = origin + 300*position*MIN
            tasks.append(dict(machine=device, card=card, lotKey=key, opIndex=0, blockStart=instant, start=instant,
                              end=instant+MIN))
    data = {'meta': {'start': START}, 'eqp': machines, 'cardSetupMinutes': {'C1': 10, 'C2': 30},
            'recipes': [{'recipe': 'R', 'cards': ['C1']}, {'recipe': 'S', 'cards': ['C2']}]}
    cp = add_cp_resources(model, operations, machines, data, lambda instant: int((instant-origin)/MIN),
                          lambda ms: ms // MIN, 700, hint={'cpTasks': tasks}, lock_incumbent_order=True,
                          calendar_intervals=reservations, reorder_machines=thaw)
    model.minimize(cp.monthly_changes)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    if model.validate():
        raise AssertionError(model.validate())
    if solver.solve(model) != cp_model.OPTIMAL:
        raise AssertionError(solver.status_name())
    chosen = {operation.lot_key: (solver.value(operation.start), cp.selected(solver, operation.lot_key, 0))
              for operation in operations}
    return solver.value(cp.monthly_changes), solver.value(cp.whole_changes), chosen, cp.reorder_stats


class MachineReorderTests(unittest.TestCase):
    def test_named_machines_can_switch_order_without_changing_hardware(self):
        recipes = ('R', 'S', 'R')
        min_per_machine = min(sum(a != b for a, b in zip(('R', *order), order)) for order in permutations(recipes))
        for machines, expected in (((), (4, 4)), (('A1',), (2+min_per_machine,)*2),
                                   (('A1', 'A2'), (2*min_per_machine,)*2)):
            with self.subTest(machines=machines):
                monthly, whole, chosen, stats = _physical_run(machines)
                self.assertEqual((monthly, whole), expected)
                self.assertEqual(set(stats or {}), set(machines))
                for machine in ('A1', 'A2'):
                    assigned = [(start, key) for key, (start, pick) in chosen.items() if pick.machine == machine]
                    expected_keys = {f'{machine}-{i}' for i in range(3)}
                    self.assertEqual({key for _, key in assigned}, expected_keys)
                    keys = [key for _, key in sorted(assigned)]
                    if machine in machines:
                        self.assertEqual(chosen[keys[-1]][1].category, 'recipe-and-card')
                        self.assertEqual(chosen[keys[-1]][1].recipe_prep_ticks, 120)
                        self.assertEqual(chosen[keys[-1]][1].card_prep_ticks, 30)
                    else:
                        self.assertEqual(keys, sorted(expected_keys))
                    self.assertEqual([chosen[key][1].card for key in sorted(expected_keys)], ['C1', 'C2', 'C1'])

    def test_all_monthly_entry_keeps_active_appointments_and_renders(self):
        data = data_for({'U': [['CP1', 'R', 30]], 'V': [['CP1', 'S', 30]]},
                        [('U', 1, START), ('V', 1, START)],
                        borrow=[{'eqp': 'CP-A', 'date': '2026-09-01', 'hours': 1}])
        hint = solve_exact(data, wall_seconds=5)['schedule']
        response = solve_exact(data, wall_seconds=5, hint=hint, all_monthly=True, mode='fixed-order-calendar',
                               cp_reorder_machines=['CP-A'])
        self.assertEqual(response['rank'][:3], (2, -1, -1))
        self.assertEqual(response['cpReorders']['CP-A']['operations'], 2)
        self.assertEqual(response['cpReorders']['CP-A']['arcs'], 6)
        checks, wafers = inspect_run(dict(input=data, result=response['schedule']))
        self.assertEqual(wafers, 2)
        self.assertFalse([row for row in checks if row['code'].startswith('R')], checks)
        with self.assertRaisesRegex(ValueError, '按机台'):
            solve_exact(data, wall_seconds=5, hint=hint, mode='fixed-order', all_monthly=True,
                        cp_reorder_machines=['CP-A'])

    def test_fixed_wip_after_month_remains_in_physical_path_and_whole_score(self):
        origin = parse_date(START)
        machine = dict(id='A1', type='A', available=True, initialRecipe=None, initialCard=None,
                       wip=[dict(recipe='R', card='C1', start='2026-08-31 23:30:00', end=START),
                            dict(recipe='S', card='C2', start='2026-09-01 02:00:00',
                                 end='2026-09-01 02:30:00')])
        data = {'meta': {'start': START}, 'eqp': [machine],
                'recipes': [{'recipe': 'R', 'cards': ['C1']}, {'recipe': 'S', 'cards': ['C2']}]}
        for thaw in ((), ('A1',)):
            with self.subTest(thaw=thaw):
                model = cp_model.CpModel()
                operation = Operation('one', 0, ['A'], 'CP1', 'R', 1, 3, 3, 4)
                task = dict(lotKey='one', opIndex=0, machine='A1', card='C1',
                            blockStart=origin+3*MIN, start=origin+3*MIN, end=origin+4*MIN)
                cp = add_cp_resources(model, [operation], [machine], data,
                                      lambda instant: int((instant-origin)/MIN), lambda duration: duration // MIN,
                                      120, hint={'cpTasks': [task]}, lock_incumbent_order=True, reorder_machines=thaw)
                solver = cp_model.CpSolver()
                solver.parameters.num_workers = 1
                self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
                self.assertEqual(solver.value(cp.monthly_changes), 0)
                self.assertEqual(solver.value(cp.whole_changes), 1)
                self.assertEqual(cp.selected(solver, 'one', 0).from_recipe, 'R')


if __name__ == '__main__':
    unittest.main()
