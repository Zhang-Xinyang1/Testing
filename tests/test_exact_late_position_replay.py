"""Check late position grafts without running a native solver."""

from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from diagnostics import inspect_run
    from exact_late_position_replay import _move_cp, _move_deferred_batches, _place_bakes, replay_late_positions
    from scheduler import HOUR, MIN, run


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for graph replay')
class LatePositionReplayTest(unittest.TestCase):
    def test_graft_recovers_late_lot_without_moving_protected_clocks(self):
        data = data_for(
            {'KEEP': [['CP1', 'R', 60]], 'DONOR': [['CP1', 'R', 240]],
             'TARGET': [['CP1', 'R', 60], ['QTIME1', '7', 7]]},
            [('KEEP', 1, START), ('DONOR', 1, '2026-09-02 21:00:00'), ('TARGET', 1, '2026-09-02 22:00:00')],
            borrow=[dict(eqp='CP-A', start='2026-09-01 03:00:00', hours=2)],
        )
        options = dict(algorithm='greedy', optimizationObjective='overall-mps')
        source = run(data, options)
        before = deepcopy(source)
        lots = {lot['prod']: lot for lot in source['lots']}
        tasks = {task['prod']: task for task in source['cpTasks']}
        cutoff = source['monthEnd']
        self.assertLess(lots['KEEP']['complete'], cutoff)
        self.assertGreaterEqual(lots['DONOR']['complete'], cutoff)
        self.assertGreaterEqual(lots['TARGET']['complete'], cutoff)

        key = lots['TARGET']['key'], 0
        position = dict(machine='CP-A', card='C1', end=cutoff - HOUR + MIN)
        result = replay_late_positions(data, source, {key: position}, {lots['DONOR']['key']: 0}, options=options)
        self.assertEqual(before, source)
        self.assertEqual(source['borrows'], result['borrows'])
        new_lots = {lot['prod']: lot for lot in result['lots']}
        new_tasks = {task['prod']: task for task in result['cpTasks']}
        self.assertEqual(tasks['KEEP']['start'], new_tasks['KEEP']['start'])
        self.assertEqual(tasks['KEEP']['end'], new_tasks['KEEP']['end'])
        self.assertEqual(new_tasks['TARGET']['end'], position['end'])
        self.assertEqual(new_lots['TARGET']['complete'], position['end'] + 7 * MIN)
        self.assertGreaterEqual(new_tasks['DONOR']['blockStart'], cutoff)
        findings, wafers = inspect_run(dict(input=data, result=result))
        self.assertEqual(wafers, 2)
        self.assertFalse([item for item in findings if item['code'].startswith('R')], findings)

        with self.assertRaisesRegex(ValueError, 'strict month boundary'):
            replay_late_positions(data, source, {key: dict(position, end=cutoff - 7 * MIN)},
                                  {lots['DONOR']['key']: 0}, options=options)
        with self.assertRaisesRegex(ValueError, 'positions conflict'):
            replay_late_positions(data, source, {key: dict(position, end=source['start'] + 4 * HOUR)},
                                  {lots['DONOR']['key']: 0}, options=options)

    def test_only_named_members_leave_the_original_furnace_batch(self):
        keep = dict(key='K', wafer=4)
        donor_route = dict(step='BAKE', opIndex=2, batchId='B-000012', chamber='O-C1')
        donor = dict(key='D', wafer=5, platform='A', week='W1', routeTasks=[donor_route])
        batch = dict(id='B-000012', chamber='O-C1', recipe='R', start=0, processStart=2, release=10, end=11,
                     lots=[keep, donor], wafers=9)
        plan = dict(batches=[batch], chambers=[dict(id='O-C1', batches=[batch])])
        original, late = _move_deferred_batches(plan, {'K': keep, 'D': donor}, {'D': 2})
        self.assertEqual(original, {'B-000012': (0, 2, 10, 11)})
        self.assertEqual(late, {'B-000013'})
        self.assertEqual([item['id'] for item in plan['chambers'][0]['batches']], ['B-000012', 'B-000013'])
        self.assertEqual([(row['wafers'], [lot['key'] for lot in row['lots']]) for row in plan['batches']],
                         [(4, ['K']), (5, ['D'])])
        self.assertEqual(donor_route['batchId'], 'B-000013')
        self.assertEqual(donor['bakeTasks'], ['B-000013'])

    def test_a_replacement_cannot_leave_or_enter_a_frozen_wip_machine(self):
        task = dict(machine='M1', duration=10, start=15)
        plan = dict(machines=[dict(id='M1', type='A'), dict(id='M2', type='A')])
        cp = {('T', 0): task}
        lots = {'T': dict(platform='A')}
        with self.assertRaisesRegex(ValueError, 'fixed-WIP CP sequence'):
            _move_cp(plan, cp, lots, {('T', 0): dict(machine='M2', card='C1', end=50)}, {}, {'M1'})
        with self.assertRaisesRegex(ValueError, 'exists|exist'):
            _move_cp(plan, cp, lots, {('T', 0): dict(machine='M2', card='C1', end=50)}, {}, {'M2'})
        self.assertEqual(task['machine'], 'M1')

    def test_placed_member_can_join_retained_batch_without_retiming_it(self):
        def member(key, batch):
            return dict(key=key, wafer=5, platform='A', week='W1',
                        routeTasks=[dict(step='BAKE', opIndex=0, batchId=batch, chamber='C1')])

        def batch(key, start, members):
            return dict(id=key, chamber='C1', eqp='O', recipe='R', start=start, processStart=start+2,
                        processEnd=start+8, release=start+8, end=start+10,
                        lots=members, wafers=5*len(members))

        target, donor, keep = member('T', 'B-2'), member('D', 'B-2'), member('K', 'B-1')
        source = [batch('B-1', 0, [keep]), batch('B-2', 20, [target, donor])]
        plan = dict(batches=source, chambers=[dict(id='C1', available=True, eqp='O', batches=source)])
        lots = {row['key']: row for row in (target, donor, keep)}
        positions = {('T', 0): dict(chamber='C1', start=0, batch='B-1')}
        clocks, late = _move_deferred_batches(plan, lots, {'T': 0, 'D': 0}, placed=positions)
        self.assertEqual(len(late), 2)
        _place_bakes(plan, lots, positions, clocks, late)
        received, deferred = plan['chambers'][0]['batches']
        self.assertEqual(tuple(received[key] for key in ('start', 'processStart', 'release', 'end')), (0, 2, 8, 10))
        self.assertEqual([member['key'] for member in received['lots']], ['K', 'T'])
        self.assertEqual((received['wafers'], target['batchId']), (10, 'B-1'))
        self.assertEqual(([member['key'] for member in deferred['lots']], late), (['D'], {deferred['id']}))

    def test_insert_into_a_genuine_gap_without_deferring_a_donor(self):
        data = data_for({'KEEP': [['CP1','R',60]], 'TARGET': [['CP1','R',60]]},
                        [('KEEP',1,START), ('TARGET',1,START)])
        options = dict(algorithm='greedy')
        source = run(data,options)
        target = next(row for row in source['lots'] if row['prod']=='TARGET')
        original_clock = source['monthEnd'] + HOUR
        for task in source['cpTasks'] + source['machines'][0]['tasks']:
            if task['lotKey']==target['key']:
                task.update(blockStart=original_clock,start=original_clock,end=original_clock+HOUR)
        target['complete']=original_clock+HOUR
        selected = {(target['key'],0):dict(machine='CP-A',card='C1',end=source['start']+3*HOUR)}
        result = replay_late_positions(data,source,selected,{},options=options)
        findings,wafers = inspect_run(dict(input=data,result=result))
        self.assertEqual(wafers,2)
        self.assertFalse([item for item in findings if item['code'].startswith('R')],findings)


if __name__ == '__main__':
    unittest.main()
