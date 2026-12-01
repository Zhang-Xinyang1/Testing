import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from cp_delivery import advance_cp1_deadlines, merge_cp_campaigns
from scheduler import HOUR, MIN, gap, parse_date


def example(hours):
    start = parse_date('2026-09-01')
    machine = {'id': 'M', 'type': 'A', 'available': True, 'tasks': [], 'initialRecipe': 'R',
               'initialCard': 'R1', '_blocks': []}
    return {'start': start, 'monthEnd': start + hours * HOUR, 'wip': [], 'machines': [machine],
            'chambers': [], 'lots': [], 'data': {'eqp': [{'id': 'M'}]}}


def cp(ctx, lot_id, step, index, begin, duration, recipe='R', prior='R'):
    prep = 4 * HOUR if recipe != prior else 0
    task = {'kind': 'cp', 'lotKey': lot_id, 'lotId': lot_id, 'prod': lot_id, 'opIndex': index, 'step': step,
            'duration': duration, 'blockStart': begin, 'start': begin + prep, 'end': begin + prep + duration,
            'type': 'A', 'machine': 'M', 'eqp': 'M', 'recipe': recipe, 'card': recipe + '1',
            'fromRecipe': prior, 'fromCard': prior + '1', 'setup': prep,
            'setupCategory': 'recipe-and-card' if prep else 'unchanged'}
    ctx['machines'][0]['tasks'].append(task)
    return task


def add_lot(ctx, *tasks):
    key = tasks[0]['lotKey']
    ctx['lots'].append({'id': key, 'key': key, 'prod': key, 'wafer': 25, 'release': '2026-09-01',
                        'routeTasks': list(tasks), 'allowedTypes': ['A'], 'complete': tasks[-1]['end']})


class CpDeliveryTests(unittest.TestCase):
    def test_campaign_merge_crosses_two_different_states_without_changing_machine(self):
        ctx = example(24)
        at, prior = ctx['start'], 'R'
        for index, state in enumerate(('R', 'X', 'Y', 'R', 'R')):
            task = cp(ctx, str(index), 'CP1', 0, at, HOUR, state, prior)
            add_lot(ctx, task)
            at, prior = task['end'], state
        report = merge_cp_campaigns(ctx, gap)
        self.assertTrue(report['applied'])
        self.assertEqual(report['move']['gapRuns'], 2)
        self.assertEqual(report['before']['completedWafers'], report['after']['completedWafers'])
        self.assertEqual((report['before']['changeovers'], report['after']['changeovers']), (3, 2))
        self.assertEqual(report['movedOperations'], [])
        original = copy.deepcopy(ctx)
        report = merge_cp_campaigns(ctx, gap, budget=0)
        self.assertEqual(report['graphEvaluations'], 0)
        self.assertEqual(ctx, original)

    def test_deadline_uses_bake_release_and_qtime_and_repairs_a_late_lot(self):
        ctx = example(34)
        start = ctx['start']
        blocker = cp(ctx, 'queue', 'CP1', 0, start, 10 * HOUR)
        add_lot(ctx, blocker)
        first = cp(ctx, 'late', 'CP1', 0, blocker['end'], 50 * MIN)
        baked = first['end'] + 26 * HOUR
        batch = {'id': 'B', 'start': first['end'], 'processStart': first['end'] + 2 * HOUR,
                 'release': baked, 'end': baked + 2 * HOUR}
        ctx['chambers'].append({'id': 'OVEN-C1', '_blocks': [], 'batches': [batch]})
        bake = {'step': 'BAKE', 'batchId': 'B', 'opIndex': 1, 'start': first['end'], 'end': baked}
        wait = {'step': 'QTIME1', 'opIndex': 2, 'start': baked, 'end': baked + 14 * MIN}
        last = cp(ctx, 'late', 'CP2', 3, wait['end'], 75 * MIN)
        add_lot(ctx, first, bake, wait, last)
        report = advance_cp1_deadlines(ctx, gap)
        self.assertTrue(report['applied'])
        self.assertEqual(report['deliveryGainsByPpn'], {'late': 25})
        self.assertEqual(report['move']['latestCp1EndExclusive'], ctx['monthEnd'] - 26 * HOUR - 14 * MIN - 75 * MIN)
        self.assertEqual((report['before']['completedWafers'], report['after']['completedWafers']), (25, 50))
        self.assertLessEqual(report['graphEvaluations'], report['evaluationBudget'])
        self.assertLessEqual(report['positionsChecked'], report['positionBudget'])


if __name__ == '__main__':
    unittest.main()
