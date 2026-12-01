import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from cp_delivery import _apply_edit, advance_cp1_deadlines, merge_cp_campaigns
from cp_reassignment import ScheduleGraph
from final_cp_repair import repair_final_cp
from late_route_repair import LateRouteRepair
from lot_delivery_repair import RepairSearch, Slot, repair_lot_delivery
from same_product_final_swap import repair_same_product_swap
from scheduler import HOUR, MIN, gap, parse_date
from suffix_card_repair import SuffixCardRepair


def example(hours):
    start = parse_date('2026-09-01')
    machine = {'id': 'M', 'type': 'A', 'available': True, 'tasks': [], 'initialRecipe': 'R',
               'initialCard': 'R1', '_blocks': []}
    return {'start': start, 'monthEnd': start + hours * HOUR, 'wip': [], 'machines': [machine],
            'chambers': [], 'lots': [], 'data': {'eqp': [{'id': 'M'}]}}


def cp(ctx, lot_id, step, index, begin, duration, recipe='R', prior='R', machine=None):
    if machine is None:
        machine = ctx['machines'][0]
    prep = 4 * HOUR if recipe != prior else 0
    task = {'kind': 'cp', 'lotKey': lot_id, 'lotId': lot_id, 'prod': lot_id, 'opIndex': index, 'step': step,
            'duration': duration, 'blockStart': begin, 'start': begin + prep, 'end': begin + prep + duration,
            'type': machine['type'], 'machine': machine['id'], 'eqp': machine['id'], 'recipe': recipe, 'card': recipe + '1',
            'fromRecipe': prior, 'fromCard': prior + '1', 'setup': prep,
            'setupCategory': 'recipe-and-card' if prep else 'unchanged'}
    machine['tasks'].append(task)
    return task


def add_lot(ctx, *tasks):
    key = tasks[0]['lotKey']
    ctx['lots'].append({'id': key, 'key': key, 'prod': key, 'wafer': 25, 'release': '2026-09-01',
                        'routeTasks': list(tasks), 'allowedTypes': ['A'], 'complete': tasks[-1]['end']})


