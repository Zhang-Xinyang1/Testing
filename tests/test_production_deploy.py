import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'tools')]
import server_core
from build_case import write_workbook
from build_production_package import check_assets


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
            config['scheduling'] = {'cardType': {'CARD1': 'CP-B'}}
            declared = server_core.build_payload(config=config)
            self.assertEqual(declared['explicitCardTypes'], {'CARD1': 'CP-B'})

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


if __name__ == '__main__':
    unittest.main()
