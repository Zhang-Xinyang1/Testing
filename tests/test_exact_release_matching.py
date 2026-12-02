"""Verify monthly-trajectory-first release matching against enumeration."""

from fractions import Fraction
from itertools import permutations
from pathlib import Path
from random import Random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_lot_symmetry import canonical_lot_hint, first_resource_time
from exact_release_matching import match_release_labels, priority_release_classes


def _score(order, target_ready, donor_times, month_start, month_end):
    source = sorted(donor_times, key=lambda key: (donor_times[key][0], key))
    monthly = 0
    total = Fraction(0)
    for origin, target in zip(source, order):
        start, end = donor_times[origin]
        delay = max(0, Fraction(target_ready[target]) - Fraction(start))
        monthly += bool(delay and end is not None and month_start <= end < month_end)
        total += delay
    return monthly, total


class ReleaseMatchingTest(unittest.TestCase):
    def test_preserves_monthly_route_where_ready_order_disturbs_it(self):
        cutoff = 20
        together = ('A', 'B')
        hint = dict(start=0, monthEnd=cutoff, lots=[
            dict(key='A', id='Late', complete=cutoff,
                 routeTasks=[dict(step='CP1', start=3.25, blockStart=0.25, lotKey='A')]),
            dict(key='B', id='Monthly', complete=10,
                 routeTasks=[dict(step='CP1', start=4.5, blockStart=1.5, lotKey='B')]),
            dict(key='C', id='Other group', complete=12, routeTasks=[dict(step='BAKE', start=6, lotKey='C')]),
        ])
        target_ready = dict(A=3.25, B=0, C=0)
        by_ready = tuple(sorted(together, key=target_ready.__getitem__))
        ordered = priority_release_classes(hint, (together,), target_ready)
        self.assertEqual(ordered, (together,))
        ordinary = canonical_lot_hint(hint, (by_ready,))
        protected = canonical_lot_hint(hint, ordered)
        self.assertLess(first_resource_time(ordinary['lots'][0]), target_ready['A'])
        self.assertEqual(ordinary['lots'][0]['complete'], 10)
        self.assertGreaterEqual(first_resource_time(protected['lots'][1]), target_ready['B'])
        self.assertEqual(protected['lots'][1]['complete'], 10)
        self.assertEqual(protected['lots'][2], hint['lots'][2])

    def test_matches_two_level_optimum_against_exhaustive_permutations(self):
        rng = Random(2103)
        for _ in range(100):
            labels = tuple('ABCDE'[:rng.randint(1, 5)])
            target_ready = {key: rng.randint(-3, 12) / 8 for key in labels}
            donor_times = {key: (rng.randint(-3, 12) / 8, rng.choice([-1, 1, 2, 4, None])) for key in labels}
            with self.subTest(target_ready=target_ready, donor_times=donor_times):
                result = match_release_labels(target_ready, donor_times, 2, month_start=0)
                self.assertCountEqual(result, labels)
                expected = min(_score(p, target_ready, donor_times, 0, 2) for p in permutations(labels))
                self.assertEqual(_score(result, target_ready, donor_times, 0, 2), expected)
                self.assertEqual(result, match_release_labels(dict(reversed(list(target_ready.items()))),
                                                             donor_times, 2, month_start=0))

    def test_rejects_label_mismatch_and_leaves_incomplete_donor_class_untouched(self):
        with self.assertRaisesRegex(ValueError, 'labels must be identical'):
            match_release_labels({'A': 0}, {'B': (0, 1)}, 2)
        hint = dict(start=0, monthEnd=2, lots=[dict(key='A', routeTasks=[]), dict(key='B', routeTasks=[])])
        classes = (('B', 'A'),)
        self.assertEqual(priority_release_classes(hint, classes, {'A': 0, 'B': 0}), classes)
        with self.assertRaisesRegex(ValueError, 'disjoint'):
            priority_release_classes(hint, classes + (('B', 'C'),), {'A': 0, 'B': 0, 'C': 0})


if __name__ == '__main__':
    unittest.main()
