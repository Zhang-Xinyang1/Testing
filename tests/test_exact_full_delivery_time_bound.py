"""Independent integer deadline certificate regressions."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_full_delivery_time_bound import full_delivery_time_bound, integer_timestamp
from scheduler import HOUR
from test_exact_scheduler import START, data_for


class FullDeliveryTimeBoundTest(unittest.TestCase):
    def test_forced_region_counts_each_novel_recipe_and_shared_card_family(self):
        data = data_for({'A': [['CP1', 'S', 120]], 'B': [['CP1', 'T', 120]],
                         'F': [['CP1', 'S', 120]], 'W': [['CP1', 'R', 1]]},
                        [(name, 1, START) for name in ('A', 'B', 'F', 'W')])
        data['eqp'].append(dict(id='CP-B', type='B', status='RUN', recipe='S', card='C2'))
        data['lots'][2][2] = 'A;B'
        data['recipes'].append(dict(recipe='T', cards=['C2']))
        data['cardSetupMinutes'] = {}
        data['wip'] = [dict(lotId='W', eqp='CP-A', step='CP1', recipe='R', card='C1',
                            start='2026-08-31 23:00:00', end='2026-09-01 01:00:00')]
        cutoff = integer_timestamp(START) + 10*HOUR
        result = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff)
        self.assertEqual(result['requiredMonthlyWafers'], 3)
        self.assertEqual(result['requiredPureProcessingMs'], 4*HOUR)
        self.assertEqual(result['forcedRecipeIntroductions'], 2)
        self.assertEqual(result['forcedCardComponents'], 1)
        self.assertEqual((result['mandatoryWorkMs'], result['capacity']['capacityUpperMs']), (10*HOUR, 9*HOUR))
        self.assertEqual(result['lowerBounds'], {'lastLot': {'strictlyAfterMs': cutoff},
                                                'occupiedThrough': {'strictlyAfterMs': cutoff}})

        unknown = deepcopy(data)
        unknown['wip'][0]['cardInferred'] = True
        weaker = full_delivery_time_bound(unknown, types=['A'], cutoff_ms=cutoff)
        self.assertEqual(weaker['forcedRecipeIntroductions'], 2)
        self.assertEqual(weaker['forcedCardComponents'], 0)
        self.assertEqual(weaker['lowerBounds'], {})

        data['recipes'][0]['cards'].append('C2')
        old = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff)
        refined = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff, typed_card_cover=True)
        self.assertEqual(old['status'], 'INCONCLUSIVE')
        self.assertEqual(refined['status'], 'CUTOFF_EXCLUDED')
        self.assertEqual(refined['legacyCardMountingMs'], 0)
        self.assertEqual(refined['typedCardMountingMs'], {'A': 2*HOUR})

    def test_prefix_capacity_counts_fixed_union_and_admits_broader_grace(self):
        data = data_for({'A': [['CP1', 'R', 60]]}, [('A', 1, START)], wip=[],
                        downtime=[{'eqp': 'CP-A', 'start': START, 'end': '2026-09-01 02:00:00'},
                                  {'eqp': 'CP-A', 'start': '2026-09-01 01:00:00', 'end': '2026-09-01 03:00:00'}],
                        borrow=[{'eqp': 'CP-A', 'date': '2026-09-01', 'hours': 3},
                                {'eqp': 'CP-A', 'start': '2026-09-01 07:00:00', 'executed': True, 'hours': 1}])
        cutoff = integer_timestamp('2026-09-01 17:00:00')
        ordinary = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff)
        grace = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff, options={'borrowTwoWaferGrace': True})
        nominal = full_delivery_time_bound(data, types=['A'], cutoff_ms=cutoff, grace_window='source-nominal',
                                           options={'borrowTwoWaferGrace': True})
        self.assertEqual(ordinary['capacity']['fixedUnionMs'], 4*HOUR)
        self.assertEqual(ordinary['capacity']['minimumAcceptedBorrowMs'], 2*HOUR)
        self.assertEqual(grace['capacity']['minimumAcceptedBorrowSourceNominalMs'], 2*HOUR)
        self.assertEqual(grace['capacity']['minimumAcceptedBorrowMs'], 0)
        self.assertEqual(grace['capacity']['capacityUpperMs'], 13*HOUR)
        self.assertEqual((grace['usedCapacityUpperMs'], nominal['usedCapacityUpperMs']), (13*HOUR, 11*HOUR))
        self.assertEqual(grace['lowerBounds'], {})


if __name__ == '__main__':
    unittest.main()
