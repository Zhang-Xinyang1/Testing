"""Check a recipe group move against fixed-order CP-SAT and the evaluator."""

from pathlib import Path
import sys
import unittest

from test_exact_scheduler import HOUR, START, data_for, ortools, parse_date

if ortools is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    from exact_graph_beam import Probe, _inspect_standard_input
    from exact_recipe_group import apply_candidate, nominations, trial_selection
    from exact_scheduler import solve_exact
    from input_rules import resolve_wip
    from platforms import normalize_platforms
    from scheduler import input_fingerprint, run


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactRecipeGroupTests(unittest.TestCase):
    def test_move_sole_recipe_to_an_existing_compatible_run(self):
        data = data_for({lot: [['CP1', recipe, 10]] for lot, recipe in
                         [('A', 'R'), ('B', 'S'), ('C', 'R'), ('D', 'S')]},
                        [(lot, 1, START) for lot in 'ABCD'])
        data['eqp'].append(dict(id='CP-B', type='A', status='RUN', recipe='S', card='C3'))
        data['recipes'][1]['cards'].append('C3')
        data['cardSetupMinutes']['C3'] = 10
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        options = dict(algorithm='greedy', bakeWindowHours=0)
        seed = run(data, options)
        assignment = {'A': ('CP-A', 'C1'), 'B': ('CP-A', 'C2'), 'C': ('CP-A', 'C1'), 'D': ('CP-B', 'C3')}
        template = dict(seed, cpTasks=[
            dict(task, machine=assignment[task['prod']][0], card=assignment[task['prod']][1],
                 start=parse_date(START) + 'ABCD'.index(task['prod']) * HOUR)
            for task in seed['cpTasks']
        ])
        initial_solve = solve_exact(data, options, mode='fixed-order-calendar', wall_seconds=6,
                                    hint=seed, resource_order_template=template)
        original = initial_solve['schedule']
        self.assertIsNotNone(original, initial_solve['stages'])
        audit, _ = _inspect_standard_input(data, input_fingerprint(data), original)
        self.assertEqual(audit['score'][:3], (4, 2, 2))

        probe = Probe(data, original, 5)
        witness = probe.graph.calculate()
        initial = probe.capture(witness, probe.evaluate(witness), ())
        move = next(move for move in nominations(probe, initial, 6)
                    if probe.graph.machines[move[3]]['id'] == 'CP-A'
                    and probe.graph.machines[move[4]]['id'] == 'CP-B')
        self.assertEqual(move[0], -2)
        self.assertEqual(len(move[6]), 1)
        self.assertGreaterEqual(len(trial_selection(probe, initial, original, move)['cp']), 2)
        proposed = apply_candidate(probe, initial, move)
        self.assertEqual(proposed.score[:3], (4, 0, 0))

        replay = solve_exact(data, options, mode='fixed-order-calendar', wall_seconds=6, hint=original,
                             cp_order_template=probe.template(proposed), all_monthly=True,
                             strict_improve='monthlyChangeovers')['schedule']
        audit, _ = _inspect_standard_input(data, input_fingerprint(data), replay)
        self.assertEqual(audit['score'][:3], (4, 0, 0))
        self.assertFalse(audit['hardViolations'])


if __name__ == '__main__':
    unittest.main()
