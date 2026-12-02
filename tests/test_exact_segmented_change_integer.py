"""Original schedule projections and tiny integer threshold certificates."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_segmented_change_integer import SegmentedIntegerCover, segmented_integer_threshold
from scheduler import parse_date
from test_exact_scheduler import START, data_for, ortools


def _anchored_input():
    data = data_for({'A': [['CP1', 'S', 1]], 'B': [['CP1', 'S', 60]], 'W': [['CP1', 'R', 1]]},
                    [('A', 1, START), ('B', 1, '2026-09-01 23:30:00'), ('W', 1, START)])
    data['wip'] = [{'lotId': 'W', 'eqp': 'CP-A', 'step': 'CP1', 'recipe': 'R', 'card': 'C1',
                    'start': '2026-08-31 23:59:00', 'end': START}]
    return data


class SegmentedIntegerScopeTest(unittest.TestCase):
    def test_rejects_unknown_or_later_anchor(self):
        data = _anchored_input()
        unknown = deepcopy(data)
        unknown['wip'][0]['recipe'] = None
        later = deepcopy(data)
        later['wip'][0]['start'] = START
        for outside in (unknown, later):
            with self.assertRaisesRegex(ValueError, 'known pre-month anchor'):
                SegmentedIntegerCover(outside, period_days=1)


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class SegmentedIntegerNativeTest(unittest.TestCase):
    def test_accepts_crossing_production_and_proves_one_necessary_change(self):
        from exact_scheduler import solve_exact

        data = _anchored_input()
        result = solve_exact(data, wall_seconds=8)
        self.assertTrue(result['optimal'])
        self.assertEqual(result['rank'][:3], (2, -1, -1))
        schedule = result['schedule']
        cp = next(task for task in schedule['cpTasks'] if task['lotId'] == 'B')
        fence = parse_date('2026-09-02')
        self.assertLess(cp['start'], fence)
        self.assertGreater(cp['end'], fence)
        projection = SegmentedIntegerCover(data, period_days=1).project(schedule)
        self.assertEqual(projection['projectedCost'], 1)
        self.assertEqual(projection['anchoredMachines'], 1)

        impossible = segmented_integer_threshold(data, period_days=1, threshold=0, wall_seconds=5)
        self.assertEqual(impossible['status'], 'INFEASIBLE')
        self.assertTrue(impossible['provedNoOriginalScheduleAtOrBelowThreshold'])
        self.assertEqual(impossible['monthlyChangeoversLowerBound'], 1)
        feasible = segmented_integer_threshold(data, period_days=1, threshold=1, wall_seconds=5)
        self.assertIn(feasible['status'], ('OPTIMAL', 'FEASIBLE'))
        self.assertFalse(feasible['provedNoOriginalScheduleAtOrBelowThreshold'])
        self.assertTrue(feasible['arithmeticReplay'])


if __name__ == '__main__':
    unittest.main()
