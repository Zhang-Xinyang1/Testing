from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class CommonReleasesTests(unittest.TestCase):
    def test_release_ranks_preserve_target_business_rules_through_round_trip(self):
        from exact_common_releases import common_releases, release_template
        from exact_graph_retiming import render_release_order
        from exact_scheduler import solve_exact
        from scheduler import parse_date

        early, late, last = '2026-09-01 02:00:00', '2026-09-01 03:00:00', '2026-09-01 04:00:00'
        base = data_for({'A': [['CP1', 'R', 60]]}, [('A', 1, START), ('A', 1, late)], wip=[])
        base['lots'][1][0] = 'second'
        other = deepcopy(base)
        other['lots'][0][4], other['lots'][1][4] = last, early
        common = common_releases({'base': (base, {'seed': 1}), 'other': (other, {'seed': 2})}, 'base')
        self.assertEqual([row[4] for row in common.data['lots']], [early, last])
        self.assertEqual(common.later_positions, {'base': 2, 'other': 0})
        self.assertEqual(common.delay_seconds, {'base': 10800.0, 'other': 0.0})
        source = solve_exact(base, wall_seconds=5)['schedule']
        template = release_template(source, common.data, common.classes)
        replay = render_release_order(common.data, template)
        for lot in replay['lots']:
            self.assertGreaterEqual(lot['routeTasks'][0]['blockStart'], parse_date(lot['release']))
        transported = release_template(replay, other, common.target_classes['other'], donor_classes=common.classes)
        result = render_release_order(other, transported)
        self.assertEqual([row['release'] for row in sorted(result['lots'], key=lambda row: row['key'])], [last, early])
        self.assertEqual(result['metrics']['unscheduledLots'], 0)
        self.assertNotEqual(result['changeovers']['inputSha256'], replay['changeovers']['inputSha256'])

    def test_identity_bound_lots_keep_the_original_row_release_alignment(self):
        from exact_common_releases import common_releases

        late = '2026-09-01 03:00:00'
        base = data_for({'A': [['CP1', 'R', 60]]}, [('A', 1, START), ('A', 1, late)], wip=[])
        other = deepcopy(base)
        other['lots'][0][4], other['lots'][1][4] = late, START
        options = {'lotKey': 'LOT-000001'}
        common = common_releases({'base': (base, options), 'other': (other, options)}, 'base')
        self.assertEqual(common.classes, (('LOT-000001',), ('LOT-000002',)))
        self.assertEqual([row[4] for row in common.data['lots']], [late, late])
