import copy
import unittest
from unittest.mock import patch

from production_case import WORKBOOK, case_config
from server_core import (build_payload, mapped_column, parse_datetime, route_patterns,
                         validate_schedule)
from build_data import read_workbook, clean_rows


class CaseRelationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_payload(config=case_config())
        cls.field_map = cls.data['fieldMap']
        cls.sheets = {name: clean_rows(rows)[1] for name, rows in read_workbook(WORKBOOK)}

    def test_counts_and_need_units(self):
        d = self.data
        self.assertEqual(len(d['mps']), 35)
        self.assertEqual(sum(m['mps'] for m in d['mps']), 11575)
        self.assertEqual(len(d['lots']), 463)
        self.assertEqual(sum(lot[3] for lot in d['lots']), 11575)
        self.assertEqual(d['meta']['mpsUnit'], 'wafer')
        self.assertEqual(d['meta']['lotSizing'], 'actual')
        self.assertEqual(len(d['borrow']), 200)
        self.assertEqual(len(d['pm']), 22)

    def test_lot_wafer_bounds_and_product_totals_are_enforced(self):
        for invalid in (0,26,1.5,None):
            d=copy.deepcopy(self.data);d['lots'][0][3]=invalid
            with self.assertRaisesRegex(ValueError,'wafer'):
                validate_schedule(d)
        d=copy.deepcopy(self.data);d['lots'][0][3]-=1
        with self.assertRaisesRegex(ValueError,'合计'):
            validate_schedule(d)

    def test_actual_lot_sizes_override_full_25_assumption(self):
        cfg=case_config()
        cfg['dataSource']['sheetMap']['lots']='Lot明细'
        cfg['fieldMap']['Lot明细']={'lotId':'LotID','ppn':'PROD','wafer':'Wafer Qty'}
        rows=[['LotID','PROD','Wafer Qty']]
        for m in self.data['mps']:
            sizes=[l[3] for l in self.data['lots'] if l[1]==m['ppn']]
            if m['ppn']=='PPN01':sizes=[10,15]+sizes[1:]
            rows.extend([[m['ppn']+'-A'+str(i),m['ppn'],q] for i,q in enumerate(sizes)])
        workbook = [(name, rows if name == 'Lot明细' else original)
                    for name, original in read_workbook(WORKBOOK)]
        with patch('server_core.read_workbook',return_value=workbook):
            actual=build_payload(config=cfg)
        self.assertEqual(actual['meta']['lotSizing'],'actual')
        self.assertEqual([l[3] for l in actual['lots'] if l[1]=='PPN01'][:2],[10,15])
        self.assertEqual(sum(l[3] for l in actual['lots']),11575)
        self.assertEqual(len(actual['lots']),len(self.data['lots'])+1)

    def test_lot_id_prefix_and_duplicate_rows_are_accepted(self):
        cfg=case_config()
        cfg['dataSource']['sheetMap']['lots']='Lot明细'
        cfg['fieldMap']['Lot明细']={'lotId':'LotID','wafer':'Wafer Qty'}
        rows=[['LotID','Wafer Qty']]
        for index,lot in enumerate(self.data['lots']):
            lot_id=lot[0]+'-V1'
            if index==1:
                lot_id=self.data['lots'][0][0]+'-V1'
            rows.append([lot_id,lot[3]])
        workbook = [(name, rows if name == 'Lot明细' else original)
                    for name, original in read_workbook(WORKBOOK)]
        with patch('server_core.read_workbook',return_value=workbook):
            actual=build_payload(config=cfg)
        self.assertEqual(actual['meta']['lotSizing'],'actual')
        self.assertEqual(sum(l[3] for l in actual['lots']),11575)
        self.assertEqual(len({l[0] for l in actual['lots']}),len(actual['lots'])-1)
        self.assertTrue(all(l[1]==l[0].split('-',1)[0] for l in actual['lots']))

    def test_current_header_mapping_matches_workbook(self):
        headers = {s['name']: s['fields'] for s in self.data['sheetSummary']}
        for sheet, field, actual in [('针卡', 'cards', 'ProbeCard List'),
                                     ('测试flow&工时', 'time', 'TIME'), ('PM计划', 'eqp', 'EQPID')]:
            self.assertEqual(mapped_column(headers[sheet], self.field_map[sheet][field]), actual)

    def test_relaxed_header_and_number_matching(self):
        cfg = case_config()
        cfg['fieldMap']['MPS']['ppn'] = ['PPN', '产品编号']
        workbook = dict(read_workbook(WORKBOOK))
        workbook['MPS'][0][1] = '产品编号'
        workbook['针卡'][0][1] = 'ProberCard List'
        workbook['测试flow&工时'][0][3] = 'time'
        workbook['PM计划'][0][0] = 'eqp_id'
        for row in workbook['MPS'][1:]:
            row[2] += ' wafer'
        for row in workbook['测试flow&工时'][1:]:
            if row[3]:
                row[3] += ' min'
        with patch('server_core.read_workbook', return_value=list(workbook.items())):
            data = build_payload(config=cfg)
        for key in ('mps', 'flows', 'pm', 'recipes'):
            self.assertEqual(data[key], self.data[key])

    def test_duplicate_mps_rows_are_summed_by_ppn(self):
        self.assertEqual(len(self.sheets['MPS']), 72)
        self.assertEqual(self.data['mps'][0], {'ppn': 'PPN01', 'mps': 800, 'platform': 'E1'})
        self.assertEqual(self.data['meta']['sourcePpns']['PPN01'],
                         ['PPN01-M01', 'PPN01-M02', 'PPN01-M03'])

    def test_parse_datetime_accepts_common_excel_text_formats(self):
        expected = parse_datetime('2026-09-01T00:00:00+08:00')
        for value in ('2026/9/1', '2026-9-1', '2026年9月1日',
                      '2026-09-01 00:00'):
            self.assertEqual(parse_datetime(value), expected)

    def test_five_cp_groups_and_28_chambers(self):
        cp=[e for e in self.data['eqp'] if 'OVEN' not in e['type']]
        self.assertEqual(len(cp), 32)
        self.assertEqual({e['type'] for e in cp}, {'E1', 'E2', 'E3', 'E4', 'E5'})
        self.assertEqual(len(self.data['bakeResources']['ids']),7)
        self.assertEqual(self.data['bakeResources']['chambers'],4)
        for m in self.data['mps']:
            self.assertTrue(set(m['platform'].split(';'))<={e['type'] for e in cp})

    def test_recipe_card_mapping_and_lot_totals(self):
        d=self.data
        self.assertEqual(len(d['recipes']), 69)
        self.assertEqual({c for r in d['recipes'] for c in r['cards']}, set(d['explicitCardTypes']))
        self.assertEqual(len(d['explicitCardTypes']), 40)
        self.assertTrue(all(1<=len(r['cards'])<=4 for r in d['recipes']))
        self.assertTrue(all(l[3] == int(l[3]) and 1<=l[3]<=25 for l in d['lots']))
        for m in d['mps']:
            self.assertEqual(sum(l[3] for l in d['lots'] if l[1]==m['ppn']),m['mps'])

    def test_route_preserves_source_rows_and_parses_recipe_times(self):
        time_field = 'TIME'
        for m in self.data['mps']:
            rows=[r for r in self.sheets['测试flow&工时'] if r['PROD']==m['ppn'] + '-F01']
            ops=self.data['flows'][m['ppn']]
            self.assertEqual([r['STEP'] for r in rows],[o[0] for o in ops])
            for row,op in zip(rows,ops):
                if op[0]=='BAKE':
                    self.assertIn(op[1],('210C24H','250C24H'));self.assertEqual(op[2],24);self.assertFalse(row[time_field])
                elif op[0]=='QTIME1':
                    self.assertIn(op[1],('7','14','28'));self.assertEqual(op[2],int(op[1]));self.assertFalse(row[time_field])
                else:
                    self.assertIn(op[1],{r['recipe'] for r in self.data['recipes']});self.assertGreater(op[2],0)

    def test_seven_configured_route_patterns_and_current_case_subset(self):
        expected = {
            ('CP1','BAKE','CP2','BAKE','CP3','QTIME1','CP4'),
            ('CP1','BAKE','CP2','QTIME1','CP3'),
            ('CP1','BAKE','CP2','QTIME1','CP3','CP4'),
            ('CP1','BAKE','CP2','BAKE','CP3','CP4','QTIME1'),
            ('CP1','BAKE','CP2'),
            ('CP1','BAKE','CP2','BAKE','CP3'),
            ('CP1','BAKE','CP2','CP3'),
        }
        self.assertEqual({tuple(p) for p in route_patterns()}, expected)
        actual={tuple(op[0] for op in ops) for ops in self.data['flows'].values()}
        self.assertTrue(actual <= expected)
        self.assertIn(('CP1','BAKE','CP2','CP3'), expected)
        self.assertTrue(all(op[0]!='QTIME' for ops in self.data['flows'].values() for op in ops))

    def test_seventh_route_is_accepted(self):
        d=copy.deepcopy(self.data)
        product=d['mps'][0]['ppn']
        route = d['flows'][product]
        d['flows'][product] = [op for op in route if op[0] != 'QTIME1']
        validate_schedule(d)

    def test_invalid_route_is_rejected_without_reordering(self):
        d=copy.deepcopy(self.data)
        product=d['mps'][0]['ppn']
        d['flows'][product][0],d['flows'][product][1]=d['flows'][product][1],d['flows'][product][0]
        with self.assertRaisesRegex(ValueError,'七种路线'):
            validate_schedule(d)

    def test_initial_installation_matches_recipe(self):
        candidates={r['recipe']:r['cards'] for r in self.data['recipes']}
        for e in self.data['eqp']:
            if e['recipe']:
                self.assertIn(e['card'], candidates[e['recipe']])

    def test_borrow_and_pm_references(self):
        ids={e['id'] for e in self.data['eqp']}
        for appointment in self.data['borrow'] + self.data['pm']:
            self.assertIn(appointment['eqp'], ids)
        self.assertTrue(all(.6 <= b['hours'] <= 24 for b in self.data['borrow']))
        self.assertEqual(self.data['planIssues'],[])

    def test_v3_business_sheets(self):
        self.assertEqual(set(self.sheets),{'MPS','EQP','针卡','测试flow&工时','借机计划','PM计划','约束条件',
                                          'Lot明细','周目标','算例参数'})

if __name__=='__main__':unittest.main()
