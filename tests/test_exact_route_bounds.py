"""Check necessary monthly route bounds against independently known windows."""

import unittest

from test_exact_scheduler import START, data_for, ortools

from input_rules import resolve_wip
from platforms import normalize_platforms

if ortools is not None:
    from exact_route_bounds import derive_monthly_route_bounds
    from exact_scheduler import _load_lots, _production_calendar, _time_domain


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class MonthlyRouteBoundsTest(unittest.TestCase):
    def bounds(self, data):
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        ctx = _production_calendar(data, {})
        _load_lots(ctx)
        grid, _ = _time_domain(ctx, time_quantum_us=60_000_000)
        self.assertEqual(grid.quantum, 60_000_000)
        return derive_monthly_route_bounds(ctx, grid), ctx['lots'][0]['key']

    def test_only_immutable_calendar_records_reduce_cp_windows(self):
        data = data_for({'P': [['CP1', 'R', 60]]}, [('P', 1, START)],
                        downtime=[dict(eqp='CP-A', start=START, end='2026-09-01 06:00:00')],
                        pm=[dict(eqp='CP-A', early='2026-09-01', due='2026-09-01', over='2026-09-01',
                                 hours=2, start='2026-09-01 06:00:00'),
                            dict(eqp='CP-A', early='2026-09-01', due='2026-09-01', over='2026-09-01', hours=3)],
                        borrow=[dict(eqp='CP-A', start='2026-09-01 20:00:00', hours=4, executed=True),
                                dict(eqp='CP-A', start='2026-09-01 14:00:00', hours=2)])
        data['meta']['days'] = 1
        data['lots'][0][2] = data['mps'][0]['platform'] = 'A;B'
        data['eqp'].extend([dict(id='CP-B', type='B', status='RUN'),
                            dict(id='CP-A2', type='A', status='RUN')])
        data['explicitCardTypes'] = {'C1': 'A'}
        data['constraints'] = [dict(eqp='CP-A2', recipe='R')]
        bounds, key = self.bounds(data)
        self.assertEqual(bounds.infeasible_lots, ())
        self.assertEqual(bounds.timing_windows[key, 0], (0, 19 * 60, 8 * 60, 19 * 60))
        self.assertEqual(bounds.latest_release[key, 0], 20 * 60)
        self.assertEqual(bounds.resource_windows[key, 0], {'CP-A': (8 * 60, 19 * 60)})

    def test_bake_cooldown_obeys_fixed_pm_beyond_the_month_end(self):
        data = data_for({'P': [['BAKE', '210C24H', 24]]}, [('P', 1, '2026-09-01 20:30:00')],
                        pm=[dict(eqp='O', early='2026-09-03', due='2026-09-03', over='2026-09-03',
                                 hours=2, start='2026-09-03 00:30:00')])
        bounds, key = self.bounds(data)
        self.assertEqual(bounds.infeasible_lots, ())
        self.assertEqual(bounds.resource_windows[key, 0], {'O-C1': (1230, 1230)})
        self.assertEqual(bounds.latest_release[key, 0], 2790)

        data['lots'][0][4] = '2026-09-01 20:31:00'
        bounds, key = self.bounds(data)
        self.assertEqual(bounds.infeasible_lots, (key,))

    def test_positive_qtime_propagates_both_ways_and_cutoff_is_strict(self):
        data = data_for({'P': [['CP1', 'R', 60], ['QTIME1', '7', 7], ['CP2', 'R', 30]]},
                        [('P', 1, START)])
        data['meta']['days'] = 1
        bounds, key = self.bounds(data)
        self.assertEqual(bounds.infeasible_lots, ())
        self.assertEqual([bounds.timing_windows[key, i][2:] for i in range(3)],
                         [(0, 1342), (60, 1402), (67, 1409)])
        self.assertEqual([bounds.latest_release[key, i] for i in range(3)], [1402, 1409, 1439])

        data['lots'][0][4] = '2026-09-01 22:23:00'
        bounds, key = self.bounds(data)
        self.assertEqual(bounds.infeasible_lots, (key,))


if __name__ == '__main__':
    unittest.main()
