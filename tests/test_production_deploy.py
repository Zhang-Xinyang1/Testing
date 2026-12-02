import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'tools')]
import server_core
import server
from build_case import write_workbook
from build_production_package import check_assets
from diagnostics import inspect_run


class ProductionImportTests(unittest.TestCase):
    def test_independent_lot_identifier_keeps_the_explicit_ppn_and_release(self):
        config = server_core.load_config()
        day = '2026-12-08T12:30:00+08:00'
        tables = [
            ('MPS', [['Platform', 'PPN', 'MPS'], ['CP-A', 'PROD1', 3]]),
            ('EQP', [['TYPE', 'EQPID', 'Current ProbeCard', 'Current Recipe', 'Status'],
                     ['CP-A', 'CP-1', 'CARD1', 'R', 'RUN'], ['OVEN', 'OV-1', '', '', 'RUN']]),
            ('针卡', [['Recipe', 'ProbeCard List'], ['R', 'CARD1']]),
            ('测试flow&工时', [['PROD', 'STEP', 'RECIPE', 'Time'], ['PROD1', 'CP1', 'R', 1],
                             ['PROD1', 'BAKE', '210C24H', 24], ['PROD1', 'CP2', 'R', 1]]),
            ('生产Lot', [['LotID', 'PPN', 'Platform', 'Wafer Qty', 'Release Time'],
                         ['MES000123', 'PROD1', 'CP-A', 3, day]]),
        ]
        with tempfile.TemporaryDirectory() as directory, patch.object(server_core, 'production_mode', return_value=True):
            workbook = Path(directory) / 'input.xlsx'
            write_workbook(workbook, tables)
            source = config['dataSource']
            source.update(path=str(workbook), month='2026-12',
                          sheetMap={k: source['sheetMap'][k] for k in ('mps', 'eqp', 'cards', 'flow')})
            data = server_core.build_payload(config=config)
            self.assertEqual(data['lots'][0][:5], ['MES000123', 'PROD1', 'CP-A', 3, day])
            self.assertEqual(data['meta']['lotSizing'], 'actual')
            self.assertEqual(data['planIssues'], [])
            self.assertEqual(data['cardType']['CARD1'], 'CP-A')
            self.assertNotIn('explicitCardTypes', data)
            self.assertEqual(data['bakeResources'], {'machines': 1, 'chambers': 4, 'ids': ['OV-1']})
            config['scheduling'] = {'cardType': {'CARD1': 'CP-B'}}
            declared = server_core.build_payload(config=config)
            self.assertEqual(declared['explicitCardTypes'], {'CARD1': 'CP-B'})
            config['scheduling'] = {'bakeResources': {'machines': 1, 'chambers': 5}}
            with self.assertRaisesRegex(ValueError, '4 个物理腔体'):
                server_core.build_payload(config=config)

            # Without equipment IDs from the workbook, the configured count is the usable capacity.
            eqp_rows = tables[1][1]
            eqp_rows.pop()
            write_workbook(workbook, tables)
            for usable in (1, 4):
                config['scheduling']['bakeResources']['chambers'] = usable
                loaded = server_core.build_payload(config=config)
                self.assertEqual(loaded['bakeResources']['chambers'], usable)
            config['scheduling']['bakeResources']['chambers'] = 5
            with self.assertRaisesRegex(ValueError, '4 个物理腔体'):
                server_core.build_payload(config=config)

    def test_production_index_validates_script_and_stylesheet_archive_entries(self):
        html = b'<link rel="stylesheet" href="assets/styles.css">\r\n<script src="assets/main.js"></script>\r\n'
        files = {'Testing/frontend/assets/styles.css', 'Testing/frontend/assets/main.js'}
        check_assets(html, files)
        with self.assertRaisesRegex(ValueError, 'assets/main.js'):
            check_assets(html, files - {'Testing/frontend/assets/main.js'})

    def test_blank_production_configuration_returns_import_status(self):
        with patch.object(server_core, 'production_mode', return_value=True), patch.object(
                server_core, 'load_config', return_value={'dataSource': {'path': '', 'month': ''}}):
            result = server_core.configured_payload()
        self.assertTrue(result['importRequired'])
        self.assertEqual((result['mps'], result['lots'], result['meta']['month']), ([], [], ''))

    def test_production_enables_lot_delivery_repair_after_existing_cp_trials(self):
        settings = server_core.PRODUCTION_OPTIONS
        self.assertEqual((settings['algorithm'], settings['seed'], settings['evaluationBudget']), ('ga', 73129, 16))
        self.assertTrue(settings['gaCp1DeadlineRefinement'])
        self.assertTrue(settings['gaLotDeliveryRepair'])
        self.assertTrue(settings['gaLotSuffixCardRepair'])
        self.assertTrue(settings['gaLotFinalCpRepair'])
        self.assertTrue(settings['gaLotSameStateBackfill'])
        self.assertTrue(settings['gaCriticalFinishCardReuse'])
        self.assertTrue(settings['gaSameProductFinalCpSwap'])

    def test_production_dispatch_and_diagnostics_enforce_explicit_card_type(self):
        data = {
            'meta': {'start': '2026-09-01', 'days': 30},
            'mps': [{'ppn': 'P', 'platform': 'A', 'mps': 25}],
            'eqp': [{'id': 'M1', 'type': 'A', 'status': 'RUN', 'card': '', 'cardEmpty': True},
                    {'id': 'M2', 'type': 'B', 'status': 'RUN', 'card': 'C1'},
                    {'id': 'OVEN-1', 'type': 'OVEN', 'status': 'RUN'}],
            'recipes': [{'recipe': 'R', 'cards': ['C1', 'C2']}],
            'flows': {'P': [['CP1', 'R', 10], ['BAKE', '210C24H', None], ['CP2', 'R', 20]]},
            'lots': [['L0', 'P', 'A', 25, '2026-09-01', 'W1', '2026-09-07', '2026-10-01', 1]],
            'pm': [], 'borrow': [], 'wip': [], 'weekly': [], 'constraints': [],
            'bakeResources': {'machines': 1, 'chambers': 1, 'ids': ['OVEN-1']},
            'cardType': {'C1': 'B'},
        }

        class Response:
            def _json(self, payload, status=200):
                return payload, status

        with patch.object(server, 'production_mode', return_value=True):
            complete_capacity = dict(data, bakeResources={**data['bakeResources'], 'chambers': 4})
            modeled, status = server.Handler.schedule(Response(), {'data': complete_capacity})
            self.assertEqual(status, 200)
            self.assertEqual([c['id'] for c in modeled['result']['chambers']], ['OVEN-1-C%d' % n for n in range(1, 5)])
            over_capacity = dict(data, bakeResources={**data['bakeResources'], 'chambers': 5})
            with self.assertRaisesRegex(ValueError, '4 个物理腔体'):
                server.Handler.schedule(Response(), {'data': over_capacity})
            with self.assertRaisesRegex(ValueError, '4 个物理腔体'):
                server.run_schedule(over_capacity, {'algorithm': 'greedy'})
            old, status = server.Handler.schedule(Response(), {'data': data})
            self.assertEqual(status, 200)
            self.assertEqual({(task['machine'], task['card']) for task in old['result']['cpTasks']}, {('M1', 'C1')})
            restricted = dict(data, explicitCardTypes={'C1': 'B'})
            allowed, status = server.Handler.schedule(Response(), {'data': restricted})
            self.assertEqual(status, 200)
            self.assertEqual({(task['machine'], task['card']) for task in allowed['result']['cpTasks']}, {('M1', 'C2')})
            self.assertNotIn('R08', {row['code'] for row in inspect_run({'input': restricted, 'result': allowed['result']})[0]})
            findings, _ = inspect_run({'input': restricted, 'result': old['result']})
            self.assertEqual(next(row for row in findings if row['code'] == 'R08')['count'], 2)
            self.assertNotEqual(allowed['result']['changeovers']['inputSha256'], old['result']['changeovers']['inputSha256'])
            missing = copy.deepcopy(restricted)
            missing['recipes'][0]['cards'] = ['C1']
            unscheduled, status = server.Handler.schedule(Response(), {'data': missing})
            self.assertEqual(status, 200)
            self.assertEqual(unscheduled['result']['cpTasks'], [])
            self.assertIn('符合明确针卡 TYPE 声明', unscheduled['result']['lots'][0]['unscheduledReason'])


if __name__ == '__main__':
    unittest.main()
