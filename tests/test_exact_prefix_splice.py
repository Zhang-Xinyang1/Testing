"""Small structural and solver tests for target-prefix/donor-suffix replay."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_prefix_splice import build_prefix_splice, check_fixed_splice_prefix
from exact_release_transfer import compare_release_inputs
from input_rules import row_key
from scheduler import parse_date
from test_exact_scheduler import START, data_for, ortools


def _artificial(routes, bake_begin):
    lots, batches = [], {}
    for key, (block, start, end, machine, batch_id) in enumerate(routes):
        lot_key = row_key(key)
        cp = dict(step='CP1', recipe='R', opIndex=0, lotKey=lot_key, lotId=f'L-{key}',
                  machine=machine, card='C', blockStart=block, start=start, end=end)
        start, release, resource_end = bake_begin[batch_id]
        bake = dict(step='BAKE', recipe='210C24H', opIndex=1, batchId=batch_id, chamber='O-1',
                    start=start, processStart=start+1, end=release, resourceEnd=resource_end)
        lot = dict(key=lot_key, id=f'L-{key}', wafer=1, week='W', platform='A', routeTasks=[cp, bake])
        lots.append(lot)
        batch = batches.setdefault(batch_id, dict(id=batch_id, recipe='210C24H', chamber='O-1', lots=[],
                                                   start=start, processStart=start+1, release=release, end=resource_end))
        batch['lots'].append(lot)
    return dict(lots=lots, batches=list(batches.values()), machines=[{'id': 'M'}, {'id': 'N'}], chambers=[{'id': 'O-1'}],
                start=0, monthEnd=100, changeovers={'inputSha256': 'synthetic'}, wip=[])


class SpliceStructureTest(unittest.TestCase):
    def test_align_progress_shrink_donor_batch_and_keep_uncut_target_occupancy(self):
        a, b, c = (row_key(i) for i in range(3))
        target = _artificial([(0, 0, 1, 'M', 'SPLICE-00001'), (11, 11, 13, 'M', 'B-T'),
                              (5, 12, 13, 'N', 'B-T')], {'SPLICE-00001': (2, 25, 30), 'B-T': (31, 58, 60)})
        donor = _artificial([(12, 12, 13, 'M', 'B-D'), (0, 0, 1, 'M', 'B-D'),
                             (7, 8, 9, 'N', 'B-D')], {'B-D': (16, 42, 44)})
        saved = deepcopy((donor, target))
        template, fixed, report = build_prefix_splice(donor, target, ((a, b),), 10)
        self.assertEqual((donor, target), saved)
        self.assertEqual(fixed, ((a, 0), (a, 1), (c, 0)))
        self.assertEqual((report['rawPrefixSymmetricDifference'], report['alignedPrefixSymmetricDifference']), (3, 1))
        self.assertEqual((report['prefixCpCrossingCutoff'], report['prefixBakeCrossingCutoff']), (1, 1))
        self.assertEqual(report['prefixOccupiedThrough'], 30)
        self.assertEqual(report['shrunkDonorBatches'], 1)
        prefix, suffix = template['batches']
        self.assertEqual((prefix['id'], prefix['start'], prefix['release'], prefix['end']), ('SPLICE-00001', 2, 25, 30))
        self.assertEqual([lot['key'] for lot in prefix['lots']], [a])
        self.assertEqual((suffix['id'], suffix['start'], suffix['end']), ('SPLICE-00002', 34, 62))
        self.assertEqual({lot['key'] for lot in suffix['lots']}, {b, c})
        self.assertEqual(template['lots'][1]['routeTasks'][0]['blockStart'], 30)
        self.assertEqual(template['lots'][1]['routeTasks'][0]['lotKey'], b)
        check_fixed_splice_prefix(target, template, fixed, cutoff=10)
        template['lots'][1]['routeTasks'][0]['blockStart'] = 9
        with self.assertRaisesRegex(ValueError, 'strict cutoff'):
            check_fixed_splice_prefix(target, template, fixed, cutoff=10)
        template['lots'][1]['routeTasks'][0]['blockStart'] = 30
        template['lots'][0]['routeTasks'][1]['resourceEnd'] -= 1
        with self.assertRaisesRegex(ValueError, 'moved a fixed prefix'):
            check_fixed_splice_prefix(target, template, fixed)

    def test_no_target_prefix_at_first_release(self):
        merged = _artificial([(2, 2, 3, 'M', 'B')], {'B': (6, 32, 34)})
        _, fixed, report = build_prefix_splice(merged, merged, (), 2)
        self.assertEqual(fixed, ())
        self.assertEqual(report['prefixOccupiedThrough'], 2)
        self.assertEqual(report['donorShiftMs'], 0)


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class SpliceRetimeTest(unittest.TestCase):
    def test_exact_retime_rechecks_active_calendar_and_fixed_batch(self):
        from diagnostics import inspect_run
        from exact_lot_symmetry import template_release_classes
        from exact_scheduler import _load_lots, _production_calendar, solve_exact

        later = '2026-09-02 00:00:00'
        target_data = data_for({'P': [['CP1', 'R', 15], ['BAKE', '210C24H', 24]]},
                               [('P-1', 1, START), ('P-2', 1, START), ('P-3', 1, later)], wip=[],
                               borrow=[dict(eqp='CP-A', date='2026-09-02', start=later, hours=2)])
        target_data['mps'] = [{'ppn': 'P', 'platform': 'A', 'mps': 3}]
        for lot in target_data['lots']:
            lot[1] = 'P'
        donor_data = deepcopy(target_data)
        donor_data['lots'][1][4], donor_data['lots'][2][4] = later, START
        self.assertEqual(compare_release_inputs(donor_data, target_data, {}, {}).report()['relation'], 'incomparable')
        donor = solve_exact(donor_data, wall_seconds=8)['schedule']
        target = solve_exact(target_data, wall_seconds=8)['schedule']
        ctx = _production_calendar(target_data, {})
        _load_lots(ctx)
        template, fixed, report = build_prefix_splice(donor, target, template_release_classes(ctx), parse_date(later))
        self.assertEqual(report['prefixBakeCrossingCutoff'], 1)
        result = solve_exact(target_data, wall_seconds=8, hint=target, mode='fixed-order-calendar',
                             resource_order_template=template, fixed_template_operations=fixed,
                             template_suffix_start_floor=parse_date(later))
        self.assertTrue(result['optimal'], result['stages'])
        self.assertEqual(result['fixedTemplateOperations'], 4)
        check_fixed_splice_prefix(target, result['schedule'], fixed, cutoff=parse_date(later))
        findings, wafers = inspect_run({'input': target_data, 'result': result['schedule']})
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
        self.assertEqual(wafers, 2)


if __name__ == '__main__':
    unittest.main()
