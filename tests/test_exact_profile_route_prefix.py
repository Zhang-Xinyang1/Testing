"""Verify appointment geometry and route timing without starting a solver."""

from copy import deepcopy
from itertools import product
import unittest

from test_exact_ordinary_time_grid import START, source
from exact_grid_device_capacity import grid_device_capacity_certificate
from exact_profile_route_prefix import _first_processing_start, profile_route_earliest
from scheduler import HOUR, MIN, parse_date, run


CP = 'CP-A'
JOB = 'LOT-000001', 0


class ProfileRoutePrefixTest(unittest.TestCase):
    def setUp(self):
        self.data = source()
        self.data['pm'] = []
        self.data['borrow'] = []
        self.data['flows']['P'] = [['CP1', 'R', 40]]
        self.origin = parse_date(START)

    def starts(self, domains):
        return profile_route_earliest(self.data, grid_device_capacity_certificate(self.data), domains)

    def test_appointment_jumps_keep_contact_and_recheck_after_a_jump(self):
        self.assertEqual(_first_processing_start([(8, 12), (14, 17), (20, 22)], 5, 3), 5)
        self.assertEqual(_first_processing_start([(8, 12)], 12, 3), 12)
        self.assertEqual(_first_processing_start([(8, 12), (14, 17), (20, 22)], 6, 3), 17)

        for first, width, duration, processing, earliest in product(range(3), range(4), range(1,4), range(1,4), range(5)):
            last = first + width
            expected = next(t for t in range(earliest, 20)
                            if any(t+processing <= at or at+duration <= t for at in range(first, last+1)))
            self.assertEqual(_first_processing_start([(last, first+duration)], earliest, processing), expected)

    def test_uses_movable_borrow_window_and_bake_release_before_next_cp(self):
        self.data['meta']['days'] = 3
        self.data['lots'][0][3:5] = [12, '2026-09-01 09:00:00']
        self.data['eqp'].append(dict(self.data['eqp'][0], id='CP-A2'))
        self.data['flows']['P'] = [['CP1','R',40], ['BAKE','210C24H',1], ['QTIME1','7',0], ['CP2','R',5]]
        self.data['borrow'] = [dict(eqp=CP, date=START, hours=10)]
        terminal = 'LOT-000001', 3
        whole = self.starts({JOB: (8*HOUR, [CP, 'CP-A2']), terminal: (HOUR, [CP])})
        self.assertEqual(whole[JOB], {CP: self.origin + 18*HOUR, 'CP-A2': self.origin + 9*HOUR})
        self.assertEqual(whole[terminal][CP], self.origin + 43*HOUR + 7*MIN)
        pinned = self.starts({JOB: (8*HOUR, [CP]), terminal: (HOUR, [CP])})
        self.assertEqual(pinned[terminal][CP], self.origin + 52*HOUR + 7*MIN)

    def add_wip(self, lot, start, end, recipe, card, **fields):
        self.data['lots'].append([lot, 'P', 'A', 2, START, 'W1', START, START, 1])
        self.data['wip'].append(dict(lotId=lot, step='CP1', eqp=CP, start=start, end=end,
                                     recipe=recipe, card=card, **fields))

    def test_unique_carried_state_charges_needed_preparation_before_but_not_after_lot_release(self):
        self.add_wip('WIP-A', '2026-08-31 23:00:00', '2026-09-01 02:00:00', 'R0', 'C0')
        self.data['recipes'][0]['cards'] = ['C1', 'C2']
        self.data['cardSetupMinutes'] = {'C1':30, 'C2':12}
        self.data['explicitCardTypes'] = {'C2':'B'}
        domains = {JOB: (80*MIN, [CP])}
        self.assertEqual(self.starts(domains)[JOB][CP], self.origin + 4*HOUR + 30*MIN)
        self.data['wip'][0]['cardInferred'] = True
        self.assertEqual(self.starts(domains)[JOB][CP], self.origin + 4*HOUR)
        self.data['lots'][0][4] = '2026-09-01 05:00:00'
        self.assertEqual(self.starts(domains)[JOB][CP], self.origin + 5*HOUR)

    def test_future_fixed_wip_can_reset_the_carried_state(self):
        self.add_wip('WIP-A', '2026-08-31 23:00:00', '2026-09-01 02:00:00', 'R0', 'C0')
        self.add_wip('WIP-B', '2026-09-01 02:05:00', '2026-09-01 02:10:00', 'R', 'C1')
        self.data['lots'][0][4] = '2026-09-01 02:10:00'
        self.assertEqual(self.starts({JOB: (80*MIN, [CP])})[JOB][CP], self.origin + 2*HOUR + 10*MIN)

    def test_remaining_bake_must_clear_the_strict_month_end(self):
        self.data['flows']['P'].append(['BAKE','210C24H',24])
        self.data['lots'][0][4] = '2026-09-01 20:39:00'
        domains = {JOB: (80*MIN,[CP])}
        self.assertEqual(self.starts(domains)[JOB], {CP: self.origin + 20*HOUR + 39*MIN})
        self.data['lots'][0][4] = '2026-09-01 20:40:00'
        self.assertEqual(self.starts(domains), {JOB:{}})

    def test_leading_qtime_runs_from_actual_release_before_equipment_opens(self):
        self.data['flows']['P'].insert(0, ['QTIME1','7',7])
        self.data['mps'] = [dict(ppn='P', platform='A', mps=2)]
        operation = 'LOT-000001', 1
        for release, delay in (('2026-08-31 23:53:00', 0), ('2026-08-31 23:55:00', 2*MIN)):
            with self.subTest(release=release):
                self.data['lots'][0][4] = release
                expected = self.origin + delay
                actual = run(self.data, dict(algorithm='greedy'))
                self.assertEqual(actual['cpTasks'][0]['start'], expected)
                self.assertEqual(self.starts({operation: (80*MIN, [CP])})[operation][CP], expected)

    def test_leading_bake_does_not_begin_before_the_planning_origin(self):
        self.data['flows']['P'].insert(0, ['BAKE','210C24H',24])
        self.data['lots'][0][4] = '2026-08-31 23:00:00'
        operation = 'LOT-000001', 1
        self.assertEqual(self.starts({operation: (80*MIN, [CP])})[operation][CP], self.origin + 26*HOUR)

    def test_rejects_incomplete_domains_and_altered_calendar_evidence(self):
        clock = grid_device_capacity_certificate(self.data)
        with self.assertRaisesRegex(ValueError, 'cover exactly'):
            profile_route_earliest(self.data, clock, {})
        with self.assertRaisesRegex(ValueError, 'duration differs'):
            profile_route_earliest(self.data, clock, {JOB: (81*MIN,[CP])})
        with self.assertRaisesRegex(ValueError, 'source-ineligible'):
            profile_route_earliest(self.data, clock, {JOB: (80*MIN,['MISSING'])})

        altered = deepcopy(clock)
        altered['devices'][CP]['fixedBlockers'].append(dict(kind='downtime', startMs=self.origin, endMs=self.origin+HOUR))
        with self.assertRaisesRegex(ValueError, 'does not replay'):
            profile_route_earliest(self.data, altered, {JOB: (80*MIN,[CP])})


if __name__ == '__main__':
    unittest.main()
