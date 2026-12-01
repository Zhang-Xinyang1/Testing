import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from cp_exchange import ExchangeNeighborhood, Transfer, exchange_cp
from cp_reassignment import ScheduleGraph
from scheduler import HOUR, gap, parse_date


def exchange_fixture():
    start = parse_date('2026-09-01')
    ctx = {'start': start, 'monthEnd': start + 24 * HOUR, 'wip': [], 'machines': [], 'chambers': [], 'lots': [],
           'recipeCards': {'R': ['R-card'], 'S': ['S-card']}, 'data': {'eqp': [], 'constraints': []}}
    for index, (machine_type, campaign, interruption) in enumerate((('T1', 'R', 'S'), ('T2', 'S', 'R'))):
        machine = {'id': machine_type + '-01', 'type': machine_type, 'available': True, 'tasks': [],
                   'initialRecipe': campaign, 'initialCard': campaign + '-card', '_blocks': []}
        ctx['machines'].append(machine)
        ctx['data']['eqp'].append({'id': machine['id']})
        ready, prior = start, campaign
        for pos, recipe in enumerate((campaign, interruption, campaign)):
            prep = 0 if recipe == prior else 4 * HOUR
            key = '%s-%s' % (index, pos)
            task = {'kind': 'cp', 'step': 'CP1', 'lotKey': key, 'lotId': key, 'prod': key, 'opIndex': 0,
                    'duration': HOUR, 'blockStart': ready, 'start': ready + prep, 'end': ready + prep + HOUR,
                    'setup': prep, 'setupCategory': 'recipe-and-card' if prep else 'unchanged',
                    'recipe': recipe, 'card': recipe + '-card', 'fromRecipe': prior, 'fromCard': prior + '-card',
                    'machine': machine['id'], 'eqp': machine['id'], 'type': machine_type}
            machine['tasks'].append(task)
            ctx['lots'].append({'key': key, 'id': key, 'prod': key, 'wafer': 25, 'complete': task['end'],
                                'release': '2026-09-01', 'routeTasks': [task],
                                'allowedTypes': ['T1', 'T2'] if pos == 1 else [machine_type]})
            ready, prior = task['end'], recipe
    return ctx


class CrossPlatformExchangeTests(unittest.TestCase):
    def test_reciprocal_transfer_only_passes_as_a_complete_exchange(self):
        ctx = exchange_fixture()
        graph = ScheduleGraph(ctx, gap)
        _, _, _, boundary = graph.original_score()
        search = ExchangeNeighborhood(graph)
        for source, target in ((0, 1), (1, 0)):
            key = search.chains[source][1]
            changes = search.edit((Transfer(source, 1, (key,), target, 1),))
            for idx, chain in changes.items():
                graph.chains[idx] = chain
            graph.assigned[key] = target
            self.assertGreater(graph.calculate().span, boundary)
            graph.chains[:2] = search.chains
            graph.assigned[key] = source
        report = exchange_cp(ctx, gap, evaluation_budget=40)
        self.assertTrue(report['applied'])
        self.assertEqual(report['referenceGraph'], report['before'])
        self.assertEqual(report['calibrationEvaluations'], 1)
        self.assertEqual((report['before']['changeovers'], report['after']['changeovers']), (4, 0))
        self.assertEqual((report['before']['completedWafers'], report['after']['completedWafers']), (150, 150))
        self.assertLessEqual(report['after']['occupiedThrough'], report['before']['occupiedThrough'])
        self.assertEqual([(move['lotId'], move['fromType'], move['toType']) for move in report['movedOperations']],
                         [('0-1', 'T1', 'T2'), ('1-1', 'T2', 'T1')])
        for machine in ctx['machines']:
            self.assertTrue(all(t['type'] == machine['type'] and t['machine'] == machine['id'] for t in machine['tasks']))

    def test_banned_recipe_blocks_the_reciprocal_exchange_and_leaves_snapshot_intact(self):
        ctx = exchange_fixture()
        ctx['lots'][1]['allowedTypes'] = ['T1']
        ctx['lots'][4]['allowedTypes'] = ['T1', 'T2', 'T3']
        standby = dict(ctx['machines'][0], id='T3-01', type='T3', tasks=[])
        ctx['machines'].append(standby)
        ctx['data']['eqp'].append({'id': standby['id']})
        ctx['data']['constraints'] = [{'eqp': 'T3-01', 'recipe': 'R'}]
        reference = copy.deepcopy(ctx)
        graph = ScheduleGraph(ctx, gap)
        neighborhood = ExchangeNeighborhood(graph)
        self.assertEqual(neighborhood.targets(1, (graph.chains[1][1],)), {0})
        report = exchange_cp(ctx, gap, evaluation_budget=40)
        self.assertFalse(report['applied'])
        self.assertEqual(ctx, reference)

    def test_reference_graph_change_does_not_get_credited_to_an_exchange(self):
        ctx = exchange_fixture()
        last = ctx['lots'][-1]
        task = last['routeTasks'][0]
        for field in ('start', 'blockStart', 'end'):
            task[field] += HOUR
        last['complete'] = task['end']
        reference = copy.deepcopy(ctx)
        report = exchange_cp(ctx, gap, evaluation_budget=40)
        self.assertEqual(report['skipReason'], 'reference-graph-mismatch')
        self.assertEqual(report['graphEvaluations'], 0)
        self.assertEqual(ctx, reference)


if __name__ == '__main__':
    unittest.main()
