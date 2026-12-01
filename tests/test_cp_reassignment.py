import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from cp_reassignment import ScheduleGraph, reassign_cp
from scheduler import DAY, HOUR, gap, parse_date


def fixture():
    start = parse_date('2026-09-01')
    blocked = [(start + 6.5 * HOUR, start + 7.5 * HOUR)]
    machine = {'id': 'M', 'type': 'A', 'available': True, '_blocks': blocked,
               'initialRecipe': 'R1', 'initialCard': 'C1', 'tasks': []}
    chamber = {'id': 'OVEN-C1', '_blocks': [], 'batches': []}
    ctx = {'start': start, 'monthEnd': start + 7 * DAY, 'wip': [], 'machines': [machine],
           'chambers': [chamber], 'lots': [], 'data': {'eqp': [{'id': 'M'}]}}
    ready = start
    for num, recipe in enumerate(('R1', 'R2', 'R1', 'R2'), 1):
        recipe_change = num > 1
        prep = 4 * HOUR if recipe_change else 0
        begin = gap(blocked, ready, prep + HOUR, True)
        process = begin + prep
        key, card = str(num), 'C' + recipe[-1]
        ready = process + HOUR
        task = {'kind': 'cp', 'lotKey': key, 'lotId': key, 'prod': key, 'step': 'CP1',
                'opIndex': 0, 'duration': HOUR, 'start': process, 'end': ready, 'blockStart': begin,
                'setupCategory': 'recipe-and-card' if recipe_change else 'unchanged',
                'recipe': recipe, 'card': card, 'machine': 'M', 'eqp': 'M'}
        machine['tasks'].append(task)
        ctx['lots'].append({'key': key, 'prod': key, 'wafer': 25, 'complete': ready,
                            'release': '2026-09-01', 'routeTasks': [task]})
    last = ctx['lots'][-1]
    batch = {'id': 'B', 'start': ready, 'processStart': ready + 2 * HOUR,
             'release': ready + 26 * HOUR, 'end': ready + 28 * HOUR}
    chamber['batches'].append(batch)
    qtime = batch['release'] + 7 * 60_000
    last['routeTasks'].extend([
        {'step': 'BAKE', 'batchId': 'B', 'opIndex': 1, 'start': ready, 'end': batch['release']},
        {'step': 'QTIME1', 'opIndex': 2, 'start': batch['release'], 'end': qtime},
    ])
    last['complete'] = qtime
    return ctx


class CpReassignmentTests(unittest.TestCase):
    def test_graph_rebuilds_calendar_and_lot_times_after_a_swap(self):
        ctx = fixture()
        original_last = ctx['lots'][-1]['complete']
        report = reassign_cp(ctx, gap)
        self.assertEqual((report['monthlySavings'], report['wholeScheduleSavings']), (1, 1))
        self.assertGreaterEqual(report['validGraphEvaluations'], 2)
        self.assertEqual(report['completedWaferGain'], 0)
        machine = ctx['machines'][0]
        self.assertEqual([task['lotKey'] for task in machine['tasks']], ['1', '2', '4', '3'])
        for task in machine['tasks']:
            self.assertEqual(task['end'] - task['start'], HOUR)
            self.assertTrue(all(task['end'] <= a or task['blockStart'] >= b for a, b in machine['_blocks']))
        last = ctx['lots'][-1]
        cp, bake, qtime = last['routeTasks']
        self.assertEqual(cp['end'], bake['start'])
        self.assertEqual(bake['end'] - bake['start'], 26 * HOUR)
        self.assertEqual(bake['resourceEnd'] - bake['start'], 28 * HOUR)
        self.assertEqual(bake['end'], qtime['start'])
        self.assertEqual(qtime['end'] - qtime['start'], 7 * 60_000)
        self.assertEqual(last['complete'], qtime['end'])
        self.assertLessEqual(last['complete'], original_last)

    def test_route_resource_cycle_is_rejected(self):
        ctx = fixture()
        earlier, later, *rest = ctx['lots']
        later_cp = later['routeTasks'][0]
        later_cp.update(lotKey=earlier['key'], opIndex=1)
        earlier['routeTasks'].append(later_cp)
        earlier['complete'] = later['complete']
        ctx['lots'] = [earlier, *rest]
        graph = ScheduleGraph(ctx, gap)
        self.assertIsNotNone(graph.calculate())
        graph.chains[0][:2] = reversed(graph.chains[0][:2])
        self.assertIsNone(graph.calculate())

    def test_reassignment_keeps_the_decoded_schedule_when_wip_exists(self):
        ctx = fixture()
        ctx['wip'] = [{'lotKey': 'fixed'}]
        before = copy.deepcopy(ctx)
        report = reassign_cp(ctx, gap)
        self.assertEqual(report['skipReason'], 'wip')
        self.assertEqual(report['graphEvaluations'], 0)
        self.assertEqual(ctx, before)


if __name__ == '__main__':
    unittest.main()
