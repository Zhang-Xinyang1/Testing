"""Small pure-integer checks for carried-state idle evidence."""

from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_full_delivery_time_bound import integer_timestamp
from exact_profile_prefix_idle import _CpWork, _prefix_at, _route_work, _strongest_for_mask, maximum_prefix_idle
from scheduler import MIN


class ProfilePrefixIdleTest(unittest.TestCase):
    def test_matches_independent_integer_prefix_scan_with_crossing_work(self):
        fixed = ((-2, 2), (1, 3), (10, 12))
        appointments = ((4, 8, 3), (-4, -1, 2))
        supply = ((7, 4), (9, 6))
        cutoff = 13

        def count(start, end, stop):
            return len(set(range(start, end)) & set(range(stop)))

        def independently(stop):
            reserved = len({tick for start, end in fixed for tick in range(start, end)} & set(range(stop)))
            movable = sum(max(count(clock, clock+duration, stop) for clock in range(start, end+1))
                          for start, end, duration in appointments)
            work = sum(max(count(clock, clock+duration, stop) for clock in range(ready, cutoff+1))
                       for ready, duration in supply)
            return max(0, stop-reserved-movable-work)

        result = maximum_prefix_idle(fixed, appointments, supply, cutoff)
        expected = max(range(cutoff+1), key=lambda stop: (independently(stop), -stop))
        self.assertEqual((result['cutoffMs'], result['idleLowerMs']), (expected, independently(expected)))
        # The first operation can perform only 2 of its 4 ticks before this cutoff.
        crossing = _prefix_at([(0, 3)], [(4, 7)], supply, 9)
        self.assertEqual(crossing['pureProcessingUpperMs'], 2)
        self.assertEqual(crossing['idleLowerMs'], 1)

    def test_takes_the_minimum_over_candidate_carried_devices(self):
        devices = {'C1': 'C', 'C2': 'C', 'A1': 'A'}
        initial = {'C1': ('R', 'X', 2), 'C2': ('R', 'X', 4), 'A1': ('R', 'X', 2)}
        fixed = {'C1': [(-1, 2)], 'C2': [(-1, 4)]}
        appointments = {'C2': [(8, 10, 2)]}
        jobs = (
            _CpWork('early', 0, 'R', 3, {'C1': 4, 'C2': 4, 'A1': 4}),
            _CpWork('required', 2, 'R', 3, {'C1': 16, 'C2': 16}),
        )
        inputs = ('C', 'R', devices)
        witness = _strongest_for_mask(jobs, {'C', 'A'}, *inputs, initial, fixed, appointments, {'X'})
        self.assertEqual(witness['targetLotKey'], 'required')
        self.assertEqual(witness['minimumIdleMs'], 7)
        self.assertEqual([row['idleLowerMs'] for row in witness['eligibleDevices']], [11, 7])
        unknown = dict(initial, C2=('R', None, 4))
        weaker = _strongest_for_mask(jobs, {'C', 'A'}, *inputs, unknown, fixed, appointments, {'X'})
        self.assertEqual(weaker['minimumIdleMs'], 0)

    def test_a_profile_exit_requires_a_job_forced_to_the_selected_type(self):
        jobs = (_CpWork('either', 0, 'R', 2, {'A1': 10, 'C1': 10}),)
        witness = _strongest_for_mask(jobs, {'A', 'C'}, 'C', 'R', {'A1': 'A', 'C1': 'C'},
                                      {'C1': ('R', 'X', 2)}, {'C1': [(0, 2)]}, {}, {'X'})
        self.assertEqual(witness, dict(minimumIdleMs=0, eligibleDevices=[]))

    def test_route_paid_preparation_is_bounded_from_the_initial_wip_release(self):
        start = '2026-09-01T00:00:00+08:00'
        data = dict(wip=[], flows={'P': [['CP1', 'R', 10], ['QTIME1', '7', 7], ['CP2', 'S', 5]]},
                    lots=[['P-earlier', 'P', 'C', 1, start],
                          ['P-later', 'P', 'C', 1, '2026-09-01T02:30:00+08:00']],
                    recipes=[dict(recipe='R', cards=['X']), dict(recipe='S', cards=['Y'])],
                    cardSetupMinutes={'X': 3, 'Y': 4})
        machines = [dict(id='C1', type='C', available=True)]
        work = tuple(_route_work(data, machines, [], {'C1': [(-MIN, MIN)]},
                                 {'C1': ('Old', 'Z', MIN)}, integer_timestamp(start)))
        self.assertEqual([row.first_by_machine['C1'] // MIN for row in work], [124, 141, 150, 167])


if __name__ == '__main__':
    unittest.main()
