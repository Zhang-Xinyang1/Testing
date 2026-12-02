import copy
import json
import unittest
from unittest.mock import Mock, patch

from test_scheduler import fixture
from changeovers import CHANGE_TYPES, diagnostic_export, temperature_code, transition
from diagnostics import inspect_run
from optimizer import _cp_start_rejection, _cp_start_targets, _try_cp_start_refinement
from scheduler import (HOUR, MIN, _cp_utilization, _dispatch_key, _mps_utilization_end,
                       input_fingerprint, parse_date, run, simulate, utilization_record)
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


class CpStartRefinementTests(unittest.TestCase):
    def setUp(self):
        start = parse_date('2026-09-01')
        cutoff = start + 24 * HOUR
        self.reference = {
            'start': start, 'monthEnd': cutoff, 'horizonEnd': cutoff + 48 * HOUR,
            'wip': [], 'machines': [], 'batches': [], 'cpTasks': [], 'lots': [],
            'productStats': [{'ppn': 'P', 'predicted': 20, 'mps': 150}],
            'metrics': {'completedWafers': 20, 'unscheduledLots': 0, 'changeovers': 2},
        }
        for row, (machine_type, quantity, hours, queued) in enumerate([
                ('T', 2, 1, False), ('T', 20, 3, True), ('T', 20, 4, True), ('T', 20, 5, True),
                ('T', 20, 6, True), ('U', 25, 1, True), ('U', 25, 2, True),
        ]):
            begin = cutoff + HOUR if queued else start
            task = {'kind': 'cp', 'step': 'CP1', 'type': machine_type, 'opIndex': 0,
                    'blockStart': begin, 'start': begin, 'end': begin + hours * HOUR}
            key = str(row)
            self.reference['cpTasks'].append(task)
            self.reference['lots'].append({'id': key, 'key': key, 'prod': 'P', 'wafer': quantity,
                                           'complete': cutoff + (10 + hours) * HOUR, 'routeTasks': [task],
                                           'release': '2026-09-01T01:00' if row > 0 else '2026-09-01'})

    def test_selects_backlogged_type_and_credits_four_short_late_routes_once(self):
        machine_type, wafers, targets = _cp_start_targets(self.reference)
        self.assertEqual((machine_type, wafers), ('T', 80))
        self.assertEqual([lot['id'] for lot, _ in targets], ['0', '1', '2', '3'])
        alternate = copy.deepcopy(self.reference)
        alternate['metrics']['changeovers'] = 1
        decode = Mock(return_value=alternate)
        parent = {'operationBias': {('0', 0): -0.25, ('7', 0): 0.5}}
        with patch('diagnostics.inspect_run', return_value=([], None)):
            selected, report, policy = _try_cp_start_refinement({}, {}, self.reference, parent, 16, decode)
        decode.assert_called_once()
        self.assertEqual(decode.call_args.args[2]['operationBias'], {
            ('0', 0): -0.5, ('1', 0): -0.25, ('2', 0): -0.25, ('3', 0): -0.25, ('7', 0): 0.5})
        self.assertEqual(parent['operationBias'], {('0', 0): -0.25, ('7', 0): 0.5})
        self.assertEqual(policy, decode.call_args.args[2])
        self.assertIs(selected, alternate)
        self.assertEqual((report['extraDecodes'], report['selected'], report['hardViolations']), (1, True, []))

    def test_violating_candidate_keeps_reference_and_skip_conditions_do_not_decode(self):
        def lower_changeovers(data, options, policy):
            alternate = copy.deepcopy(self.reference)
            alternate['metrics']['changeovers'] -= 1
            return alternate

        decode = Mock(side_effect=lower_changeovers)
        with patch('diagnostics.inspect_run', return_value=([{'code': 'R01'}], None)):
            selected, report, _ = _try_cp_start_refinement({}, {}, self.reference, {}, 16, decode)
        self.assertIs(selected, self.reference)
        self.assertEqual(report['rejection'], 'hard-constraint-violation')
        decode.reset_mock()
        for reason in ('wip', 'single-release', 'no-cp1-backlog'):
            reference = copy.deepcopy(self.reference)
            if reason == 'wip':
                reference['wip'] = [{'lotId': 'W'}]
            elif reason == 'single-release':
                for lot in reference['lots']:
                    lot['release'] = '2026-09-01'
            else:
                reference['productStats'][0]['predicted'] = 150
            selected, report, _ = _try_cp_start_refinement({}, {}, reference, {}, 16, decode)
            self.assertIs(selected, reference)
            self.assertEqual((report['skipReason'], report['extraDecodes']), (reason, 0))
        decode.assert_not_called()

    def test_each_acceptance_guard_can_reject_independently(self):
        valid = {'decreasedProducts': 0, 'referenceWafers': 100, 'candidateWafers': 100,
                 'referenceUnscheduledLots': 0, 'candidateUnscheduledLots': 0,
                 'referenceChangeovers': 10, 'candidateChangeovers': 9,
                 'referenceWholeScheduleChangeovers': 14, 'candidateWholeScheduleChangeovers': 13,
                 'referenceEnds': {'lastLotEnd': 9, 'lastResourceEnd': 11, 'horizonEnd': 11},
                 'candidateEnds': {'lastLotEnd': 9, 'lastResourceEnd': 11, 'horizonEnd': 11}}
        self.assertIsNone(_cp_start_rejection(valid))
        for update, reason in [({'decreasedProducts': 1}, 'delivery-decreased'),
                               ({'candidateWafers': 99}, 'delivery-decreased'),
                               ({'candidateUnscheduledLots': 1}, 'unscheduled-lots-increased'),
                               ({'candidateChangeovers': 11}, 'monthly-changeovers-increased'),
                               ({'candidateWholeScheduleChangeovers': 15}, 'whole-schedule-changeovers-increased'),
                               ({'candidateEnds': {'lastLotEnd': 10}}, 'schedule-ended-later'),
                               ({'candidateEnds': {'lastResourceEnd': 12}}, 'schedule-ended-later'),
                               ({'candidateChangeovers': 10, 'candidateWholeScheduleChangeovers': 14}, 'no-improvement')]:
            with self.subTest(reason=reason, update=update):
                self.assertEqual(_cp_start_rejection(dict(valid, **update)), reason)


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

    def test_fixed_wip_clips_to_window_and_reconciles_machine_and_diagnostic_totals(self):
        data = single_machine_case()
        data['eqp'].append({**data['eqp'][0], 'id': 'M2'})
        data['utilizationWindow'] = {'start': '2026-09-01T00:30', 'end': '2026-09-01T02:00'}
        data['wip'] = [
            {'lotId': 'L0', 'eqp': 'M1', 'start': '2026-08-31T23:00', 'end': '2026-09-01T02:10',
             'pureStart': '2026-08-31T23:40', 'pureEnd': '2026-09-01T01:45'},
            {'lotId': 'L1', 'eqp': 'M2', 'start': '2026-09-01', 'end': '2026-09-01T01:00'},
        ]
        result = run(validate_schedule(data), {'algorithm': 'greedy'})
        report = diagnostic_export(result)['metrics']['cpUtilization']
        self.assertEqual((report['productionMs'], report['fixedWipProductionMs'], report['scheduledProductionMs']),
                         (75 * MIN, 75 * MIN, 0))
        self.assertEqual((report['unverifiedWipCount'], report['unverifiedWipOccupancyMs']), (1, 30 * MIN))
        self.assertEqual((report['denominatorMs'], report['rate'], report['windowSource']),
                         (180 * MIN, 75 / 180, 'configured'))
        self.assertEqual(report['machines'], [{'machine': m['id'], **m['utilizationDetails']} for m in result['machines']])
        self.assertEqual([row['productionMs'] for row in report['machines']], [75 * MIN, 0])
        self.assertEqual(result['mpsPeriod']['predicted'], 0)
        self.assertFalse([item for item in inspect_run({'input': data, 'result': result})[0]
                          if item['code'].startswith('R')])

    def test_fixed_wip_uses_explicit_contained_clocks_and_deduplicates_overlaps(self):
        def stamp(minute):
            return '2026-09-01T%02d:%02d' % divmod(minute, 60)

        def fixed(begin, end, pure_begin, pure_end):
            return {'start': stamp(begin), 'end': stamp(end),
                    'pureStart': pure_begin, 'pureEnd': pure_end}

        start = parse_date(stamp(0))
        machine = {'available': True, 'downtime': [], 'pm': [],
                   'tasks': [{'start': start, 'end': start + 35 * MIN}],
                   'wip': [fixed(1, 62, stamp(25), stamp(60)),
                           fixed(30, 70, stamp(40), stamp(62)),
                           fixed(5, 12, stamp(4), stamp(8)),
                           fixed(8, 15, 'invalid', stamp(10)),
                           fixed(50, 55, stamp(51), None)]}
        stats = _cp_utilization(machine, start + 10 * MIN, start + 50 * MIN)
        self.assertEqual((stats['productionMs'], stats['fixedWipProductionMs'], stats['scheduledProductionMs']),
                         (40 * MIN, 25 * MIN, 15 * MIN))
        self.assertEqual((stats['unverifiedWipCount'], stats['unverifiedWipOccupancyMs']), (2, 5 * MIN))
        self.assertIsNone(_cp_utilization(machine, start, start)['rate'])
        self.assertEqual(_cp_utilization(machine, start + 62 * MIN, start + 70 * MIN)['productionMs'], 0)

    def test_mps_window_waits_for_each_product_even_if_total_is_large_enough(self):
        planned = {'P': 25, 'Q': 25, 'ZERO': 0}
        first = {'prod': 'P', 'wafer': 50, 'complete': 10}
        last_needed = {'prod': 'Q', 'wafer': 25, 'complete': 20}
        extra = {'prod': 'P', 'wafer': 25, 'complete': 30}
        self.assertEqual(_mps_utilization_end([first, extra], planned, 60), 60)
        self.assertEqual(_mps_utilization_end([extra, last_needed, first], planned, 60), 20)

    def test_diagnostics_reject_a_delayed_qtime_even_at_the_right_duration(self):
        data = single_machine_case(1)
        data['flows']['P'] = [['CP1', 'R', 1], ['BAKE', '210C24H', None], ['CP2', 'R', 1],
                              ['BAKE', '210C24H', None], ['CP3', 'R', 1], ['CP4', 'R', 1],
                              ['QTIME1', '7', None]]
        data = validate_schedule(data)
        result = run(data, {'algorithm': 'greedy', 'bakeWindowHours': 0})
        def codes():
            return {item['code'] for item in inspect_run({'input': data, 'result': result})[0]}
        self.assertNotIn('R03', codes())
        lot = result['lots'][0]
        wait = lot['routeTasks'][-1]
        wait['start'] += MIN
        wait['end'] += MIN
        lot['complete'] += MIN
        self.assertIn('R03', codes())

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
