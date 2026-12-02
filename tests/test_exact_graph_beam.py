"""Exercise production graph moves after the primary objective is full."""

from pathlib import Path
import sys
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    from exact_graph_beam import Probe, _inspect_standard_input
    from exact_scheduler import solve_exact
    from input_rules import resolve_wip
    from platforms import normalize_platforms
    from scheduler import input_fingerprint, run


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactGraphBeamTest(unittest.TestCase):
    def test_full_delivery_search_keeps_wafer_optimum_and_merges_state_runs(self):
        data = data_for({'P': [['CP1', 'R', 10]], 'Q': [['CP1', 'S', 10]],
                         'R': [['CP1', 'R', 10]]},
                        [('P', 1, START), ('Q', 1, '2026-09-01 01:00:00'),
                         ('R', 1, '2026-09-01 06:00:00')])
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        options = dict(algorithm='greedy', bakeWindowHours=0)
        hint = run(data, options)
        probe = Probe(data, hint, 3, reduce_changeovers=True)
        original, best, _, _ = probe.search(width=3, cap=10, rounds=3)
        self.assertEqual(original.score[:3], (3, -2, -2))
        self.assertEqual(best.score[:3], (3, -1, -1))
        self.assertGreater(probe.stats['allMonthGraph'], 1)

        solved = solve_exact(data, options, mode='fixed-order-calendar', wall_seconds=5,
                             hint=hint, all_monthly=True, cp_order_template=probe.template(best))
        audit, _ = _inspect_standard_input(data, input_fingerprint(data), solved['schedule'])
        self.assertEqual(audit['score'][:3], (3, 1, 1))
        self.assertFalse(audit['hardViolations'])


if __name__ == '__main__':
    unittest.main()
