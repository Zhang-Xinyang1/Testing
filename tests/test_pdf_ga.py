import copy
import json
import unittest

from test_scheduler import fixture
from changeovers import CHANGE_TYPES, diagnostic_export, temperature_code, transition
from diagnostics import inspect_run
from scheduler import HOUR, MIN, _dispatch_key, input_fingerprint, run, simulate, utilization_record
from server_core import validate_schedule


def single_machine_case(count=2):
    data = fixture(count)
    data['eqp'].pop(1)
    data['mps'][0]['platform'] = 'A'
    for row in data['lots']:
        row[2] = 'A'
    data['eqp'][0]['recipe'] = 'R'
    data['flows']['P'] = [['CP1', 'R', 10], ['BAKE', '210C24H', None], ['CP2', 'R', 20]]
    return data


class PdfRulesTests(unittest.TestCase):
    def test_pdf_setup_categories_temperature_and_reference_times(self):
        self.assertEqual(transition('R-X1', 'A', 'R-X2', 'A', {}), ('recipe-only', 120, 0))
        self.assertEqual(transition('R-X1', 'A', 'R-X1', 'B', {}), ('card-only', 0, 120))
        self.assertEqual(transition('R-X1', 'A', 'R-X2', 'B', {}), ('recipe-and-card', 120, 120))
        self.assertEqual(transition('R-X1', 'A', 'R-X2', 'B', {'A': 5, 'B': 30}),
                         ('recipe-and-card', 120, 30))
        self.assertEqual(transition('R-X1', '', 'R-X2', 'B', {})[0], 'unclassified')
        self.assertEqual(transition('', 'A', 'R-X2', 'B', {})[0], 'unclassified')
        self.assertEqual(transition('', 'A', 'R-X2', 'A', {})[0], 'unknown')
        self.assertEqual(temperature_code('WB-XX-X2-4690'), 'X2')
        self.assertIsNone(temperature_code('WB-X1-X2'))
        self.assertIsNone(temperature_code('W761A'))

    def test_cp_per_wafer_and_pdf_utilization_example(self):
        data = single_machine_case()
        data['lots'][1][3] = 12
        data['mps'][0]['mps'] = 37
        data['flows']['P'] = [['CP1', 'R', 2.4], ['BAKE', '210C24H', None], ['CP2', 'R', 2.4]]
        data = validate_schedule(data)
        result = run(data, {'algorithm': 'greedy', 'evaluationBudget': 1, 'bakeWindowHours': 0})
        self.assertEqual([task['duration'] for task in result['cpTasks'][:2]], [60 * MIN, 28.8 * MIN])
        stats = utilization_record([(0, 480 * HOUR)], [(480 * HOUR, 500 * HOUR)], [], 0, 500 * HOUR)
        self.assertEqual((stats['productionMs'], stats['denominatorMs'], stats['downtimeMs'], stats['rate']),
                         (480 * HOUR, 500 * HOUR, 20 * HOUR, 0.96))
        self.assertIsNone(utilization_record([], [], [], 0, 0)['rate'])

    def test_downtime_is_reserved_and_window_reports_numerator_and_denominator(self):
        data = single_machine_case(1)
        data['utilizationWindow'] = {'start': '2026-09-01', 'end': '2026-09-03'}
        data['downtime'] = [{'eqp': 'm1', 'start': '2026-09-01', 'end': '2026-09-01T01:00+08:00'}]
        result = run(validate_schedule(data), {'algorithm': 'greedy', 'evaluationBudget': 1})
        self.assertGreaterEqual(result['cpTasks'][0]['blockStart'], result['start'] + HOUR)
        info = result['metrics']['cpUtilization']
        self.assertEqual(info['downtimeMs'], HOUR)
        self.assertEqual(info['denominatorMs'], 48 * HOUR)
        self.assertEqual(info['rate'], info['productionMs'] / info['denominatorMs'])

    def test_cross_month_wip_and_unknown_transition_reconcile(self):
        data = single_machine_case()
        data['wip'] = [{'lotId': 'L0', 'eqp': 'M1', 'recipe': 'R-X2',
                        'start': '2026-08-31T23:00+08:00', 'end': '2026-09-01',
                        'step': 'CP1'}]
        data = validate_schedule(data)
        result = run(data, {'algorithm': 'greedy', 'evaluationBudget': 1})
        report = result['changeovers']
        self.assertEqual(report['categories'], dict(zip(CHANGE_TYPES, (0, 0, 0, 1))))
        self.assertEqual(report['total'], 1)
        event = report['events'][0]
        self.assertEqual(event['before']['kind'], 'wip')
        self.assertEqual(event['before']['step'], 'CP1')
        self.assertIsNone(event['before']['card'])
        self.assertEqual(event['after']['lotId'], 'L1')
        self.assertEqual(event['opportunity']['status'], 'unknown-prior-state')
        findings = inspect_run({'input': data, 'result': result})[0]
        self.assertFalse([item for item in findings if item['code'].startswith('R')])
        tampered = copy.deepcopy(result)
        tampered['changeovers']['events'][0]['counted'] = False
        self.assertIn('R11', {item['code'] for item in inspect_run({'input': data, 'result': tampered})[0]})

    def test_dispatch_opportunity_and_short_reversal_link_original_tasks(self):
        data = single_machine_case(3)
        data['mps'] = [{'ppn': ppn, 'platform': 'A', 'mps': 25} for ppn in ('P', 'Q', 'S')]
        data['eqp'][0]['recipe'] = 'R-X1'
        data['recipes'] = [{'recipe': recipe, 'cards': ['C1']} for recipe in ('R-X1', 'R-X2')]
        data['flows'] = {ppn: [['CP1', recipe, 1]] for ppn, recipe in
                         [('P', 'R-X1'), ('Q', 'R-X2'), ('S', 'R-X1')]}
        for row, ppn in zip(data['lots'], ('P', 'Q', 'S')):
            row[1] = ppn
        result = run(data, {'algorithm': 'greedy', 'evaluationBudget': 1})
        report = result['changeovers']
        counted = [event for event in report['events'] if event['counted']]
        self.assertEqual([event['after']['ppn'] for event in counted], ['Q', 'S'])
        self.assertEqual(counted[0]['opportunity']['candidate']['ppn'], 'S')
        self.assertEqual(counted[0]['opportunity']['status'], 'review-opportunity')
        self.assertTrue(counted[0]['temperatureChanged'])
        self.assertEqual(len(report['shortRuns']), 1)
        self.assertEqual(report['reversals'][0]['middle']['lotId'], 'L1')

    def test_actual_records_have_period_provenance_and_unknown_is_not_zero(self):
        data = single_machine_case(1)
        data['actuals'] = [
            {'id': 'report-1', 'ppn': 'P-HV', 'completedAt': '2026-09-03', 'wafers': 12, 'source': 'fixture'},
            {'id': 'report-next', 'ppn': 'P', 'completedAt': '2026-10-01', 'wafers': 13},
        ]
        data = validate_schedule(data)
        options = {'algorithm': 'greedy', 'evaluationBudget': 1}
        result = run(data, options)
        row = result['productStats'][0]
        self.assertEqual((row['planned'], row['predicted'], row['actual']), (25, 25, 12))
        self.assertEqual(row['actualRecords'][0]['id'], 'REPORT-1')
        self.assertEqual(result['mpsPeriod']['actualCoverage'], 1)
        data.pop('actuals')
        self.assertIsNone(run(data, options)['productStats'][0]['actual'])

    def test_input_digest_survives_browser_numeric_roundtrip(self):
        data = validate_schedule(single_machine_case(1))
        browser = copy.deepcopy(data)
        browser['flows']['P'][0][2] = float(browser['flows']['P'][0][2])
        browser['meta']['loadedAt'] = 'refresh'
        self.assertEqual(input_fingerprint(data), input_fingerprint(browser))

    def test_same_state_reservation_prevents_idle_machine_order_from_stealing_lots(self):
        data = fixture(2)
        data['mps'] = [{'ppn': p, 'platform': 'A', 'mps': 25} for p in ('P', 'Q')]
        data['eqp'][0].update(type='A', recipe='R-X2', card='C2')
        data['eqp'][1].update(type='A', recipe='R-X1', card='C1')
        data['flows'] = {p: [['CP1', r, 1], ['BAKE', '210C24H', None], ['CP2', r, 1]]
                         for p, r in [('P', 'R-X1'), ('Q', 'R-X2')]}
        data['recipes'] = [{'recipe': r, 'cards': [c]} for r, c in [('R-X1', 'C1'), ('R-X2', 'C2')]]
        for lot, product in zip(data['lots'], ('P', 'Q')):
            lot[1], lot[2] = product, 'A'
        data = validate_schedule(data)
        options = {'bakeWindowHours': 0, 'explainChanges': True}
        policy = {'name': 'test', 'workWeight': 0.2, 'tailWeight': 0.5}
        sequential = simulate(data, options, policy)
        self.assertEqual(sum(t['setup'] for t in sequential['cpTasks'] if t['step'] == 'CP1'), 480 * MIN)
        for equipment in (data['eqp'], list(reversed(data['eqp']))):
            result = simulate(dict(data, eqp=equipment), options, dict(policy, matchTolerance=0))
            first = {t['prod']: (t['machine'], t['setup']) for t in result['cpTasks'] if t['step'] == 'CP1'}
            self.assertEqual(first, {'P': ('M2', 0), 'Q': ('M1', 0)})
            findings = inspect_run({'input': data, 'result': result})[0]
            self.assertFalse([finding for finding in findings if finding['code'].startswith('R')])

    def test_dispatch_cache_retains_month_end_check_and_changes_with_the_operation(self):
        lot = {'index': 0, 'ops': [['CP1', 'R1', 5], ['CP2', 'R2', 3]], 'remainingMs': [8, 3],
               'monthEnd': 100, 'fairRank': 0.5, 'prod': 'P', 'id': 'L', 'key': 'L'}
        policy = {'workWeight': 0, 'tailWeight': 0.5, 'recipeBias': {'R2': -0.25}}
        earlier = _dispatch_key(lot, 92, policy, 100)
        later = _dispatch_key(lot, 93, policy, 100)
        self.assertFalse(earlier[0])
        self.assertTrue(later[0])
        self.assertEqual(earlier[1:], later[1:])
        lot['index'] = 1
        next_op = _dispatch_key(lot, 93, policy, 100)
        self.assertFalse(next_op[0])
        self.assertNotEqual(earlier[1], next_op[1])

    def test_reference_tail_adjusts_score_without_replacing_feasibility_or_cache(self):
        day = 24 * HOUR
        lot = {'index': 0, 'ops': [['CP1', 'R', 5]], 'remainingMs': [day],
               'monthEnd': 30 * day, 'fairRank': 0.5, 'prod': 'P', 'id': 'L', 'key': 'L'}
        policy = {'workWeight': 0, 'tailWeight': 0}
        tails = {('L', 0): 3 * day}
        before = _dispatch_key(lot, 28 * day, policy, 30 * day)
        urgent = _dispatch_key(lot, 28 * day, policy, 30 * day, tails)
        latest = _dispatch_key(lot, 30 * day, policy, 30 * day, tails)
        missing = _dispatch_key(lot, 28 * day, policy, 30 * day, {})
        self.assertEqual(before[:2], (False, 0.5))
        self.assertEqual(urgent[:2], (False, -0.25))
        self.assertEqual(latest[:2], (True, -0.5))
        self.assertEqual(missing[:2], (False, 0.65))
        self.assertEqual(urgent[2:], before[2:])
        self.assertEqual(_dispatch_key(lot, 28 * day, policy, 30 * day), before)

    def test_ga_normal_entry_decodes_offspring_and_is_reproducible(self):
        data = single_machine_case(4)
        data['recipes'].append({'recipe': 'R-X2', 'cards': ['C1']})
        data['flows']['P'] = [['CP1', 'R', 2.4], ['BAKE', '210C24H', None], ['CP2', 'R-X2', 1]]
        options = {'evaluationBudget': 12, 'seed': 3, 'bakeWindowHours': 0}
        result = run(validate_schedule(data), options)
        repeated = run(validate_schedule(data), options)
        self.assertEqual(result['optimization']['algorithm'], 'ga')
        for run_result in (result, repeated):
            blocks = run_result['optimization']['cpBlockReassignment']
            self.assertGreaterEqual(blocks.pop('runtimeMs'), 0)
            self.assertLessEqual(blocks['graphEvaluations'], blocks['evaluationBudget'])
        self.assertEqual(result['optimization'], repeated['optimization'])
        self.assertEqual(result['cpTasks'], repeated['cpTasks'])
        self.assertEqual(result['optimization']['evaluations'], 12)
        self.assertEqual(result['optimization']['decodes'], 13)
        self.assertTrue(any(item['phase'] == 'ga-guided' for item in result['trials']))
        self.assertTrue(any(item['phase'] == 'ga-offspring' for item in result['trials']))
        self.assertGreaterEqual(len(result['optimization']['convergence']), 2)
        payload = json.loads(json.dumps(diagnostic_export(result), allow_nan=False))
        report = payload['changeovers']
        self.assertEqual(report['total'], sum(report['categories'].values()))
        self.assertEqual(report['total'], sum(row['count'] for row in report['hotspots']))
        self.assertEqual(report['total'], sum(event['counted'] for event in report['events']))
        self.assertEqual(payload['productStats'][0]['predicted'], 100)
        unrefined = run(validate_schedule(data), dict(options, gaRefinement=False))
        self.assertEqual(result['trials'], unrefined['trials'])
        self.assertEqual(result['cpTasks'], unrefined['cpTasks'])


if __name__ == '__main__':
    unittest.main()
