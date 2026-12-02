import unittest

from test_exact_scheduler import MIN
from exact_lot_slot_exchange import exchange_route_slots


class ExactLotSlotExchangeTests(unittest.TestCase):
    def test_amount_and_release_stay_with_the_original_lot(self):
        def lot(key, wafers, release, start, machine):
            task = dict(kind='cp', lotKey=key, lotId=key, step='CP1', recipe='R', wafer=wafers, week='W1',
                        timePerWafer=5, duration=5 * MIN * wafers, start=start,
                        end=start + 5 * MIN * wafers, machine=machine)
            return dict(key=key, id=key, prod='P', platform='CP-A', wafer=wafers, release=release,
                        week='W1', routeTasks=[task], complete=task['end'])

        rows = [lot('BIG', 25, '2026-09-01', 150 * MIN, 'M2'), lot('SMALL', 5, '2026-09-02', 50 * MIN, 'M1')]
        data = dict(lots=rows, cpTasks=[row['routeTasks'][0] for row in rows], batches=[])
        exchanged = exchange_route_slots(data, 'BIG', 'SMALL')
        big, small = exchanged['lots']
        self.assertEqual((big['wafer'], big['release'], big['routeTasks'][0]['machine']), (25, '2026-09-01', 'M1'))
        self.assertEqual((small['wafer'], small['release'], small['routeTasks'][0]['machine']), (5, '2026-09-02', 'M2'))
        self.assertEqual(big['complete'], 175 * MIN)
        self.assertEqual(small['complete'], 175 * MIN)
        self.assertEqual(rows[0]['routeTasks'][0]['machine'], 'M2')
