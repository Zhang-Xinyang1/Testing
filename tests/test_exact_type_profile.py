from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from ortools.sat.python import cp_model

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from exact_type_profile import add_monthly_type_profiles, machines_for_type_profiles, partition_type_cover


class ExactTypeProfileTests(unittest.TestCase):
    def test_early_domains_preserve_all_supported_types_and_carried_devices(self):
        machines = [{'id': str(i), 'type': 'A' if i < 2 else 'C'} for i in range(4)]
        operations = [SimpleNamespace(lot_key='A', op_index=0, recipe='R'),
                      SimpleNamespace(lot_key='B', op_index=0, recipe='S')]
        expected = {('A', 0): {'0', '2', '3'}, ('B', 0): {'0', '1'}}
        self.assertEqual(machines_for_type_profiles(operations, machines, ['A', 'C'], {'R': [1, 2], 'S': [1]},
                                                   {'0': 'R'}), expected)

    def test_exact_type_budget_uses_carried_devices_and_one_new_device(self):
        model = cp_model.CpModel()
        machines = [{'id': str(i), 'type': 'A' if i < 2 else 'C'} for i in range(4)]
        owners = {lot: model.new_int_var(0, 3, lot) for lot in ('A', 'B')}
        cp = SimpleNamespace(machine_indices={str(i): i for i in range(4)}, machine_assignment=lambda lot, _: owners[lot])
        operations = [SimpleNamespace(lot_key=lot, op_index=0, present=None, recipe='R') for lot in owners]
        details = add_monthly_type_profiles(model, cp, operations, machines, ('A', 'C'), {'R': [1, 2, 3]},
                                            installed={'0': 'R', '1': 'X', '2': 'X', '3': 'X'},
                                            owner_hints=[{'recipe': 'R', 'machineType': 'C', 'machine': '2'}])
        self.assertTrue(details['typeIntroductionsUseEntireBudget'])
        self.assertEqual(details['sharedTypeMachineVariables'], 1)
        self.assertEqual(details['hintedTypeOwners'], 1)
        a, b = owners.values()
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        projection = set()
        for _ in range(16):
            if solver.solve(model) != cp_model.OPTIMAL:
                break
            pair = solver.value(a), solver.value(b)
            projection.add(pair)
            model.add_forbidden_assignments([a, b], [pair])
        self.assertEqual(projection, {(0, 0), (0, 2), (0, 3), (2, 0), (3, 0), (2, 2), (3, 3)})

    def test_both_recipe_types_must_be_used_for_a_two_type_mask(self):
        model = cp_model.CpModel()
        machines = [{'id': 'M1', 'type': 'A'}, {'id': 'M2', 'type': 'C'}]
        owners = {lot: model.new_int_var(0, 1, lot) for lot in ('A', 'B')}
        cp = SimpleNamespace(machine_indices={'M1': 0, 'M2': 1}, machine_assignment=lambda lot, _: owners[lot])
        operations = [SimpleNamespace(lot_key=lot, op_index=0, present=None, recipe='R') for lot in owners]
        details = add_monthly_type_profiles(model, cp, operations, machines, ('A', 'C'), {'R': [3]})
        self.assertEqual(details['supportedProfiles'], 1)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        self.assertEqual(sorted(solver.value(machine) for machine in owners.values()), [0, 1])
        model.add(owners['A'] == owners['B'])
        self.assertEqual(solver.solve(model), cp_model.INFEASIBLE)

    def test_joint_profiles_keep_only_jointly_supported_recipe_assignments(self):
        model = cp_model.CpModel()
        machines = [{'id': 'M1', 'type': 'A'}, {'id': 'M2', 'type': 'C'}]
        owners = {recipe: model.new_int_var(0, 1, recipe) for recipe in ('R', 'S')}
        cp = SimpleNamespace(machine_indices={'M1': 0, 'M2': 1}, machine_assignment=lambda lot, _: owners[lot])
        operations = [SimpleNamespace(lot_key=recipe, op_index=0, present=None, recipe=recipe) for recipe in owners]
        details = add_monthly_type_profiles(model, cp, operations, machines, ('A', 'C'), {'R': [1, 2], 'S': [1, 2]},
                                            joint=(('S', 'R'), [(1, 2), (2, 1)]))
        self.assertEqual(details['jointProfiles'], 2)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        self.assertEqual(solver.solve(model), cp_model.OPTIMAL)
        self.assertNotEqual(solver.value(owners['R']), solver.value(owners['S']))
        model.add(owners['R'] == owners['S'])
        self.assertEqual(solver.solve(model), cp_model.INFEASIBLE)

    def test_proof_type_branches_partition_every_complete_joint_profile(self):
        cover = dict(jointStatus='COMPLETE', jointRecipeOrder=['R', 'S'], typeOrder=['A', 'C'],
                     jointTypeMasks=[[1, 2], [2, 1], [3, 2]], hasRelaxedCover=True)
        decision = dict(kind='recipe-type-used', recipe='R', machineType='C')
        absent = partition_type_cover(cover, [(decision, False)])
        present = partition_type_cover(cover, [(decision, True)])
        self.assertEqual(absent['jointTypeMasks'], [[1, 2]])
        self.assertEqual(present['jointTypeMasks'], [[2, 1], [3, 2]])
        self.assertEqual(present['supportedTypeMasks'], {'R': [2, 3], 'S': [1, 2]})
        self.assertEqual(absent['jointTypeMasks'] + present['jointTypeMasks'], cover['jointTypeMasks'])
        with self.assertRaisesRegex(ValueError, 'complete joint cover'):
            partition_type_cover(dict(cover, jointStatus='INCOMPLETE'), [(decision, False)])
