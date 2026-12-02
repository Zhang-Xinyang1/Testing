import json
from pathlib import Path
import sqlite3
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'backend'))

from exact_proof_queue import classify, initialize, show, split


class TestProofQueue(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.settings = dict(objective='monthlyChangeovers', allMonthly=True, timeQuantumUs=1000)
        initialize(self.db, self.settings)

    def test_persistent_binary_cover_and_undecided_leaf(self):
        decision = dict(kind='cp-machine', lotKey='DEMO', opIndex=0, machine='CP-1')
        split(self.db, 'root', decision)
        report = show(self.db)
        self.assertEqual(report['outcome'], 'open')
        self.assertEqual([leaf['path'][0] for leaf in report['leaves']], [
            dict(decision=decision, positive=False), dict(decision=decision, positive=True),
        ])
        self.db.execute("UPDATE nodes SET outcome = 'model-infeasible' WHERE id = 'root/0'")
        self.assertEqual(show(self.db)['outcome'], 'open')
        self.db.execute("UPDATE nodes SET outcome = 'model-infeasible' WHERE id = 'root/1'")
        self.assertIn('awaits-coverage-and-independent-review', show(self.db)['outcome'])
        self.db.execute("DELETE FROM nodes WHERE id = 'root/1'")
        with self.assertRaisesRegex(ValueError, 'both complementary paths'):
            show(self.db)

    def test_only_matching_exact_outcomes_are_recorded(self):
        path = [dict(decision=dict(kind='lot-in-month', lotKey='DEMO'), positive=True)]
        result = dict(mode='full', proofPartition=path, allMonthly=True, modelTimeQuantumUs=1000,
                      strictImprovement=dict(objective='monthlyChangeovers'), schedule=None,
                      stages=[dict(objective='monthlyChangeovers', status='INFEASIBLE')])
        self.assertEqual(classify(result, path, self.settings), 'model-infeasible')
        self.assertIsNone(classify(result, [], self.settings))
        self.assertIsNone(classify(dict(result, modelTimeQuantumUs=1), path, self.settings))
        self.assertIsNone(classify(dict(result, stages=[dict(objective='monthlyChangeovers', status='UNKNOWN')]),
                                   path, self.settings))

    def test_recipe_type_split_preserves_lot_symmetry_and_covers_both_outcomes(self):
        decision = dict(kind='recipe-type-used', recipe='R1', machineType='CP-B')
        with self.assertRaisesRegex(ValueError, 'monthly type-cover'):
            split(self.db, 'root', decision)
        settings = dict(self.settings, lotSymmetry=True, monthlyTypeCoverRegions=[['CP-A'], ['CP-B']])
        self.db.execute('UPDATE settings SET value = ?', (json.dumps(settings),))
        self.db.commit()
        split(self.db, 'root', decision)
        self.assertEqual([leaf['path'] for leaf in show(self.db)['leaves']], [
            [dict(decision=decision, positive=False)], [dict(decision=decision, positive=True)]])

    def test_full_type_leaf_solves_under_its_own_branch(self):
        from test_exact_scheduler import ortools

        if ortools is None:
            self.skipTest('install requirements-exact.txt to exercise the CP-SAT partition model')
        from exact_scheduler import solve_exact
        from test_exact_weighted_type_cover import REGIONS, two_types

        decision = dict(kind='recipe-type-used', recipe='R1', machineType='CP-B')
        for positive, expected in ((False, 'M0'), (True, 'M1')):
            with self.subTest(positive=positive):
                data = two_types()
                for row in data['lots']:
                    row.extend(['W1', '2026-09-01', '2026-09-01', 1])
                result = solve_exact(data, wall_seconds=5, all_monthly=True, monthly_changeover_cap=1,
                                     monthly_type_regions=REGIONS, lot_symmetry=True, compact_cards=True,
                                     partition=[dict(decision=decision, positive=positive)])
                self.assertEqual(result['monthlyTypeCover']['jointProfilesBeforePartition'], 2)
                self.assertEqual(result['monthlyTypeCover']['jointProfiles'], 1)
                self.assertEqual(result['stages'][0]['status'], 'OPTIMAL')
                self.assertEqual(result['schedule']['cpTasks'][0]['machine'], expected)

    def test_full_type_leaf_replays_typed_card_capacity_before_pruning(self):
        from test_exact_scheduler import ortools

        if ortools is None:
            self.skipTest('install requirements-exact.txt to exercise the CP-SAT partition model')
        from exact_scheduler import solve_exact
        from test_exact_profile_anchor_certificate import REGIONS, fixture

        data = fixture()
        data['flows']['L2'][0][2] = 800
        for row in data['lots']:
            row.extend(['W1', '2026-09-01', '2026-09-01', 1])
        for recipe in data['recipes']:
            recipe['cards'].append('Link')
        result = solve_exact(data, wall_seconds=5, all_monthly=True, monthly_changeover_cap=1,
                             monthly_type_regions=REGIONS, monthly_type_card_capacity=True)
        local = result['monthlyTypeCover']['typedCardCapacity']
        self.assertEqual((local['globallyExcludedProfiles'], local['branchProfilesBefore'], local['branchProfilesAfter']),
                         (1, 1, 0))
        self.assertEqual(result['stages'][0]['status'], 'INFEASIBLE')

    def test_prefix_proof_results_are_bound_to_their_cover_and_witnesses_need_replay(self):
        path = [dict(decision=dict(kind='lot-in-month', lotKey='DEMO'), positive=True)]
        settings = dict(self.settings, modelDomain='prefix', allMonthly=False, prefixMonthlyWindows=True,
                        objective='completedWafers', cpEncoding='lazy', bakeEncoding='sorted')
        replay = dict(proofPartition=path, modelTimeQuantumUs=1000, cpEncoding='lazy', bakeEncoding='sorted',
                      boundScope='extendible-production-prefix-with-accepted-calendars', strictTarget=4,
                      timing=dict(monthlyWindows={}), prefix=None,
                      stage=dict(objective='completedWafers', status='INFEASIBLE'))
        self.assertEqual(classify(replay, path, settings), 'model-infeasible')
        self.assertIsNone(classify(replay, [], settings))
        self.assertIsNone(classify(dict(replay, strictTarget=None), path, settings))
        witness = dict(replay, stage=dict(objective='completedWafers', status='FEASIBLE'), prefix={'lots': []})
        self.assertEqual(classify(witness, path, settings), 'prefix-witness')

    def test_both_start_branches_on_a_coarse_grid(self):
        try:
            from exact_scheduler import solve_exact
        except ModuleNotFoundError as issue:
            if issue.name != 'ortools':
                raise
            self.skipTest('install requirements-exact.txt to exercise the CP-SAT partition model')
        fixture = json.loads((ROOT / 'examples/exact-small.json').read_text(encoding='utf-8'))
        reference = solve_exact(fixture, wall_seconds=8, all_monthly=True)
        task = reference['schedule']['cpTasks'][0]
        # The cut need not be on the solver grid, and changing a partition
        # must not change that grid or omit its first allowed tick.
        decision = dict(kind='cp-start-before', lotKey=task['lotKey'], opIndex=task['opIndex'],
                        timestampMs=task['start'] + 1)
        values = []
        for positive in (True, False):
            result = solve_exact(fixture, wall_seconds=8, all_monthly=True,
                                 partition=[dict(decision=decision, positive=positive)])
            self.assertEqual(result['modelTimeQuantumUs'], reference['modelTimeQuantumUs'])
            self.assertEqual(result['timeAnchorQuantumUs'], 1000)
            self.assertIsNotNone(result['schedule'])
            op = next(row for row in result['schedule']['cpTasks']
                      if (row['lotKey'], row['opIndex']) == (task['lotKey'], task['opIndex']))
            self.assertEqual(op['start'] < decision['timestampMs'], positive)
            values.append(result['rank'])
        self.assertEqual(max(values), reference['rank'])
        shifted = json.loads(json.dumps(fixture))
        shifted['lots'][0][4] = '2026-09-02 00:00:00'
        target = solve_exact(shifted, wall_seconds=8)['schedule']
        projected = solve_exact(shifted, wall_seconds=8, hint=target, mode='fixed-order-calendar',
                                resource_order_template=reference['schedule'])
        self.assertIsNotNone(projected['schedule'])
        self.assertEqual(projected['inputSha256'], target['changeovers']['inputSha256'])
        self.assertEqual(projected['resourceTemplateInputSha256'], reference['inputSha256'])
        from diagnostics import inspect_run
        from scheduler import parse_date

        findings, wafers = inspect_run({'input': shifted, 'result': projected['schedule']})
        self.assertFalse([row for row in findings if row['code'].startswith('R')])
        self.assertEqual(wafers, projected['rank'][0])
        self.assertGreaterEqual(min(row['blockStart'] for row in projected['schedule']['cpTasks']
                                    if row['lotKey'] == 'LOT-000001'), parse_date(shifted['lots'][0][4]))
        kept = ('LOT-000001', 0)
        joined = solve_exact(shifted, wall_seconds=8, hint=target, mode='fixed-order-calendar',
                             resource_order_template=reference['schedule'], fixed_template_operations=[kept])
        self.assertEqual(joined['fixedTemplateOperations'], 1)
        for field in ('blockStart', 'start', 'end'):
            expected = next(row[field] for row in target['cpTasks'] if (row['lotKey'], row['opIndex']) == kept)
            self.assertEqual(next(row[field] for row in joined['schedule']['cpTasks']
                                  if (row['lotKey'], row['opIndex']) == kept), expected)
        reopened = solve_exact(shifted, wall_seconds=8, hint=target, mode='neighborhood',
                               neighborhood_flexible_calendar=True, neighborhood_size=1,
                               resource_order_template=reference['schedule'])
        self.assertEqual(reopened['templateReleaseImpactLots'], 1)
        findings, wafers = inspect_run({'input': shifted, 'result': reopened['schedule']})
        self.assertFalse([row for row in findings if row['code'].startswith('R')])
        self.assertEqual(wafers, reopened['rank'][0])
        selected = solve_exact(shifted, wall_seconds=8, hint=target, mode='neighborhood',
                               neighborhood_flexible_calendar=True,
                               resource_order_template=reference['schedule'],
                               neighborhood_selection={'cp': [], 'bake': [], 'pmIds': [], 'borrowIds': []})
        self.assertEqual(selected['rank'], projected['rank'])
        group = dict(kind='cp-machine-in', lotKey=task['lotKey'], opIndex=task['opIndex'],
                     machines=['DEMO-CP-01'])
        ranks = []
        for positive in (True, False):
            leaf = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy',
                               partition=[dict(decision=group, positive=positive)])
            chosen = next(row for row in leaf['schedule']['cpTasks']
                          if (row['lotKey'], row['opIndex']) == (task['lotKey'], task['opIndex']))
            self.assertEqual(chosen['machine'] in group['machines'], positive)
            ranks.append(leaf['rank'])
        self.assertEqual(max(ranks), reference['rank'])
        snapshots = []
        refined = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy',
                              record_model_digest=True, save_refinements=snapshots.append)
        self.assertEqual(refined['rank'], reference['rank'])
        self.assertTrue(refined['optimal'])
        self.assertTrue(all(row['relaxationRounds'][-1]['missingArcs'] == 0 for row in refined['stages']))
        self.assertTrue(all(len(row['modelProtoSha256']) == 64 for row in refined['stages']))
        self.assertTrue(snapshots)
        self.assertEqual([len(snapshot) for snapshot in snapshots], sorted(map(len, snapshots)))
        for kind in ('processing', 'setup'):
            with self.subTest(capacity_cuts=kind):
                strengthened = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy',
                                           hint=reference['schedule'], capacity_cut_mode=kind)
                self.assertEqual(strengthened['rank'], reference['rank'])
                self.assertGreater(strengthened['monthlyRecipeBoundMachines'], 0)
                self.assertGreater(strengthened['capacityCuts']['machine_rows'], 0)
        replay = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy',
                             cp_refinements=snapshots[-1], bake_encoding='pooled', solver_presolve='light')
        self.assertEqual(replay['rank'], reference['rank'])
        self.assertTrue(all(row['presolveMode'] == 'light' for row in replay['stages']))
        sorted_bake = solve_exact(fixture, wall_seconds=8, all_monthly=True, hint=reference['schedule'],
                                  cp_encoding='lazy', bake_encoding='sorted')
        self.assertEqual(sorted_bake['rank'], reference['rank'])
        self.assertGreater(sorted_bake['bakePools']['pooledOptions'], 0)
        challenge = solve_exact(fixture, wall_seconds=8, hint=refined['schedule'], all_monthly=True,
                                strict_improve='monthlyChangeovers', cp_encoding='lazy')
        self.assertEqual(challenge['stages'][0]['status'], 'INFEASIBLE')
        self.assertIsNone(challenge['schedule'])
        cold = solve_exact(fixture, wall_seconds=8, all_monthly=True,
                           strict_reference=refined['schedule'], strict_improve='monthlyChangeovers',
                           cp_encoding='lazy')
        self.assertEqual(cold['strictImprovement'], challenge['strictImprovement'])
        self.assertEqual(cold['hintedVariables'], 0)
        linked = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy', lazy_link_seconds=2,
                             cp_refinements=snapshots[-1])
        self.assertEqual(linked['rank'][0], reference['rank'][0])
        self.assertEqual([(row['status'], row['bound']) for row in linked['stages']], [('FEASIBLE', None)])
        fallback = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy', lazy_link_seconds=1e-9,
                               cp_refinements=snapshots[-1])
        self.assertEqual(fallback['rank'][0], reference['rank'][0])
        self.assertEqual(fallback['stages'][0]['searchObjectives'], ['linkedCpPredecessors', 'feasibility'])
        fixture['recipes'][0]['cards'].append('CARD-A-ALIAS')
        fixture['cardSetupMinutes']['CARD-A-ALIAS'] = fixture['cardSetupMinutes']['CARD-A']
        compact = solve_exact(fixture, wall_seconds=8, all_monthly=True, cp_encoding='lazy',
                              bake_encoding='pooled', compact_cards=True)
        self.assertEqual(compact['rank'][0], reference['rank'][0])
        self.assertEqual(compact['cardDominance']['removedModels'], 1)
        self.assertEqual([stage['objective'] for stage in compact['stages']], ['completedWafers'])
        fixture['recipes'][0]['cards'].pop()
        del fixture['cardSetupMinutes']['CARD-A-ALIAS']
        lot = dict(kind='lot-in-month', lotKey='LOT-000001')
        for positive, windows in ((True, 3), (False, 0)):
            challenge = solve_exact(fixture, wall_seconds=8, hint=refined['schedule'],
                                    strict_improve='monthlyChangeovers', cp_encoding='lazy',
                                    partition=[dict(decision=lot, positive=positive)])
            self.assertEqual(challenge['routeWindowOperations'], windows)
            self.assertEqual(challenge['stages'][0]['status'], 'INFEASIBLE')

    def test_explicit_neighborhood_can_render_after_the_primary(self):
        try:
            from exact_scheduler import solve_exact
        except ModuleNotFoundError as issue:
            if issue.name != 'ortools':
                raise
            self.skipTest('install requirements-exact.txt to exercise the CP-SAT neighborhood')
        fixture = json.loads((ROOT / 'examples/exact-small.json').read_text(encoding='utf-8'))
        fixture['borrow'] = [{'eqp': 'DEMO-CP-01', 'date': '2026-09-01', 'hours': 0.5}]
        reference = solve_exact(fixture, wall_seconds=8)
        choice = dict(cp=[], bake=[], pmIds=[], borrowIds=[], allowBorrowGrace=False)
        result = solve_exact(fixture, wall_seconds=8, hint=reference['schedule'], mode='neighborhood',
                             neighborhood_flexible_calendar=True, neighborhood_selection=choice,
                             primary_only=True)
        self.assertEqual([stage['objective'] for stage in result['stages']], ['completedWafers'])
        self.assertEqual(result['rank'][0], reference['rank'][0])
        self.assertEqual(result['schedule']['borrows'][0]['start'], reference['schedule']['borrows'][0]['start'])
        self.assertEqual(result['neighborhood']['explicitSelection'], choice)
