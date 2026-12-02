"""Verify that a complete-route neighborhood can transfer work in both directions."""

from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools

from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import input_fingerprint

if ortools is not None:
    from diagnostics import inspect_run
    from exact_scheduler import solve_exact


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactGroupNeighborhoodTest(unittest.TestCase):
    def test_two_transfers_open_capacity_for_a_late_lot(self):
        routes = {name: [['CP1', 'R', 30]] for name in ('LATE', 'BRIDGE', 'RELIEF')}
        rows = [('LATE', 20, START), ('BRIDGE', 30, START), ('RELIEF', 30, START)]
        data = data_for(routes, rows)
        data['meta']['days'] = 1
        data['eqp'] = [dict(id='M-' + group, type=group, status='RUN', recipe='R', card='C1')
                       for group in ('CP-A', 'CP-B', 'CP-C')]
        allowed = ['CP-A', 'CP-A/CP-C', 'CP-B/CP-C']
        limited = deepcopy(data)
        for source_lot, seeded_lot, source_mps, seeded_mps, choices, seed_group in zip(
                data['lots'], limited['lots'], data['mps'], limited['mps'], allowed,
                ('CP-A', 'CP-A', 'CP-C')):
            source_lot[2] = source_mps['platform'] = choices
            seeded_lot[2] = seeded_mps['platform'] = seed_group
        seeded = solve_exact(limited, wall_seconds=10)
        self.assertEqual(seeded['rank'][0], 60)
        hint = seeded['schedule']
        for lot, choices in zip(hint['lots'], allowed):
            lot['platform'] = choices
        normalized = normalize_platforms(data)
        normalized['wip'] = resolve_wip(normalized)
        hint['changeovers']['inputSha256'] = input_fingerprint(normalized)
        result = solve_exact(data, wall_seconds=10, hint=hint, mode='neighborhood',
                             neighborhood_size=1, neighborhood_window_hours=24,
                             group_neighborhood=dict(window_hours=24, size=4, minimum_moves=1,
                                                     include_receivers=True))
        self.assertEqual(result['rank'][0], 80, result['stages'])
        actual = result['neighborhood']['groupChain']['actualMoves']
        self.assertEqual(dict(actual), {'CP-A → CP-C': 1, 'CP-C → CP-B': 1})
        findings, wafers = inspect_run(dict(input=data, result=result['schedule']))
        self.assertEqual(wafers, 80)
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)


if __name__ == '__main__':
    unittest.main()
