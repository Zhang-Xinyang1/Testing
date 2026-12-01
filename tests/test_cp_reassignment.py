import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from cp_reassignment import ScheduleGraph, reassign_cp
from scheduler import DAY, HOUR, gap, parse_date


def fixture(recipes=('R1', 'R2', 'R1', 'R2'), with_wip=False, future_wip=False):
    start = parse_date('2026-09-01')
    blocked = [(start + 6.5 * HOUR, start + 7.5 * HOUR)]
    machine = {'id': 'M', 'type': 'A', 'available': True, '_blocks': blocked,
               'initialRecipe': 'R1', 'initialCard': 'C1', 'tasks': []}
    chamber = {'id': 'OVEN-C1', '_blocks': [], 'batches': []}
    ctx = {'start': start, 'monthEnd': start + 7 * DAY, 'wip': [], 'machines': [machine],
           'chambers': [chamber], 'lots': [], 'data': {'eqp': [{'id': 'M'}]}}
    ready = start + HOUR if with_wip else start
    prior = 'R1'
    for num, recipe in enumerate(recipes, 1):
        recipe_change = recipe != prior
        prep = 4 * HOUR if recipe_change else 0
        begin = gap(blocked, ready, prep + HOUR, True)
        process = begin + prep
        key, card = str(num), 'C' + recipe[-1]
        ready = process + HOUR
        task = {'kind': 'cp', 'lotKey': key, 'lotId': key, 'prod': key, 'step': 'CP1',
                'opIndex': 0, 'duration': HOUR, 'start': process, 'end': ready, 'blockStart': begin,
                'setupCategory': 'recipe-and-card' if recipe_change else 'unchanged',
                'setup': prep, 'fromRecipe': prior, 'fromCard': 'C' + prior[-1],
                'recipe': recipe, 'card': card, 'machine': 'M', 'eqp': 'M'}
        machine['tasks'].append(task)
        ctx['lots'].append({'key': key, 'prod': key, 'wafer': 25, 'complete': ready,
                            'release': '2026-09-01', 'routeTasks': [task]})
        prior = recipe
    last = ctx['lots'][-1]
    if with_wip:
        cp = {'lotKey': 'wip-cp', 'lotId': 'wip-cp', 'eqp': 'M2', 'step': 'CP1',
              'start': '2026-08-31T23:00', 'end': '2026-09-01T01:00', 'recipe': 'R9', 'card': 'C9',
              'cardInferred': True}
        first_cp = dict(cp, lotKey='wip-first', lotId='wip-first', eqp='M', recipe='R1', card='C1', cardInferred=False)
        machine.update(wip=[first_cp], _blocks=[(start - HOUR, start + HOUR), *blocked])
        bake = [{'lotKey': key, 'lotId': key, 'eqp': 'OVEN', 'chamber': 'OVEN-C1', 'step': 'BAKE',
                 'start': '2026-08-31T20:00', 'end': '2026-09-02T00:00'} for key in ('wip-b1', 'wip-b2')]
        waiting = {'lotKey': 'waiting', 'lotId': 'waiting', 'eqp': ''}
        ctx['wip'] = [first_cp, cp, *bake, waiting]
        fixed = dict(machine['tasks'][0], lotKey='fixed', lotId='fixed', prod='fixed', machine='M2', eqp='M2',
                     blockStart=start + HOUR, start=start + 5 * HOUR, end=start + 6 * HOUR,
                     setupCategory='unclassified', setup=4 * HOUR, fromRecipe='R9', fromCard=None)
        ctx['machines'].append(dict(machine, id='M2', initialRecipe='R9', initialCard='C9',
                                    tasks=[fixed], wip=[cp], _blocks=[(start - HOUR, start + HOUR)]))
        if future_wip:
            future = dict(cp, lotKey='wip-future', lotId='wip-future', start='2026-09-01T07:00', end='2026-09-01T08:00')
            ctx['wip'].append(future)
            ctx['machines'][1]['wip'].append(future)
            ctx['machines'][1]['_blocks'].append((start + 7 * HOUR, start + 8 * HOUR))
        ctx['data']['eqp'].append({'id': 'M2'})
        ctx['lots'].append({'key': 'fixed', 'prod': 'fixed', 'wafer': 25, 'complete': fixed['end'],
                            'release': '2026-09-01', 'routeTasks': [fixed]})
        chamber.update(eqp='OVEN', wip=bake, _blocks=[(start - 4 * HOUR, start + DAY)])
        ready = max(ready, start + DAY)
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

    def test_reassignment_keeps_the_decoded_schedule_when_wip_cannot_be_bound(self):
        ctx = fixture()
        ctx['wip'] = [{'lotKey': 'fixed'}]
        before = copy.deepcopy(ctx)
        report = reassign_cp(ctx, gap)
        self.assertEqual(report['skipReason'], 'unresolved-wip')
        self.assertEqual(report['wipProtection']['unsupported'], ['fixed'])
        self.assertEqual(report['graphEvaluations'], 0)
        self.assertEqual(ctx, before)

    def test_moves_homogeneous_block_when_all_cp_have_starting_wip(self):
        ctx = fixture(('R1', 'R2', 'R2', 'R1', 'R3', 'R2'), with_wip=True)
        before = copy.deepcopy(ctx)
        report = reassign_cp(ctx, gap, blocks=True)
        self.assertEqual(report['acceptedMoves'], 1)
        self.assertEqual(report['acceptedBlockOperations'], 2)
        self.assertEqual((report['monthlySavings'], report['wholeScheduleSavings']), (2, 2))
        self.assertEqual(report['before']['changeovers'], 5)  # Includes WIP to first production.
        self.assertEqual(report['before']['completedWafers'], report['after']['completedWafers'])
        self.assertLessEqual(report['after']['occupiedThrough'], report['before']['occupiedThrough'])
        self.assertEqual(report['wipProtection'], {'cp': ['wip-first', 'wip-cp'], 'bake': ['wip-b1', 'wip-b2'],
                                                 'waiting': ['waiting'], 'anchoredCpMachines': ['M', 'M2'],
                                                 'frozenCpMachines': [], 'frozenCpReasons': {}, 'unsupported': []})
        self.assertEqual(ctx['wip'], before['wip'])
        for machine in ctx['machines']:
            self.assertGreaterEqual(machine['tasks'][0]['blockStart'], ctx['start'] + HOUR)
        after_wip = ctx['machines'][1]['tasks'][0]
        self.assertEqual((after_wip['fromRecipe'], after_wip['fromCard']), ('R9', None))
        self.assertEqual(after_wip['setupCategory'], 'unclassified')
        self.assertEqual(after_wip['setup'], 4 * HOUR)
        self.assertEqual(ctx['chambers'][0]['wip'], before['chambers'][0]['wip'])
        batch = ctx['chambers'][0]['batches'][0]
        self.assertGreaterEqual(batch['start'], ctx['start'] + DAY)
        self.assertEqual(batch['release'] - batch['start'], 26 * HOUR)
        self.assertEqual(batch['end'] - batch['start'], 28 * HOUR)
        self.assertEqual([task['lotKey'] for task in ctx['machines'][0]['tasks']], ['1', '4', '5', '6', '2', '3'])

    def test_two_wip_intervals_leave_only_that_cp_machine_frozen(self):
        ctx = fixture(('R1', 'R2', 'R2', 'R1', 'R3', 'R2'), with_wip=True, future_wip=True)
        before = copy.deepcopy(ctx)
        report = reassign_cp(ctx, gap, blocks=True)
        self.assertEqual(report['wipProtection']['frozenCpReasons'], {'M2': 'future-cp-wip'})
        self.assertEqual(report['wipProtection']['anchoredCpMachines'], ['M'])
        self.assertEqual(report['monthlySavings'], 2)
        self.assertEqual(ctx['machines'][1], before['machines'][1])
        self.assertEqual(ctx['wip'], before['wip'])


if __name__ == '__main__':
    unittest.main()