class CpDeliveryTests(unittest.TestCase):
    def test_same_product_swap_preserves_lot_identity_and_uses_actual_ready_and_processing_time(self):
        ctx = example(24)
        start = ctx['start']
        source = ctx['machines'][0]
        peer = dict(source, id='N', tasks=[], initialRecipe='S', initialCard='S1')
        limit = dict(source, id='Hold', tasks=[])
        ctx['machines'].extend((peer, limit))
        ctx['data']['eqp'].extend(({'id': 'N'}, {'id': 'Hold'}))
        large = cp(ctx, 'large', 'CP4', 0, start + 14 * HOUR, 7 * HOUR, 'S', 'R', source)
        small = cp(ctx, 'small', 'CP4', 0, start + 21 * HOUR, 4 * HOUR, 'S', 'S', peer)
        for task, ready, wafers in ((large, 14, 25), (small, 21, 14)):
            add_lot(ctx, task)
            ctx['lots'][-1].update(prod='same', wafer=wafers, release=f'2026-09-01T{ready:02}:00:00+08:00')
            task['prod'] = 'same'
        add_lot(ctx, cp(ctx, 'last', 'CP1', 0, start, 36 * HOUR, machine=limit))
        original = copy.deepcopy(ctx)
        self.assertFalse(repair_same_product_swap(ctx, gap, budget=1)['applied'])
        self.assertEqual(ctx, original)

        report = repair_same_product_swap(ctx, gap, budget=2)
        self.assertTrue(report['applied'], report)
        self.assertEqual(report['deliveryGainsByPpn'], {'same': 25})
        self.assertEqual(report['calibrationEvaluations'] + report['graphEvaluations'], 2)
        self.assertEqual((large['machine'], large['end'], large['duration']), ('N', start + 21 * HOUR, 7 * HOUR))
        self.assertEqual((small['machine'], small['end'], small['duration']), ('M', start + 29 * HOUR, 4 * HOUR))
        self.assertEqual(report['lostMonthLots'], [])

    def test_critical_finish_card_reuse_checks_strict_cutoff_without_a_bake(self):
        for processing_hours, allowed, applied in ((16, True, True), (17, True, False), (16, False, False)):
            with self.subTest(processing_hours=processing_hours, allowed=allowed):
                ctx = example(24)
                start = ctx['start']
                first = cp(ctx, 'target', 'CP2', 0, start, HOUR, 'X', 'R')
                last = cp(ctx, 'target', 'CP3', 1, first['end'], processing_hours * HOUR, 'Y', 'X')
                add_lot(ctx, first, last)
                ctx['recipeCards'] = {'X': ['X1', 'Y1'] if allowed else ['X1'], 'Y': ['Y1']}
                original = copy.deepcopy(ctx)

                report = repair_final_cp(ctx, gap, budget=2, critical_card_reuse=True)
                self.assertEqual(report['applied'], applied, report)
                self.assertEqual(report['calibrationEvaluations'], 1)
                self.assertEqual(report['criticalFinishCardReuse']['graphEvaluations'], int(applied))
                if applied:
                    self.assertEqual(report['solutionStage'], 'lot-critical-finish-card-reuse')
                    self.assertEqual((first['card'], first['setup'], last['setup'], last['end']),
                                     ('Y1', 4 * HOUR, 2 * HOUR, start + 23 * HOUR))
                    self.assertEqual(report['move']['adjustments'][0]['successorPreparationSavedMinutes'], 120)
                    self.assertEqual(report['deliveryGainsByPpn'], {'target': 25})
                else:
                    self.assertEqual(ctx, original)

    def test_same_state_finish_repairs_the_displaced_cp_with_real_outgoing_setup(self):
        ctx = example(48)
        start = ctx['start']

        def instant(hour):
            return start + hour * HOUR

        def release(lot, hour):
            day, hour = divmod(hour, 24)
            lot['release'] = f'2026-09-{day+1:02}T{hour:02}:00:00+08:00'

        source = ctx['machines'][0]
        source.update(initialRecipe='S', initialCard='S1', _blocks=[[start, instant(45)]])
        for recipe, kind in (('U', 'B'), ('V', 'C'), ('K', 'D'), ('J', 'E')):
            ctx['machines'].append(dict(source, id=kind, type=kind, tasks=[], initialRecipe=recipe, initialCard=recipe+'1', _blocks=[]))
            ctx['data']['eqp'].append({'id': kind})
        anchor, receiver, backfill, next_machine = ctx['machines'][1:]
        next_machine['_blocks'] = [[start, instant(60)]]

        target = cp(ctx, 'late', 'CP3', 1, instant(45), 3*HOUR, 'S', 'S', source)
        add_lot(ctx, target)
        late = ctx['lots'][-1]
        late['allowedTypes'] = ['A', 'B']
        bake = {'id': 'B1', 'start': start, 'processStart': instant(2), 'release': instant(26),
                'end': instant(28), 'lots': [late]}
        late['routeTasks'].insert(0, {'step': 'BAKE', 'opIndex': 0, 'batchId': 'B1', 'start': start, 'end': instant(26)})
        ctx['chambers'].append({'id': 'oven', '_blocks': [], 'batches': [bake]})
        add_lot(ctx, cp(ctx, 'left', 'CP1', 0, start, 28*HOUR, 'U', 'U', anchor))
        feeder = cp(ctx, 'donor', 'CP3', 0, instant(30), 4*HOUR, 'F', 'U', anchor)
        same = cp(ctx, 'donor', 'CP4', 1, feeder['end'], 4*HOUR, 'S', 'F', anchor)
        add_lot(ctx, feeder, same)
        ctx['lots'][-1]['allowedTypes'] = ['B', 'C']
        release(ctx['lots'][-1], 30)
        victim = cp(ctx, 'victim', 'CP2', 0, instant(32), 13*HOUR, 'V', 'V', receiver)
        later = cp(ctx, 'victim', 'CP3', 1, instant(60), HOUR, 'J', 'J', next_machine)
        add_lot(ctx, victim, later)
        ctx['lots'][-1]['allowedTypes'] = ['C', 'D', 'E']
        release(ctx['lots'][-1], 32)
        add_lot(ctx, cp(ctx, 'backfill-left', 'CP1', 0, start, 37*HOUR, 'K', 'K', backfill))
        right = cp(ctx, 'backfill-right', 'CP1', 0, instant(58), 2*HOUR, 'R', 'K', backfill)
        add_lot(ctx, right)
        release(ctx['lots'][-1], 58)

        original = copy.deepcopy(ctx)
        self.assertFalse(repair_final_cp(ctx, gap, budget=2)['applied'])
        self.assertEqual(ctx, original)
        report = repair_final_cp(ctx, gap, budget=2, same_state_backfill=True)
        self.assertTrue(report['applied'], report)
        self.assertEqual(report['solutionStage'], 'lot-same-state-backfill')
        self.assertEqual(report['sameStateBackfill']['graphEvaluations'], 1)
        self.assertEqual([(op['lotId'], op['toMachine']) for op in report['move']['adjustments']],
                         [('late', 'B'), ('donor', 'C'), ('victim', 'D')])
        self.assertEqual((victim['end'], right['blockStart'], right['start']), (instant(54), instant(58), instant(62)))
        self.assertEqual((bake['start'], bake['release'], bake['end']), (start, instant(26), instant(28)))
        self.assertEqual(report['lostMonthLots'], [])

    def test_final_cp_tail_uses_two_qualified_machines_and_preserves_bake(self):
        ctx = example(40)
        start = ctx['start']
        incumbent = cp(ctx, 'occupant', 'CP1', 0, start, 45 * HOUR)
        add_lot(ctx, incumbent)
        first = cp(ctx, 'target', 'CP3', 1, incumbent['end'], 2 * HOUR)
        last = cp(ctx, 'target', 'CP4', 2, first['end'], 10 * HOUR, 'S')
        add_lot(ctx, first, last)
        target = ctx['lots'][-1]
        bake = {'id': 'B1', 'start': start, 'processStart': start + 2 * HOUR,
                'release': start + 26 * HOUR, 'end': start + 28 * HOUR, 'lots': [target]}
        route_bake = {'step': 'BAKE', 'opIndex': 0, 'batchId': bake['id'], 'start': start, 'end': bake['release']}
        target['routeTasks'].insert(0, route_bake)
        ctx['chambers'].append({'id': 'chamber', '_blocks': [], 'batches': [bake]})
        for machine_id, recipe in (('N', 'R'), ('O', 'S')):
            ctx['machines'].append(dict(ctx['machines'][0], id=machine_id, tasks=[], initialRecipe=recipe, initialCard=recipe + '1'))
            ctx['data']['eqp'].append({'id': machine_id})
        ctx['data']['constraints'] = [{'eqp': 'N', 'recipe': 'S'}, {'eqp': 'O', 'recipe': 'R'}]
        ctx['machines'][2]['_blocks'] = [[bake['release'], bake['release'] + HOUR]]
        before = copy.deepcopy(ctx)

        skipped = repair_final_cp(ctx, gap, budget=1)
        self.assertEqual(skipped['skipReason'], 'shared-graph-budget-exhausted')
        self.assertEqual(ctx, before)

        result = repair_final_cp(ctx, gap, budget=2)
        self.assertTrue(result['applied'], result)
        self.assertEqual(result['calibrationEvaluations'] + result['graphEvaluations'], 2)
        self.assertEqual(result['deliveryGainsByPpn'], {'target': 25})
        self.assertEqual([(row['step'], row['toMachine']) for row in result['move']['adjustments']], [('CP3', 'N'), ('CP4', 'O')])
        self.assertEqual((first['start'], last['end']), (bake['release'], start + 38 * HOUR))
        self.assertEqual((bake['start'], bake['release'], bake['end']), (start, start + 26 * HOUR, start + 28 * HOUR))
        self.assertEqual(result['lostMonthLots'], [])

    def test_reuse_follows_actual_successor_and_respects_explicit_card_type(self):
        ctx = example(24)
        start = ctx['start']
        ctx['machines'][0]['initialCard'] = 'INSTALLED'
        first = cp(ctx, 'run', 'CP1', 0, start, HOUR)
        next_task = cp(ctx, 'next', 'CP1', 0, first['end'], HOUR, 'Y')
        next_task['card'] = 'FOLLOWING'
        add_lot(ctx, first)
        add_lot(ctx, next_task)
        ctx['recipeCards'] = {'R': ['R1', 'FOLLOWING'], 'Y': ['FOLLOWING']}
        ctx['data']['cardType'] = {'FOLLOWING': 'B'}
        graph = ScheduleGraph(ctx, gap)
        reference = graph.calculate()
        repair = SuffixCardRepair(RepairSearch(graph, reference, 30))

        edit, = repair.card_edits(0, {1})
        self.assertEqual((edit.nodes, edit.card, edit.saving), ((0,), 'FOLLOWING', 2 * HOUR))
        self.assertEqual(list(repair.card_edits(0, {0})), [])
        for declaration, viable in [('B', False), ('A', True), ('共享类型', True)]:
            with self.subTest(declaration=declaration):
                ctx['data']['explicitCardTypes'] = {'FOLLOWING': declaration}
                graph = ScheduleGraph(ctx, gap)
                repair = SuffixCardRepair(RepairSearch(graph, reference, 30))
                self.assertEqual(bool(list(repair.card_edits(0, {1}))), viable)
        ctx['recipeCards']['R'] = ['R1']
        self.assertEqual(list(repair.card_edits(0, {1})), [])

    def test_graph_rejects_a_move_to_a_type_disallowed_by_the_explicit_card(self):
        ctx = example(24)
        ctx['data']['explicitCardTypes'] = {'R1': 'A'}
        task = cp(ctx, 'target', 'CP1', 0, ctx['start'], HOUR)
        add_lot(ctx, task)
        ctx['machines'].append(dict(ctx['machines'][0], id='N', type='B', tasks=[]))
        ctx['data']['eqp'].append({'id': 'N'})
        graph = ScheduleGraph(ctx, gap)
        self.assertIsNotNone(graph.calculate())
        graph.chains[:] = [[], [0]]
        graph.assigned[:] = [1]
        self.assertIsNone(graph.calculate())
        self.assertTrue(graph.card_type_conflict)

    def test_lot_repair_can_move_a_downstream_bottleneck_without_moving_cp1(self):
        ctx = example(12)
        start = ctx['start']
        first = cp(ctx, 'target', 'CP1', 0, start, 2 * HOUR)
        blocker = cp(ctx, 'incumbent', 'CP1', 0, first['end'], 9 * HOUR)
        add_lot(ctx, blocker)
        ctx['lots'][-1]['release'] = '2026-09-01T02:00:00+08:00'
        last = cp(ctx, 'target', 'CP2', 1, blocker['end'], 2 * HOUR)
        add_lot(ctx, first, last)
        ctx['lots'][-1]['allowedTypes'] = ['A', 'B']
        ctx['machines'].append(dict(ctx['machines'][0], id='B', type='B', tasks=[]))
        ctx['data']['eqp'].append({'id': 'B'})
        before = copy.deepcopy(ctx)

        report = repair_lot_delivery(ctx, gap, budget=0)
        self.assertEqual(report['skipReason'], 'graph-budget-exhausted')
        self.assertEqual(ctx, before)

        report = repair_lot_delivery(ctx, gap, budget=12)
        self.assertTrue(report['applied'])
        self.assertEqual(report['deliveryGainsByPpn'], {'target': 25})
        self.assertEqual(report['move']['adjustments'][0]['step'], 'CP2')
        self.assertEqual(report['move']['adjustments'][0]['toMachine'], 'B')
        self.assertEqual(first['start'], before['machines'][0]['tasks'][0]['start'])
        self.assertEqual(blocker['end'], before['machines'][0]['tasks'][1]['end'])
        self.assertEqual(last['type'], 'B')
        self.assertEqual(report['before']['changeovers'], report['after']['changeovers'])
        self.assertEqual(report['lostMonthLots'], [])
        self.assertLessEqual(report['graphEvaluations'], 12)
        self.assertLessEqual(report['positionsChecked'], report['positionBudget'])

    def test_planned_bake_moves_on_its_chamber_after_fixed_downtime_and_keeps_cooling(self):
        ctx = example(81)
        start = ctx['start']
        first = cp(ctx, 'target', 'CP1', 0, start, HOUR)
        blocker = cp(ctx, 'long', 'CP1', 0, first['end'], 35 * HOUR)
        batches = []
        for lot, cp_task, begin in (('long', blocker, blocker['end']), ('target', first, start + 64 * HOUR)):
            batch_id = 'B-' + lot
            release = begin + 26 * HOUR
            batches.append({'id': batch_id, 'start': begin, 'processStart': begin + 2 * HOUR,
                            'release': release, 'end': release + 2 * HOUR})
            add_lot(ctx, cp_task, {'step': 'BAKE', 'batchId': batch_id, 'opIndex': 1, 'start': begin, 'end': release})
        peer_machine = dict(ctx['machines'][0], id='N', tasks=[])
        ctx['machines'].append(peer_machine)
        ctx['data']['eqp'].append({'id': 'N'})
        peer = cp(ctx, 'peer', 'CP1', 0, start, HOUR, machine=peer_machine)
        add_lot(ctx, peer, {'step': 'BAKE', 'batchId': 'B-target', 'opIndex': 1,
                            'start': batches[-1]['start'], 'end': batches[-1]['release']})
        ctx['chambers'].append({'id': 'OVEN-C1', '_blocks': [[start + 3 * HOUR, start + 4 * HOUR]], 'batches': batches})
        graph = ScheduleGraph(ctx, gap)
        original = graph.calculate()
        search = RepairSearch(graph, original, 20)
        candidate = LateRouteRepair(search)
        fixed = copy.deepcopy(ctx['chambers'][0]['_blocks'])
        target, previous = search.routes['target'][-1], search.routes['long'][-1]
        edit = candidate.bake_slot(original, target, 'target')
        self.assertEqual((edit.detail['batchId'], edit.detail['chamber']), ('B-target', 'OVEN-C1'))
        self.assertEqual((edit.detail['lotId'], edit.detail['lotKey'], edit.detail['opIndex']), ('target', 'target', 1))
        self.assertEqual(edit.detail['batchMembers'], [
            {'lotKey': 'target', 'lotId': 'target', 'opIndex': 1},
            {'lotKey': 'peer', 'lotId': 'peer', 'opIndex': 1},
        ])
        self.assertEqual(edit.detail['beforeBatchId'], 'B-long')
        self.assertEqual(edit.detail['toMachine'], 'OVEN-C1')
        assigned = graph.assigned[:]
        _apply_edit(graph, edit)
        updated = graph.calculate()
        self.assertEqual(graph.assigned, assigned)
        self.assertEqual(ctx['chambers'][0]['_blocks'], fixed)
        self.assertEqual(updated.begin[target], start + 4 * HOUR)
        self.assertEqual(updated.end[target] - updated.begin[target], 26 * HOUR)
        self.assertEqual(graph.operations[target].cooldown, 2 * HOUR)
        self.assertGreaterEqual(updated.begin[previous], updated.end[target] + graph.operations[target].cooldown)
        self.assertEqual(updated.completed, {'long': 25, 'target': 25, 'peer': 25})

    def test_lot_repair_restores_chains_and_assignments_if_graph_trial_raises(self):
        ctx = example(12)
        task = cp(ctx, 'target', 'CP1', 0, ctx['start'], HOUR)
        add_lot(ctx, task)
        ctx['machines'].append(dict(ctx['machines'][0], id='N', tasks=[]))
        ctx['data']['eqp'].append({'id': 'N'})
        graph = ScheduleGraph(ctx, gap)
        search = RepairSearch(graph, graph.calculate(), 10)
        edit = search.edit(Slot(0, 1, -1, False))
        previous_chains, previous_assignments = copy.deepcopy(graph.chains), graph.assigned[:]

        def fail_during_trial():
            self.assertEqual((graph.chains, graph.assigned), ([[], [0]], [1]))
            raise ValueError('试算中断')

        with patch.object(graph, 'calculate', side_effect=fail_during_trial), self.assertRaisesRegex(ValueError, '试算中断'):
            search.trial(edit, 'downstream')
        self.assertEqual((graph.chains, graph.assigned), (previous_chains, previous_assignments))
        self.assertEqual(search.report['graphEvaluations'], 1)

    def test_campaign_merge_crosses_two_different_states_without_changing_machine(self):
        ctx = example(24)
        at, prior = ctx['start'], 'R'
        for index, state in enumerate(('R', 'X', 'Y', 'R', 'R')):
            task = cp(ctx, str(index), 'CP1', 0, at, HOUR, state, prior)
            add_lot(ctx, task)
            at, prior = task['end'], state
        report = merge_cp_campaigns(ctx, gap)
        self.assertTrue(report['applied'])
        self.assertEqual(report['move']['gapRuns'], 2)
        self.assertEqual(report['before']['completedWafers'], report['after']['completedWafers'])
        self.assertEqual((report['before']['changeovers'], report['after']['changeovers']), (3, 2))
        self.assertEqual(report['movedOperations'], [])
        original = copy.deepcopy(ctx)
        report = merge_cp_campaigns(ctx, gap, budget=0)
        self.assertEqual(report['graphEvaluations'], 0)
        self.assertEqual(ctx, original)

    def test_deadline_uses_bake_release_and_qtime_and_repairs_a_late_lot(self):
        ctx = example(34)
        start = ctx['start']
        blocker = cp(ctx, 'queue', 'CP1', 0, start, 10 * HOUR)
        add_lot(ctx, blocker)
        first = cp(ctx, 'late', 'CP1', 0, blocker['end'], 50 * MIN)
        baked = first['end'] + 26 * HOUR
        batch = {'id': 'B', 'start': first['end'], 'processStart': first['end'] + 2 * HOUR,
                 'release': baked, 'end': baked + 2 * HOUR}
        ctx['chambers'].append({'id': 'OVEN-C1', '_blocks': [], 'batches': [batch]})
        bake = {'step': 'BAKE', 'batchId': 'B', 'opIndex': 1, 'start': first['end'], 'end': baked}
        wait = {'step': 'QTIME1', 'opIndex': 2, 'start': baked, 'end': baked + 14 * MIN}
        last = cp(ctx, 'late', 'CP2', 3, wait['end'], 75 * MIN)
        add_lot(ctx, first, bake, wait, last)
        report = advance_cp1_deadlines(ctx, gap)
        self.assertTrue(report['applied'])
        self.assertEqual(report['deliveryGainsByPpn'], {'late': 25})
        self.assertEqual(report['move']['latestCp1EndExclusive'], ctx['monthEnd'] - 26 * HOUR - 14 * MIN - 75 * MIN)
        self.assertEqual((report['before']['completedWafers'], report['after']['completedWafers']), (25, 50))
        self.assertLessEqual(report['graphEvaluations'], report['evaluationBudget'])
        self.assertLessEqual(report['positionsChecked'], report['positionBudget'])

    def test_same_state_reuse_can_reduce_changes_for_a_lot_that_still_finishes_late(self):
        ctx = example(12)
        start = ctx['start']
        first = cp(ctx, 'first', 'CP1', 0, start, HOUR)
        add_lot(ctx, first)
        other = cp(ctx, 'other', 'CP1', 0, first['end'], HOUR, 'X')
        add_lot(ctx, other)
        late = cp(ctx, 'late', 'CP1', 0, other['end'], HOUR, 'R', 'X')
        released = late['end'] + 26 * HOUR
        batch = {'id': 'B', 'start': late['end'], 'processStart': late['end'] + 2 * HOUR,
                 'release': released, 'end': released + 2 * HOUR}
        ctx['chambers'].append({'id': 'OVEN-C1', '_blocks': [], 'batches': [batch]})
        bake = {'step': 'BAKE', 'batchId': 'B', 'opIndex': 1, 'start': late['end'], 'end': released}
        add_lot(ctx, late, bake)
        report = advance_cp1_deadlines(ctx, gap)
        self.assertTrue(report['applied'])
        self.assertEqual(report['move']['tier'], 'setup-reuse')
        self.assertGreater(report['move']['candidateCp1End'], report['move']['latestCp1EndExclusive'])
        self.assertGreater(report['move']['candidateLotComplete'], ctx['monthEnd'])
        self.assertEqual(report['before']['completedWafers'], report['after']['completedWafers'])
        self.assertEqual((report['before']['changeovers'], report['after']['changeovers']), (2, 1))

    def test_twenty_four_lots_at_strict_cutoff_do_not_displace_a_deliverable_cp1_target(self):
        for companions in (0, 24):
            with self.subTest(companions=companions):
                ctx = example(24)
                start = ctx['start']
                blocker = cp(ctx, 'incumbent', 'CP1', 0, start, 12 * HOUR)
                add_lot(ctx, blocker)
                target = cp(ctx, 'zz-target', 'CP1', 0, blocker['end'], 12 * HOUR)
                add_lot(ctx, target)
                ctx['lots'][-1]['allowedTypes'] = ['A', 'B']
                base = ctx['machines'][0]
                ctx['machines'].append(dict(base, id='B', type='B', tasks=[]))
                ctx['data']['eqp'].append({'id': 'B'})
                for index in range(companions):
                    name = 'S%02d' % index
                    machine = dict(base, id=name, type=name, tasks=[])
                    ctx['machines'].append(machine)
                    ctx['data']['eqp'].append({'id': name})
                    due = cp(ctx, name, 'CP1', 0, start, 24 * HOUR, machine=machine)
                    add_lot(ctx, due)
                    ctx['lots'][-1]['allowedTypes'] = [name]
                report = advance_cp1_deadlines(ctx, gap)
                self.assertEqual(report['eligibleLots'], 1)
                self.assertEqual(report['targetsByTier'], {'delivery': 1, 'setup-reuse': min(companions + 1, 24)})
                self.assertEqual(report['deliveryGainsByPpn'], {'zz-target': 25})
                self.assertEqual(report['move']['toMachine'], 'B')
                self.assertEqual(report['move']['candidateCp1End'], start + 12 * HOUR)
                self.assertLessEqual(report['positionsChecked'], report['positionBudget'])


if __name__ == '__main__':
    unittest.main()
