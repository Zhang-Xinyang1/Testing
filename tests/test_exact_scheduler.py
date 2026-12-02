"""Small independent enumerations for the offline CP-SAT scheduler."""

from itertools import permutations
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

try:
    import ortools
except ImportError:
    ortools = None

if ortools is not None:
    from diagnostics import inspect_run
    from exact_scheduler import OBJECTIVES, solve_exact

from scheduler import HOUR, MIN, parse_date


START = '2026-09-01 00:00:00'
DATE = '2026-09-01'


def data_for(flows, lots, **resources):
    return dict(
        meta=dict(start=START, days=2),
        flows=flows, lots=[[name, name, 'A', count, released, 'W1', DATE, DATE, 1]
                           for name, count, released in lots],
        mps=[dict(ppn=name, platform='A', mps=count) for name, count, _ in lots],
        eqp=[dict(id='CP-A', type='A', status='RUN', recipe='R', card='C1')],
        recipes=[dict(recipe='R', cards=['C1']), dict(recipe='S', cards=['C2'])],
        bakeResources=dict(ids=['O'], chambers=1),
        cardSetupMinutes=dict(C1=10, C2=30),
        **resources)


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactSchedulerTest(unittest.TestCase):
    def test_monthly_changeover_cap_checks_feasibility_at_full_delivery(self):
        data = data_for({'A': [['CP1', 'R', 30]], 'B': [['CP1', 'S', 30]]},
                        [('A', 1, START), ('B', 1, START)])
        hint = solve_exact(data, wall_seconds=5)['schedule']
        impossible = solve_exact(data, wall_seconds=5, all_monthly=True, monthly_changeover_cap=0,
                                 hint=hint, compact_cards=True, cp_encoding='lazy')
        self.assertEqual(impossible['monthlyChangeoverCap'], 0)
        self.assertEqual([(row['objective'], row['status']) for row in impossible['stages']],
                         [('monthlyChangeovers', 'INFEASIBLE')])
        covered = solve_exact(data, wall_seconds=5, all_monthly=True, monthly_changeover_cap=1,
                              hint=hint, cp_encoding='lazy')
        self.assertEqual(covered['rank'][:3], (2, -1, -1))
        self.assertEqual(covered['stages'][0]['objective'], 'monthlyChangeovers')

    def run_case(self, data):
        solved = solve_exact(data, wall_seconds=15, workers=1)
        self.assertTrue(solved['optimal'], solved['stages'])
        findings, wafers = inspect_run(dict(input=data, result=solved['schedule']))
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
        self.assertEqual(wafers, solved['rank'][0])
        self.assertEqual([row['value'] for row in solved['stages']],
                         [row['bound'] for row in solved['stages']])
        return solved

    def test_cp_neighborhood_whitelist_applies_only_to_unlocked_operations(self):
        data = data_for({'A': [['CP1', 'R', 30]], 'B': [['CP1', 'R', 30]]},
                        [('A', 1, START), ('B', 1, '2026-09-01 08:00:00')])
        data['eqp'].append(dict(data['eqp'][0], id='CP-A2'))
        hint = self.run_case(data)['schedule']
        original = {task['prod']: task for task in hint['cpTasks']}
        selected = original['A']
        target = next(row['id'] for row in data['eqp'] if row['id'] != selected['machine'])
        scope = dict(cp=[dict(lotKey=selected['lotKey'], opIndex=selected['opIndex'])],
                     bake=[], cpMachines=[target], pmIds=[], borrowIds=[])
        for encoding in ('explicit', 'lazy'):
            options = dict(wall_seconds=5, mode='neighborhood', hint=hint, all_monthly=True, cp_encoding=encoding,
                           neighborhood_flexible_calendar=True)
            result = solve_exact(data, **options, neighborhood_selection=scope)
            self.assertEqual(result['rank'][0], 2)
            actual = {task['prod']: task['machine'] for task in result['schedule']['cpTasks']}
            self.assertEqual(actual, {'A': target, 'B': original['B']['machine']})
            with self.assertRaisesRegex(ValueError, 'unknown destination machine'):
                solve_exact(data, **options, neighborhood_selection=dict(scope, cpMachines=['missing']))

    def test_exhaustive_cp_sequences_month_fence_and_downtime(self):
        rows = [('A', 2, START), ('B', 2, START), ('C', 1, '2026-09-02 23:00:00')]
        data = data_for({'A': [['CP1', 'S', 60], ['QTIME1', '7', 7]],
                         'B': [['CP1', 'R', 90]],
                         'C': [['CP1', 'R', 60]]}, rows,
                        downtime=[dict(eqp='CP-A', start='2026-09-01 04:00:00',
                                       end='2026-09-01 05:00:00')])
        data['meta']['days'] = 2
        origin = parse_date(START)
        # Enumerate CP orderings. Each order has only one legal mounted card
        # for each recipe. At most the first two lots can meet the cutoff.
        release = {'A': 0, 'B': 0, 'C': 47 * 60}
        recipes = {'A': ('S', 'C2'), 'B': ('R', 'C1'), 'C': ('R', 'C1')}
        minutes = {'A': 120, 'B': 180, 'C': 60}
        sizes = {'A': 2, 'B': 2, 'C': 1}
        candidates = []
        for sequence in permutations('ABC'):
            previous = ('R', 'C1')
            available, monthly, whole, completed = 0, 0, 0, 0
            last = 0
            for position, lot in enumerate(sequence):
                recipe, card = recipes[lot]
                setup = (120 if recipe != previous[0] else 0)
                setup += ({'C1': 10, 'C2': 30}[card] if card != previous[1] else 0)
                start = max(available, release[lot])
                if start < 300 and 240 < start + setup + minutes[lot]:
                    start = 300
                available = start + setup + minutes[lot]
                done = available + (7 if lot == 'A' else 0)
                if done < 48 * 60:
                    completed += sizes[lot]
                if position and recipes[lot] != previous:
                    whole += 1
                    monthly += start + setup < 48 * 60
                last = max(last, done)
                previous = recipes[lot]
            candidates.append((completed, -monthly, -whole,
                               -(origin + last * MIN), -(origin + max(last, available) * MIN)))
        solved = self.run_case(data)
        self.assertEqual(tuple(solved['rank']), max(candidates))
        lot_c = solved['schedule']['lots'][2]
        self.assertEqual(lot_c['complete'], parse_date('2026-09-03 00:00:00'))

    def test_exhaustive_bake_partition_retains_cooldown(self):
        rows = [('A', 2, START), ('B', 3, '2026-09-01 01:00:00'), ('C', 1, START)]
        data = data_for({name: [['BAKE', recipe, 24]] for name, recipe in
                         [('A', '210C24H'), ('B', '210C24H'), ('C', '250C24H')]}, rows)
        origin = parse_date(START)
        scores = []
        for partition in ((('A', 'B'), ('C',)), (('A',), ('B',), ('C',))):
            for sequence in permutations(partition):
                free = completed = 0
                for batch in sequence:
                    start = max(free, int('B' in batch))
                    last = start + 26
                    free = start + 28
                    if last < 48:
                        completed += sum(dict(A=2, B=3, C=1)[lot] for lot in batch)
                scores.append((completed, 0, 0, -(origin + last * HOUR), -(origin + free * HOUR)))
        solved = self.run_case(data)
        self.assertEqual(tuple(solved['rank']), max(scores))
        self.assertEqual(sorted(len(batch['lots']) for batch in solved['schedule']['batches']), [1, 2])

    def test_two_hour_route_tail_dominates_bake_occupation_end(self):
        data = data_for({'A': [['BAKE', '210C24H', 24], ['CP1', 'R', 60]]}, [('A', 2, START)])
        solved = self.run_case(data)
        closed = parse_date(START) + 28 * HOUR
        self.assertEqual(solved['rank'], (2, 0, 0, -closed, -closed))
        self.assertEqual(solved['bakeOccupiedEndCandidates'], 0)
        self.assertEqual(solved['bakeOccupiedEndMaxLagTicks'], 0)
        data['flows']['A'][1][2] = 40
        solved = self.run_case(data)
        self.assertEqual(solved['bakeOccupiedEndCandidates'], 1)
        self.assertEqual(solved['rank'][4], -closed)
        self.assertGreater(solved['rank'][3], solved['rank'][4])
        maximum_lag_us = solved['bakeOccupiedEndMaxLagTicks'] * solved['modelTimeQuantumUs']
        self.assertEqual(maximum_lag_us, 40 * MIN * 1000)

    def test_equal_release_lot_order_preserves_the_complete_root_optimum(self):
        data = data_for({'A': [['CP1', 'R', 15], ['BAKE', '210C24H', 24]]},
                        [('A', 2, START), ('A', 2, START)])
        data['lots'][1][0] = 'A-2'
        ordinary = self.run_case(data)
        compact = solve_exact(data, wall_seconds=10, hint=ordinary['schedule'], lot_symmetry=True)
        self.assertTrue(compact['optimal'])
        self.assertEqual(compact['rank'], ordinary['rank'])
        self.assertEqual((compact['lotSymmetryGroups'], compact['lotOrderingRows']), (1, 1))
        tasks = sorted(compact['schedule']['cpTasks'], key=lambda task: task['lotKey'])
        self.assertLessEqual(tasks[0]['blockStart'], tasks[1]['blockStart'])

    def test_strict_challenge_returns_infeasible_at_proven_optimum(self):
        data = data_for({'A': [['CP1', 'R', 15]]}, [('A', 2, START)])
        incumbent = self.run_case(data)['schedule']
        for index, tier in enumerate(OBJECTIVES):
            with self.subTest(tier=tier):
                response = solve_exact(data, wall_seconds=15, hint=incumbent, strict_improve=tier)
                self.assertIsNone(response['schedule'])
                self.assertEqual(len(response['strictImprovement']['assumedPrefix']), index)
                self.assertEqual(response['strictImprovement']['status'], 'INFEASIBLE')

    def test_offline_marks_lots_without_eligible_equipment_unscheduled(self):
        data = data_for({'A': [['CP1', 'R', 15]]}, [('A', 2, START)])
        data['eqp'][0]['status'] = 'DOWN'
        result = solve_exact(data, wall_seconds=15)
        self.assertTrue(result['optimal'])
        self.assertEqual(result['rank'][0], 0)
        self.assertEqual(result['schedule']['metrics']['unscheduledLots'], 1)

    def test_warm_start_refines_time_grid_for_off_grid_decoded_times(self):
        data = data_for({'A': [['CP1', 'R', 15]]}, [('A', 2, START)])
        hint = self.run_case(data)['schedule']
        lot = hint['lots'][0]
        task_lists = (hint['cpTasks'], hint['machines'][0]['tasks'], lot['cpTasks'], lot['routeTasks'])
        for tasks in task_lists:
            for field in ('blockStart', 'start', 'end'):
                tasks[0][field] += 36000
        lot['complete'] += 36000
        result = solve_exact(data, wall_seconds=15, hint=hint, mode='fixed-order')
        self.assertEqual(result['modelTimeQuantumUs'], 12_000_000)
        self.assertEqual(result['rank'][0], 2)
        self.assertGreater(result['rank'][3], -lot['complete'])

    def test_all_monthly_accepts_cooldown_across_the_strict_fence(self):
        data = data_for({'A': [['BAKE', '210C24H', 24]]},
                        [('A', 2, '2026-09-01 21:00:00')])
        finished = solve_exact(data, wall_seconds=10, all_monthly=True)
        origin = parse_date(START)
        self.assertEqual(finished['rank'], (2, 0, 0, -(origin + 47 * HOUR), -(origin + 49 * HOUR)))
        self.assertTrue(finished['optimal'])
        data['lots'][0][4] = '2026-09-01 22:00:00'
        boundary = solve_exact(data, wall_seconds=10, all_monthly=True)
        self.assertIsNone(boundary['schedule'])
        self.assertEqual(boundary['stages'][0]['status'], 'INFEASIBLE')

    def test_fixed_order_template_changes_the_resource_and_recomputes_timing(self):
        data = data_for({'A': [['CP1', 'R', 15]]}, [('A', 2, START)])
        data['eqp'].append(dict(data['eqp'][0], id='CP-B'))
        hint = self.run_case(data)['schedule']
        initial = hint['cpTasks'][0]
        other = 'CP-B' if initial['machine'] == 'CP-A' else 'CP-A'
        template = {('LOT-000001', 0): {'machine': other, 'start': initial['start'] + HOUR}}
        result = solve_exact(data, wall_seconds=10, hint=hint, mode='fixed-order-calendar',
                             cp_order_template=template)
        actual = result['schedule']['cpTasks'][0]
        self.assertEqual(actual['machine'], other)
        self.assertEqual(actual['start'], initial['start'])
        self.assertEqual(result['rank'][0], 2)


if __name__ == '__main__':
    unittest.main()
