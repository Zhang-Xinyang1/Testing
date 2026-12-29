"""Check the XMC-CP production schedule used when the interface first opens."""
from collections import defaultdict
import gzip
import json
import unittest

from production_case import ROOT, case_config
from scheduler import HOUR, MIN, compact_result, input_fingerprint, parse_date
from server_core import build_payload


class SchedulerRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_payload(config=case_config())
        directory = ROOT / 'config' / 'xmc-cp'
        key = input_fingerprint(dict(cls.data, lotProgress=[]))
        with gzip.open(directory / (key + '.json.gz'), 'rt', encoding='utf-8') as stream:
            cls.record = json.load(stream)
        cls.result = cls.record['schedule']

    def test_production_schedule_matches_input(self):
        result = self.result
        self.assertEqual(self.record['inputSha256'], input_fingerprint(result['data']))
        self.assertEqual(self.data['lots'], result['data']['lots'])
        self.assertEqual(result['optimization']['algorithm'], 'cp-sat')
        audit = self.record['productionAudit']
        self.assertEqual(audit['hardViolations'], [])
        self.assertEqual(audit['unscheduledLots'], 0)
        self.assertEqual(audit['completedWafers'], sum(row['mps'] for row in self.data['mps']))

    def test_route_order_and_qtime_minutes(self):
        for lot in self.result['lots']:
            route = self.data['flows'][lot['prod']]
            tasks = lot['routeTasks']
            self.assertEqual([(t['step'], t['recipe']) for t in tasks],
                             [(step, recipe) for step, recipe, _ in route])
            for i, task in enumerate(tasks):
                if task['step'] == 'QTIME1':
                    self.assertEqual(task['start'], tasks[i - 1]['end'])
                    self.assertEqual(task['end'] - task['start'], int(task['recipe']) * MIN)
            self.assertEqual(lot['complete'], tasks[-1]['end'])
            self.assertLess(lot['complete'], self.result['monthEnd'])

    def test_bake_occupies_28_hours_and_releases_lot_at_26_hours(self):
        self.assertTrue(self.result['batches'])
        for batch in self.result['batches']:
            self.assertEqual(batch['processStart'] - batch['start'], 2 * HOUR)
            self.assertEqual(batch['processEnd'] - batch['processStart'], 24 * HOUR)
            self.assertEqual(batch['end'] - batch['processEnd'], 2 * HOUR)
            self.assertEqual(batch['release'], batch['start'] + 26 * HOUR)

    def test_next_batch_heats_after_previous_cooldown(self):
        for chamber in self.result['chambers']:
            batches = chamber['batches']
            for first, second in zip(batches, batches[1:]):
                self.assertGreaterEqual(second['start'], first['end'])

    def test_bake_capacity_and_recipe(self):
        for batch in self.result['batches']:
            self.assertLessEqual(len(batch['lots']), 4)
            self.assertEqual(batch['wafers'], sum(lot['wafer'] for lot in batch['lots']))
            self.assertLessEqual(batch['wafers'], 50)
            for lot in batch['lots']:
                recipes = [t['recipe'] for t in lot['routeTasks'] if t.get('batchId') == batch['id']]
                self.assertEqual(recipes, [batch['recipe']])

    def test_cp_physical_cards_are_exclusive(self):
        cards = defaultdict(list)
        for task in self.result['cpTasks']:
            cards[task['card']].append((task['blockStart'], task['end']))
        for intervals in cards.values():
            intervals.sort()
            for first, second in zip(intervals, intervals[1:]):
                self.assertGreaterEqual(second[0], first[1])

    def test_run_and_machine_group_eligibility(self):
        machines = {m['id']: m['type'] for m in self.data['eqp'] if m['status'] == 'RUN'}
        for task in self.result['cpTasks']:
            group = machines[task['machine']]
            self.assertIn(group, task['platform'].split(';'))
            self.assertEqual(group, self.data['explicitCardTypes'][task['card']])

    def test_changeover_time_and_count(self):
        for task in self.result['cpTasks']:
            if task['setupCategory'] == 'unchanged':
                hours = 0
            elif {'X1', 'X2'} <= set((task['fromRecipe'] or '').split('-') + task['recipe'].split('-')):
                hours = 4
            else:
                hours = 2
            self.assertEqual(task['start'] - task['blockStart'], hours * HOUR)
        changes = sum(m['changeoverCount'] for m in self.result['machines'])
        self.assertEqual(changes, self.record['score']['monthlyChangeovers'])

    def test_oven_pm_blocks_all_four_chambers_inside_window(self):
        ovens = self.data['bakeResources']['ids']
        for pm in self.result['pmRecords']:
            if pm['eqp'] in ovens:
                self.assertEqual(len(pm['resources']), 4)
                for batch in self.result['batches']:
                    if batch['eqp'] == pm['eqp']:
                        self.assertTrue(batch['end'] <= pm['start'] or batch['start'] >= pm['end'])

    def test_borrow_start_and_delay(self):
        self.assertEqual(len(self.result['borrows']), len(self.data['borrow']))
        for row in self.result['borrows']:
            hour = (row['start'] - parse_date(row['req']['date'])) / HOUR
            self.assertTrue(8 <= hour <= 15)
            self.assertTrue(0 <= row['start'] - row['plannedStart'] <= 4 * HOUR)

    def test_weekly_capacity_reserve(self):
        for week in self.result['rollingPlan']['weeklyCapacity']:
            self.assertGreaterEqual(week['remainingHours'], min(5, week['availableHours']))

    def test_cp_processing_time_scales_with_actual_wafer_count(self):
        for task in self.result['cpTasks']:
            expected = task['timePerWafer'] * MIN * task['wafer']
            self.assertAlmostEqual(task['duration'], expected, places=3)

    def test_monthly_delivery_by_product(self):
        delivered = {row['ppn']: row['completed'] for row in self.result['rollingPlan']['mps']}
        self.assertEqual(delivered, {row['ppn']: row['mps'] for row in self.data['mps']})
        self.assertEqual(sum(row['plannedWeek'] for row in self.result['weekly']), sum(delivered.values()))
        self.assertEqual(self.result['metrics']['unscheduledLots'], 0)

    def test_parse_date_accepts_common_excel_text_formats(self):
        expected = parse_date('2026-09-01T00:00:00+08:00')
        for value in ('2026/9/1', '2026-9-1', '2026年9月1日', '2026-09-01 00:00'):
            self.assertEqual(parse_date(value), expected)

    def test_compact_result_keeps_browser_contract_without_mutating_full_result(self):
        full = self.result
        compact = compact_result(full)
        self.assertNotIn('data', compact)
        self.assertEqual(len(compact['lots']), len(full['lots']))
        self.assertIn('ops', compact['lots'][0])
        self.assertIn('cpTasks', compact['lots'][0])
        self.assertEqual(set(compact['batches'][0]['lots'][0]),
                         {'id', 'key', 'prod', 'platform', 'wafer'})
        self.assertNotIn('daily', compact['machines'][0])
        self.assertIn('daily', full['machines'][0])
        self.assertIn('data', full)


if __name__ == '__main__':
    unittest.main()
