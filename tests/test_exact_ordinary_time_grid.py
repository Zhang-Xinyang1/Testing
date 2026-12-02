"""Check source clock and ordinary-window certificates without starting a solver."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_ordinary_time_grid import ordinary_time_grid_certificate
from scheduler import DAY, HOUR, MIN, input_fingerprint, parse_date


START = '2026-09-01'
LOT = 'LOT-A'


def source():
    return dict(
        meta=dict(start=START, days=2),
        lots=[[LOT, 'P', 'A', 2, '2026-08-31T16:00:30Z', 'W1', START, START, 1]],
        flows={'P': [['CP1', 'R', 40], ['BAKE', '210C24H', 1], ['QTIME1', '7', 0]]},
        eqp=[dict(id='CP-A', type='A', status='RUN', recipe='R', card='C1'),
             dict(id='OVEN-1', type='OVEN', status='RUN')],
        recipes=[dict(recipe='R', cards=['C1'])],
        cardSetupMinutes={'C1': 15},
        pm=[dict(eqp='OVEN-1', early=START, due=START, over=START, hours=1.5)],
        borrow=[dict(eqp='CP-A', date=START, hours=2.3)],
        wip=[],
    )


class OrdinaryTimeGridTest(unittest.TestCase):
    def test_replays_calendar_and_keeps_the_source_and_production_units(self):
        data = source()
        certificate = ordinary_time_grid_certificate(data)
        self.assertEqual(certificate, ordinary_time_grid_certificate(data))
        self.assertEqual(certificate['inputSha256'], input_fingerprint(data))
        origin = parse_date(START)
        self.assertEqual(certificate['originMs'], origin)
        self.assertEqual(certificate['monthEndMs'], origin + 2 * DAY)
        self.assertEqual(certificate['quantumMs'], 30_000)
        by_category = certificate['constantCategories']
        self.assertEqual(by_category['cpPerWafer']['quantumMs'], 40 * MIN)
        self.assertEqual(by_category['cpProcessing']['quantumMs'], 80 * MIN)
        self.assertEqual(by_category['qtime']['quantumMs'], 7 * MIN)
        self.assertEqual(by_category['bake']['quantumMs'], 2 * HOUR)
        self.assertEqual(by_category['cardPreparation']['quantumMs'], 15 * MIN)
        self.assertEqual(by_category['recipePreparation']['quantumMs'], 2 * HOUR)

        calendar = certificate['appointments']
        borrow, = calendar['borrows']
        pm, = calendar['maintenance']
        self.assertEqual((borrow['ordinaryMinMs'], borrow['ordinaryMaxMs']), (origin + 8 * HOUR, origin + 15 * HOUR))
        self.assertEqual(borrow['nominalEndMs'] - borrow['nominalStartMs'], 8_280_000)
        self.assertEqual(pm['endMs'] - pm['startMs'], 5_400_000)
        self.assertEqual(calendar['maxGraceDelayMs'], 80 * MIN)
        self.assertEqual(calendar['minimumOrdinarySlackMs'], 340 * MIN)

    def test_wip_downtime_and_pure_source_stamps_refine_the_grid(self):
        data = source()
        data['wip'] = [dict(lotId=LOT, eqp='CP-A', step='CP1',
                            start='2026-09-01T02:00:00.500+08:00', end='2026-09-01T04:00:00+08:00',
                            pureStart='2026-09-01T02:40:00+08:00', pureEnd='2026-09-01T04:00:00+08:00',
                            timePerWafer=40)]
        data['downtime'] = [dict(eqp='CP-A', start='2026-09-01 05:00:01', end='2026-09-01 06:00:00')]
        certificate = ordinary_time_grid_certificate(data)
        self.assertEqual(certificate['quantumMs'], 500)
        self.assertEqual(certificate['constantCategories']['wip']['count'], 5)
        self.assertEqual(certificate['constantCategories']['downtime']['count'], 2)

    def test_capped_window_includes_an_exact_right_endpoint(self):
        data = source()
        data['wip'] = [dict(lotId=LOT, eqp='CP-A', step='CP1',
                            start='2026-09-01 08:00:00', end='2026-09-01 13:40:00')]
        calendar = ordinary_time_grid_certificate(data)['appointments']
        self.assertEqual(calendar['minimumOrdinarySlackMs'], 0)
        data['wip'][0]['end'] = '2026-09-01 13:40:01'
        with self.assertRaisesRegex(ValueError, 'outside its ordinary window'):
            ordinary_time_grid_certificate(data)

    def test_executed_fixed_appointment_has_no_optional_delay(self):
        data = source()
        data['borrow'][0].update(start='2026-09-01 14:15:00', executed=True)
        borrow, = ordinary_time_grid_certificate(data)['appointments']['borrows']
        self.assertEqual(borrow['ordinaryMinMs'], borrow['ordinaryMaxMs'])
        self.assertEqual(borrow['nominalStartMs'], borrow['conservativeGraceMaxMs'])
        data['borrow'][0]['executed'] = False
        with self.assertRaisesRegex(ValueError, 'outside its ordinary window'):
            ordinary_time_grid_certificate(data)

    def test_rejects_cancelled_borrow_and_unsupported_operation(self):
        data = source()
        data['eqp'][0]['status'] = 'DOWN'
        with self.assertRaisesRegex(ValueError, 'accepted ordinary'):
            ordinary_time_grid_certificate(data)
        data = source()
        data['flows']['P'][0][0] = 'CP5'
        with self.assertRaisesRegex(ValueError, 'Unsupported route operation'):
            ordinary_time_grid_certificate(data)

    def test_does_not_round_fractional_source_units_or_accept_infinite_hours(self):
        data = source()
        data['lots'][0][4] = '2026-08-31T16:00:00.000001Z'
        with self.assertRaisesRegex(ValueError, 'sub-millisecond source precision'):
            ordinary_time_grid_certificate(data)
        data = source()
        data['borrow'][0]['hours'] = 0.00000001
        with self.assertRaisesRegex(ValueError, 'exactly representable in milliseconds'):
            ordinary_time_grid_certificate(data)
        data['borrow'][0]['hours'] = float('inf')
        with self.assertRaisesRegex(ValueError, 'finite numeric duration'):
            ordinary_time_grid_certificate(data)


if __name__ == '__main__':
    unittest.main()
