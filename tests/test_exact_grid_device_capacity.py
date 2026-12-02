"""Check the source-grid device capacity bound without model search."""

import unittest

from test_exact_ordinary_time_grid import LOT, START, source
from exact_grid_device_capacity import grid_device_capacity_certificate
from scheduler import DAY, HOUR, MIN, parse_date


class GridDeviceCapacityTest(unittest.TestCase):
    def setUp(self):
        self.data = source()
        self.data['cardSetupMinutes']['C1'] = 1
        self.data['pm'] = []
        self.data['borrow'] = []

    def add_device(self, eqp, status):
        machine = self.data['eqp'][0]
        self.data['eqp'].append(dict(machine, id=eqp, status=status))

    def test_rounds_each_available_device_instead_of_the_type_sum(self):
        self.add_device('CP-A2', 'RUN')
        self.add_device('CP-X', 'DOWN')
        result = grid_device_capacity_certificate(self.data)
        self.assertEqual(result['lastMonthlyFinishMs'], parse_date(START) + 2*DAY - 30_000)
        self.assertEqual(result['sourceTimeQuantumMs'], 30_000)
        self.assertEqual(result['chargedWorkQuantumMs'], MIN)
        self.assertEqual(result['chargedWork']['cpOperationCount'], 1)
        self.assertEqual(result['devices']['CP-X']['capacityUpperMs'], 0)
        for machine in ('CP-A', 'CP-A2'):
            device = result['devices'][machine]
            self.assertEqual(device['capacityUpperMs'], 2*DAY - 30_000)
            self.assertEqual(device['chargedCapacityUpperMs'], 2*DAY - MIN)
        self.assertEqual(result['types']['A']['chargedCapacityUpperMs'], 4*DAY - 2*MIN)
        self.assertEqual(result['types']['A']['chargedRoundingLossMs'], MIN)

    def test_clips_and_unions_fixed_wip_downtime_pm_and_borrow(self):
        self.data['wip'] = [dict(lotId=LOT, eqp='CP-A', step='CP1',
                                 start='2026-08-31 23:00:00', end='2026-09-01 02:00:00')]
        self.data['downtime'] = [dict(eqp='CP-A', start='2026-09-01 01:00:00', end='2026-09-01 03:00:00')]
        self.data['pm'] = [dict(eqp='CP-A', early=START, due=START, over=START,
                                start='2026-09-01 06:00:00', hours=1)]
        self.data['borrow'] = [dict(eqp='CP-A', date=START, start='2026-09-01 09:00:00', hours=2, executed=True)]
        result = grid_device_capacity_certificate(self.data)
        device = result['devices']['CP-A']
        self.assertEqual({entry['kind'] for entry in device['fixedBlockers']}, {'wip','downtime','pm','borrow'})
        self.assertEqual(device['fixedUnionMs'], 6*HOUR)
        self.assertEqual(device['minimumMovablePmMs'], 0)
        self.assertEqual(device['minimumMovableBorrowMs'], 0)
        self.assertEqual(device['capacityUpperMs'], 2*DAY - 6*HOUR - 30_000)

    def test_movable_reservations_use_original_windows_and_avoid_overcharging_the_tail(self):
        self.add_device('CP-A2', 'RUN')
        day = '2026-09-02'
        self.data['pm'] = [dict(eqp='CP-A', early=day, due=day, over=day, hours=10)]
        self.data['borrow'] = [dict(eqp='CP-A2', date=day, hours=12)]
        result = grid_device_capacity_certificate(self.data)
        first, other = (result['devices'][machine] for machine in ('CP-A','CP-A2'))
        pm, = first['movableAppointments']
        borrow, = other['movableAppointments']
        self.assertEqual(pm['latestStartMs'], parse_date(day) + 14*HOUR)
        self.assertEqual(first['minimumMovablePmMs'], 10*HOUR - 30_000)
        self.assertEqual(first['capacityUpperMs'], 2*DAY - 10*HOUR)
        self.assertEqual(borrow['latestStartMs'], parse_date(day) + 15*HOUR)
        self.assertEqual(other['minimumMovableBorrowMs'], 9*HOUR - 30_000)
        self.assertEqual(other['capacityUpperMs'], 2*DAY - 9*HOUR)

    def test_fixed_wip_source_routes_can_refine_the_source_grid_without_becoming_charged_work(self):
        self.data['flows']['WIP-P'] = [['CP1', 'R', 0.5]]
        self.data['lots'].append(['WIP-LOT', 'WIP-P', 'A', 1, START, 'W1', START, START, 1])
        self.data['wip'] = [dict(lotId='WIP-LOT', eqp='CP-A', step='CP1',
                                 start='2026-08-31 23:00:00', end='2026-09-01 02:00:00')]
        result = grid_device_capacity_certificate(self.data)
        self.assertEqual(result['chargedWork']['cpOperationCount'], 1)
        self.assertEqual(result['chargedWork']['cpProcessingQuantumMs'], 80*MIN)
        self.assertEqual(result['chargedWorkQuantumMs'], MIN)
        self.assertEqual(result['sourceTimeQuantumMs'], 30_000)


if __name__ == '__main__':
    unittest.main()
