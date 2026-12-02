"""Small enumerations and production replay for segmented recipe bounds."""

from itertools import product
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_segmented_change_bound import _segment, segmented_changeover_bound
from scheduler import DAY, parse_date


class SegmentedChangeoverTest(unittest.TestCase):
    def test_every_short_known_or_unknown_trajectory_has_enough_changes(self):
        recipes = (None, 'A', 'B', 'C')
        for entry in recipes:
            for length in range(6):
                for word in product(recipes, repeat=length):
                    transitions = sum(1 for left, right in zip((entry, *word), word) if left and right and left != right)
                    self.assertLessEqual(_segment(entry, word)['lowerBound'], transitions, (entry, word))
        self.assertEqual(_segment('A', ['B', 'C', 'A'])['lowerBound'], 3)
        self.assertEqual(_segment('A', ['B', None, 'C'])['lowerBound'], 1)
        self.assertEqual(_segment(None, ['B', 'B', 'C'])['lowerBound'], 1)

    def test_replays_strict_buckets_and_carries_state_across_empty_windows(self):
        origin = parse_date('2026-09-01')

        def production(offset, recipe, category='recipe-only', card='K'):
            return dict(start=origin + offset, recipe=recipe, card=card, setupCategory=category, setup=0)

        fixed = dict(start='2026-08-31 23:00:00', end='2026-09-01 00:00:00', recipe='A', card='K')
        machine = dict(id='M', initialRecipe='X', initialCard='K', wip=[fixed],
                       tasks=[production(1, 'B'), production(DAY, 'A'), production(2 * DAY, 'B'),
                              production(3 * DAY-1, 'A'), production(6 * DAY, 'C'),
                              production(6 * DAY+1, 'C', 'card-only', 'L'), production(8 * DAY, 'D')])
        report = segmented_changeover_bound({'start': origin, 'monthEnd': origin + 8 * DAY, 'machines': [machine],
                                             'metrics': {'changeovers': 6}}, period_days=3)
        rows = report['segments']
        self.assertEqual(report['anchoredMachines'], 1)
        self.assertEqual([row['actualChanges'] for row in rows], [4, 0, 2])
        self.assertEqual([row['lowerBound'] for row in rows], [2, 0, 1])
        self.assertEqual([row['scoredKnownRecipeChanges'] for row in rows], [4, 0, 1])
        self.assertEqual([row['machines'][0]['entryRecipe'] for row in rows], ['A', 'A', 'A'])
        self.assertEqual(rows[-1]['end'], origin + 8 * DAY)


if __name__ == '__main__':
    unittest.main()
