"""Check row-identity permutations and the resulting exact objective."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_lot_symmetry import add_lot_ordering, canonical_lot_hint, equivalent_lot_classes, template_release_classes
from input_rules import row_key
from test_exact_scheduler import DATE, START, data_for, ortools
from scheduler import parse_date


class LotClassTest(unittest.TestCase):
    def test_groups_only_equivalent_unbound_resource_routes(self):
        def lot(index, **differences):
            base = dict(key=row_key(index), id=f'P-{index}', prod='P', platform='A', wafer=2,
                        release=START, ready=parse_date(START), week='W1', weeklyDue=DATE, monthlyDue=DATE,
                        priority=1, allowedTypes=['A'], ops=[['QTIME1', '7', 7], ['CP1', 'R', 5]])
            return base | differences

        data = {'wip': [{'lotKey': row_key(6)}], 'constraints': [{'lotId': 'P-7'}],
                'importDiagnostics': {'excludedLots': [{'lotKey': row_key(8)}]},
                'futureIdentityRequirements': {row_key(9): 'observation'}}
        rows = [lot(0), lot(1, release='2026-08-31T16:00:00Z'), lot(2, wafer=3),
                lot(3, release='2026-09-01T00:00:00.000001+08:00'), lot(4, priority=2),
                lot(5, weeklyDue='2026-09-02'), lot(6), lot(7), lot(8), lot(9),
                lot(10, allowedTypes=['A', 'B']), lot(11, ops=[['CP1', 'S', 5]]),
                lot(12, ops=[['QTIME1', '7', 7]])]
        self.assertEqual(equivalent_lot_classes({'data': data, 'lots': rows}), ((row_key(0), row_key(1)),))

    def test_template_pairs_physical_route_order_with_target_ready_order(self):
        first, second = row_key(0), row_key(1)
        later = '2026-09-01 10:00:00'
        base = dict(prod='P', platform='A', wafer=2, week='W1', weeklyDue=DATE, monthlyDue=DATE,
                    priority=1, allowedTypes=['A'], ops=[['BAKE', '210C24H', 24]])
        early = dict(base, key=second, id='B', release=START, ready=parse_date(START))
        late = dict(base, key=first, id='A', release=later, ready=parse_date(later))
        ctx = {'data': {}, 'lots': [late, early]}
        self.assertEqual(equivalent_lot_classes(ctx), ())
        classes = template_release_classes(ctx)
        self.assertEqual(classes, ((second, first),))
        hint = {'lots': [dict(late, routeTasks=[{'step': 'BAKE', 'start': 50}]),
                         dict(early, routeTasks=[{'step': 'BAKE', 'start': 70}])]}
        result = canonical_lot_hint(hint, classes)
        self.assertEqual([row['routeTasks'][0]['start'] for row in result['lots']], [70, 50])

    def test_relabels_cp_bake_and_borrow_links_and_preserves_static_identities(self):
        a, b, wip = (row_key(index) for index in range(3))
        cp_a = dict(step='CP1', lotKey=a, lotId='A', start=40, blockStart=30, opIndex=1)
        cp_b = dict(step='CP1', lotKey=b, lotId='B', start=50, blockStart=20, opIndex=1)
        lot_a = dict(key=a, id='A', release=START,
                     routeTasks=[{'step': 'QTIME1', 'start': 4}, cp_a, {'step': 'BAKE', 'start': 72}])
        lot_b = dict(key=b, id='B', release='2026-08-31T16:00:00Z',
                     routeTasks=[{'step': 'QTIME1', 'start': 4}, cp_b, {'step': 'BAKE', 'start': 78}])
        witness = dict(lotKey=b, lotId='B', opIndex=1, evidenceSource='scheduled-cp')
        fixed = dict(lotKey=wip, lotId='F', opIndex=0, evidenceSource='fixed-wip')
        batch = dict(id='BATCH-B', lots=[lot_b])
        hint = dict(lots=[lot_a, lot_b], cpTasks=[cp_b, cp_a], batches=[batch],
                    chambers=[dict(batches=[batch])], machines=[dict(tasks=[cp_b])],
                    cards=[dict(tasks=[cp_b])], borrows=[dict(grace=witness), dict(grace=fixed)],
                    data={'namedOriginalRow': {'lotKey': b, 'lotId': 'B'}}, wip=[fixed])
        preserved = deepcopy(hint)
        canonical = canonical_lot_hint(hint, ((a, b),))
        self.assertEqual(hint, preserved)
        self.assertEqual([lot['key'] for lot in canonical['lots']], [a, b])
        self.assertEqual([lot['release'] for lot in canonical['lots']], [START, lot_b['release']])
        self.assertEqual([(task['lotKey'], task['lotId'], task['blockStart']) for task in canonical['cpTasks']],
                         [(a, 'A', 20), (b, 'B', 30)])
        self.assertEqual(canonical['batches'][0]['lots'][0]['key'], a)
        self.assertIs(canonical['batches'][0], canonical['chambers'][0]['batches'][0])
        self.assertIs(canonical['machines'][0]['tasks'][0], canonical['cpTasks'][0])
        self.assertIs(canonical['cards'][0]['tasks'][0], canonical['cpTasks'][0])
        self.assertEqual((canonical['borrows'][0]['grace']['lotKey'], canonical['borrows'][0]['grace']['lotId']),
                         (a, 'A'))
        self.assertIs(canonical['borrows'][1]['grace'], fixed)
        self.assertIs(canonical['data'], hint['data'])


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class LotOrderingTest(unittest.TestCase):
    def test_full_solver_preserves_all_five_objectives_and_the_first_resource_order(self):
        from diagnostics import inspect_run
        import exact_scheduler as exact

        route = [['QTIME1', '7', 7], ['CP1', 'S', 5], ['BAKE', '210C24H', 24], ['CP2', 'R', 3]]
        data = data_for({'P': route}, [('P-1', 2, START), ('P-2', 2, START), ('P-3', 2, START)], wip=[])
        data['mps'] = [{'ppn': 'P', 'platform': 'A', 'mps': 6}]
        for row in data['lots']:
            row[1] = 'P'
        construct = exact._route_operations

        def reverse_first(model, ctx, *args, **kwargs):
            routes, monthly = construct(model, ctx, *args, **kwargs)
            self.assertEqual(equivalent_lot_classes(ctx), (tuple(row_key(index) for index in range(3)),))
            model.add(routes[row_key(2)][1].block_start < routes[row_key(1)][1].block_start)
            model.add(routes[row_key(1)][1].block_start < routes[row_key(0)][1].block_start)
            return routes, monthly

        def ordered_first(model, ctx, *args, **kwargs):
            routes, monthly = construct(model, ctx, *args, **kwargs)
            self.assertEqual(add_lot_ordering(model, routes, equivalent_lot_classes(ctx)), 2)
            return routes, monthly

        baseline = exact.solve_exact(data, wall_seconds=8)
        with patch.object(exact, '_route_operations', side_effect=reverse_first):
            reversed_rows = exact.solve_exact(data, wall_seconds=8)
        canonical = canonical_lot_hint(reversed_rows['schedule'], (tuple(row_key(index) for index in range(3)),))
        with patch.object(exact, '_route_operations', side_effect=ordered_first):
            ordered = exact.solve_exact(data, wall_seconds=8, hint=canonical)

        self.assertTrue(all(result['optimal'] for result in (baseline, reversed_rows, ordered)))
        self.assertEqual(baseline['rank'], reversed_rows['rank'])
        self.assertEqual(baseline['rank'], ordered['rank'])
        for schedule in (canonical, ordered['schedule']):
            findings, wafers = inspect_run({'input': data, 'result': schedule})
            self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
            self.assertEqual(wafers, ordered['rank'][0])
            starts = [row['routeTasks'][1]['blockStart'] for row in schedule['lots']]
            self.assertEqual(starts, sorted(starts))


if __name__ == '__main__':
    unittest.main()
