import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest
import urllib.error
import urllib.request

from production_case import ROOT, WORKBOOK, case_config
from server_core import (build_payload, load_config, merge_mps,
                         validate_schedule)


class ConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_payload(config=case_config())

    def test_wip_is_validated_without_writing_workbook(self):
        d = copy.deepcopy(self.data)
        d['wip'] = [{'lotId': d['lots'][0][0], 'eqp': ''}]
        validate_schedule(d)
        d['wip'].append(d['wip'][0].copy())
        with self.assertRaises(ValueError):
            validate_schedule(d)

    def test_duplicate_machine_and_wrong_card_type_are_rejected(self):
        d = copy.deepcopy(self.data)
        d['eqp'].append(d['eqp'][0].copy())
        with self.assertRaises(ValueError):
            validate_schedule(d)
        d = copy.deepcopy(self.data)
        d['mps'][0]['platform'] = 'WRONG'
        with self.assertRaises(ValueError):
            validate_schedule(d)

    def test_duplicate_lot_id_rows_are_allowed(self):
        d = copy.deepcopy(self.data)
        first = d['lots'][0]
        d['lots'].append(list(first))
        d['mps'][0]['mps'] += first[3]
        validate_schedule(d)

    def test_duplicate_mps_rows_are_merged_by_ppn_prefix(self):
        d = copy.deepcopy(self.data)
        first = d['mps'][0]
        total = first['mps']
        first['ppn'] = str(first['ppn']) + '-1'
        first['mps'] = total // 2
        d['mps'].append({'platform': 'E2', 'ppn': 'PPN01-2',
                         'mps': total - total // 2})
        merged = next(m for m in merge_mps(d['mps'])
                      if m['ppn'] == 'PPN01')
        self.assertEqual(merged['mps'], total)
        self.assertEqual(merged['platform'], 'E1;E2')
        validate_schedule(d)

    def test_merge_mps_sums_identical_orders(self):
        merged = merge_mps([
            {'platform': 'CP-A', 'ppn': 'P-1', 'mps': 500},
            {'platform': 'CP-A', 'ppn': 'P-2', 'mps': 500},
            {'platform': 'CP-B', 'ppn': 'P-3', 'mps': 250},
        ])
        self.assertEqual(merged, [
            {'platform': 'CP-A;CP-B', 'ppn': 'P', 'mps': 1250}])

    def test_bad_mapped_column_is_rejected(self):
        c = case_config()
        c['fieldMap']['MPS']['ppn'] = 'NonexistentColumn'
        with self.assertRaisesRegex(ValueError, '字段映射不存在') as error:
            build_payload(config=c)
        self.assertIn('实际表头：Platform、PPN、MPS', str(error.exception))

    def test_missing_lot_and_weekly_sheets_generate_plan_lots(self):
        from unittest.mock import patch
        from build_data import read_workbook

        workbook = [(name, rows) for name, rows in read_workbook(WORKBOOK)
                    if name not in ('Lot明细', '周目标')]
        with patch('server_core.read_workbook', return_value=workbook):
            data = build_payload(config=case_config())
        self.assertEqual(data['weekly'], [])
        self.assertEqual(data['meta']['lotSizing'], 'default-25-tail')
        self.assertEqual(sum(l[3] for l in data['lots']), sum(m['mps'] for m in data['mps']))
        self.assertTrue(all(1<=lot[3]<=25 for lot in data['lots']))

    def test_overlapping_wip_card_is_rejected(self):
        d = copy.deepcopy(self.data)
        e = d['eqp'][0]
        d['wip'] = [dict(lotId=r[0], eqp=e['id'], card=e['card'],
                         start='2026-09-01T00:00:00+08:00', end='2026-09-01T10:00:00+08:00')
                    for r in d['lots'][:2]]
        with self.assertRaises(ValueError):
            validate_schedule(d)

    def test_api_preview_save_reload_and_failure_are_atomic(self):
        workbook = WORKBOOK
        before = hashlib.sha256(workbook.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'xmc-cp.json'
            config.write_text(json.dumps({'dataSource': {'path': str(workbook), 'month': '2026-09'}}))
            server = subprocess.Popen(
                [sys.executable, '-B', str(ROOT / 'run.py')], stdout=subprocess.PIPE, encoding='utf-8',
                env=dict(os.environ, CONFIG=str(config), HOST='127.0.0.1', PORT='0'))

            def post(path, data, origin=None):
                headers = {'Content-Type': 'application/json'}
                if origin:
                    headers['Origin'] = origin
                request = urllib.request.Request(base + path, json.dumps(data).encode(), headers)
                with urllib.request.urlopen(request) as response:
                    return json.load(response)

            try:
                base = next(line.split('open:', 1)[1].strip() for line in server.stdout if 'open:' in line)
                update = {'scheduling': {'bakeResources': {'machines': 9, 'chambers': 2}}}
                original = config.read_bytes()
                preview = post('/api/preview', update)
                self.assertEqual(preview['data']['bakeResources']['machines'], 7)
                self.assertEqual(config.read_bytes(), original)
                upload = urllib.request.Request(base + '/api/uploads', workbook.read_bytes(),
                    {'Content-Type': 'application/octet-stream', 'X-Filename': 'reference.xlsx'})
                with urllib.request.urlopen(upload) as response:
                    uploaded = json.load(response)
                self.assertEqual(Path(uploaded['path']).read_bytes(), workbook.read_bytes())
                self.assertIn('MPS', uploaded['sheets'])
                self.assertEqual(config.read_bytes(), original)
                data = preview['data']
                self.assertEqual(data['meta']['source'], workbook.name)
                self.assertEqual(data['meta']['lotSizing'], 'actual')
                self.assertEqual(len(data['lots']), 463)
                self.assertTrue(data['strictMonthlyCompletion'] and data['waferResume'])
                self.assertEqual(data['bakeBatchWaferLimit'], 50)
                scheduled = post('/api/schedule', {'data': data, 'options': {}})
                self.assertTrue(scheduled['ok'])
                result = scheduled['result']
                self.assertTrue(result['cached'])
                self.assertIn(result['status'], ('FEASIBLE', 'OPTIMAL'))
                self.assertEqual(result['optimization']['algorithm'], 'cp-sat')
                self.assertEqual(result['productionAudit']['hardViolations'], [])
                self.assertEqual(result['metrics']['totalLots'], len(data['lots']))
                self.assertEqual(result['metrics']['completedWafers'], 11575)
                self.assertEqual(result['metrics']['completedWafers'],
                                 sum(p['completed'] for p in result['productStats']))
                # Check the live audit in the service's OR-Tools environment.
                with urllib.request.urlopen(base + '/api/runs') as response:
                    report = json.load(response)['runs'][0]
                self.assertEqual(report['completed'], 11575)
                self.assertFalse([f for f in report['findings'] if f['code'].startswith('R')])
                # A changed plan must go through a real solve, never reuse the full workbook's result.
                small = copy.deepcopy(data)
                small['lots'] = data['lots'][:1]
                small['mps'] = [dict(data['mps'][0], mps=data['lots'][0][3])]
                small.update(pm=[], borrow=[], weekly=[])
                solved = post('/api/schedule', {'data': small, 'options': {'timeLimitSeconds': 10}})['result']
                self.assertFalse(solved['cached'])
                self.assertEqual(solved['score']['completedWafers'], 25)
                self.assertNotEqual(solved['inputSha256'], result['inputSha256'])
                self.assertTrue(post('/api/schedule', {'data': small})['result']['cached'])
                reserved = post('/api/oracle/config', {'host': 'db.internal', 'port': 1521,
                    'service': 'MES', 'user': 'readonly', 'passwordEnv': 'ORACLE_PASSWORD', 'views': {'mps': 'MES.V_MPS'}})
                self.assertEqual(reserved['status'], 'reserved')
                self.assertEqual(load_config(str(config))['oracle']['service'], 'MES')
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post('/api/oracle/config', {'password': 'must-not-persist'})
                error.exception.close()
                saved = post('/api/config', update)
                self.assertTrue(saved['ok'])
                with urllib.request.urlopen(base + '/api/data') as response:
                    self.assertEqual(json.load(response)['lots'], data['lots'])
                persisted = config.read_bytes()
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post('/api/config', {'scheduling': {'eqp': [{'id': '', 'type': 'E1'}]}})
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
                self.assertEqual(config.read_bytes(), persisted)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post('/api/config', update, 'https://example.invalid')
                self.assertEqual(error.exception.code, 403)
                error.exception.close()
                with urllib.request.urlopen(base + '/') as response:
                    html = response.read().decode()
                self.assertIn('assets/js/configuration.js', html)
                self.assertNotIn('assets/data.js', html)
                self.assertNotIn('assets/js/resources.js', html)
                report = post('/api/runs', {'input': saved['data'], 'options': {},
                    'result': None, 'error': 'test failure', 'trigger': '测试'})['report']
                self.assertEqual(report['findings'][0]['code'], 'S01')
                with urllib.request.urlopen(base + '/api/runs') as response:
                    runs = json.load(response)['runs']
                self.assertEqual(runs[0]['id'], report['id'])
            finally:
                server.terminate()
                server.wait(timeout=10)
                server.stdout.close()
        self.assertEqual(hashlib.sha256(workbook.read_bytes()).hexdigest(), before)


if __name__ == '__main__':
    unittest.main()
