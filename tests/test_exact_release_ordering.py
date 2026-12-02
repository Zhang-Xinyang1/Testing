"""Verify release ordering of interchangeable full routes and monthly prefixes."""

from copy import deepcopy
from itertools import product
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_lot_symmetry import (add_lot_month_ordering, add_release_ordering, canonical_lot_hint,
                               canonical_month_hint, release_order_classes)
from input_rules import row_key
from scheduler import parse_date
from test_exact_scheduler import DATE, START, data_for, ortools

if ortools is not None:
    from ortools.sat.python import cp_model


LATER = '2026-09-01 03:00:00'


class ReleaseOrderClassesTest(unittest.TestCase):
    def test_only_unbound_cp_first_rows_with_identical_business_fields_share_buckets(self):
        def lot(index, release, **differences):
            return dict(key=row_key(index), id=f'P{index}', prod='P', platform='A', wafer=25,
                        week='W1', weeklyDue=DATE, monthlyDue=DATE, priority=1, allowedTypes=['A'],
                        ops=[['CP1', 'R', 5], ['BAKE', '210C24H', 24]],
                        release=release, ready=parse_date(release)) | differences

        rows = [lot(0,LATER), lot(1,START), lot(2,'2026-08-31T16:00:00Z'), lot(3,LATER),
                lot(4,START,wafer=20), lot(5,LATER,allowedTypes=['A','B']), lot(6,START),
                lot(7,LATER), lot(8,START), lot(9,LATER,weeklyDue='2026-09-02'),
                lot(10,START,prod='Q',ops=[['QTIME1','7',7],['CP1','R',5]]),
                lot(11,LATER,prod='Q',ops=[['QTIME1','7',7],['CP1','R',5]]),
                lot(12,START,prod='B',ops=[['BAKE','210C24H',24]]),
                lot(13,LATER,prod='B',ops=[['BAKE','210C24H',24]])]
        ctx = {'lots': rows, 'data': {'wip': [{'lotKey': row_key(6)}]},
               'options': {'binding': {'lotId': 'P7'}},
               'wip': [{'lotKey': row_key(8)}]}
        self.assertEqual(release_order_classes(ctx),
                         (((row_key(1),row_key(2)),(row_key(0),row_key(3))),))
        self.assertEqual(release_order_classes(dict(ctx,lots=[rows[1],rows[2]])), ())


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline CP-SAT tests')
class ReleaseOrderingTest(unittest.TestCase):
    def test_full_relabelled_hint_keeps_the_independently_scored_production_plan(self):
        from diagnostics import inspect_run
        import exact_scheduler as exact
        from unittest.mock import patch

        flow = [['CP1','S',5],['BAKE','210C24H',24]]
        data = data_for({'P':flow}, [('P-later',2,LATER),('P-earlier',2,START)], wip=[])
        for row in data['lots']:
            row[1] = 'P'
        data['mps'] = [dict(ppn='P',platform='A',mps=4)]
        early, late = row_key(1), row_key(0)
        actual_build = exact._route_operations

        def build(model,ctx,grid,*args,ordered,**kwargs):
            routes, monthly = actual_build(model,ctx,grid,*args,**kwargs)
            classes = release_order_classes(ctx)
            self.assertEqual(classes,(((early,),(late,)),))
            for key in (early,late):
                model.add(routes[key][0].block_start>=grid.at(parse_date(LATER)))
            if ordered:
                add_release_ordering(model,routes,classes)
            else:
                model.add(routes[late][0].block_start<routes[early][0].block_start)
            return routes,monthly

        with patch.object(exact,'_route_operations',side_effect=lambda *args,**kwargs: build(*args,ordered=False,**kwargs)):
            inverted = exact.solve_exact(data,wall_seconds=6)
        self.assertTrue(inverted['optimal'],inverted['stages'])
        hint = canonical_lot_hint(inverted['schedule'],((early,late),))
        with patch.object(exact,'_route_operations',side_effect=lambda *args,**kwargs: build(*args,ordered=True,**kwargs)):
            result = exact.solve_exact(data,wall_seconds=6,hint=hint)
        self.assertTrue(result['optimal'],result['stages'])
        self.assertEqual(inverted['rank'],result['rank'])
        for schedule in (hint,result['schedule']):
            findings, wafers = inspect_run(dict(input=data,result=schedule))
            self.assertEqual(wafers,4)
            self.assertFalse([finding for finding in findings if finding['code'].startswith('R')],findings)
            clock = {task['lotKey']:task['blockStart'] for task in schedule['cpTasks']}
            self.assertLess(clock[early],clock[late])

    def test_full_order_preserves_every_physical_trajectory_set(self):
        keys = tuple(row_key(index) for index in range(3))
        buckets = ((keys[1],),(keys[0],keys[2]))

        def solve(ordered):
            model = cp_model.CpModel()
            starts = {key: model.new_int_var(release,4,key) for key,release in zip(keys,(1,0,1))}
            ends = {key: model.new_int_var(1,6,key+'_end') for key in keys}
            route = {key: [SimpleNamespace(block_start=starts[key])] for key in keys}
            model.add_all_different(list(starts.values()))
            for key in keys:
                model.add_linear_constraint(ends[key]-starts[key],1,2)
            if ordered:
                size = len(model.proto.variables)
                self.assertEqual(add_release_ordering(model,route,(buckets,)),2)
                self.assertEqual(len(model.proto.variables),size)
            return self.collect(model, lambda value: tuple(sorted((value(starts[key]),value(ends[key])) for key in keys)))

        self.assertEqual(solve(False),solve(True))

    def test_prefix_matches_explicit_sentinel_envelopes_without_cross_release_monthly_sort(self):
        keys = tuple(row_key(index) for index in range(3))
        buckets = (keys[:2],keys[2:])
        releases = (0,0,1)
        absent = 3
        model = cp_model.CpModel()
        routes, monthly = self.prefix_variables(model,keys,releases,absent,raw_maximum=4)
        size = len(model.proto.variables)
        self.assertEqual(add_release_ordering(model,routes,(buckets,),absent_at=absent),4)
        self.assertEqual(add_lot_month_ordering(model,monthly,(keys[:2],)),1)
        self.assertEqual(len(model.proto.variables),size)

        def observe(value):
            return (tuple(value(routes[key][0].block_start) if value(routes[key][0].present) else absent for key in keys),
                    tuple(value(monthly[key]) for key in keys))

        unrestricted = {(starts,flags)
                        for starts in product(*(range(release,absent+1) for release in releases))
                        for flags in product((0,1),repeat=len(keys))
                        if all(not flag or start<absent for flag,start in zip(flags,starts))}
        expected = {(starts,flags) for starts,flags in unrestricted
                    if flags[0]>=flags[1] and max(starts[:2])<=starts[2]}
        actual = self.collect(model,observe)
        self.assertEqual(expected,actual)
        physical = lambda outcomes: {tuple(sorted(zip(starts,flags))) for starts,flags in outcomes}
        self.assertEqual(physical(unrestricted),physical(actual))
        self.assertIn(((1,0,2),(0,0,1)),actual)
        self.assertIn(((1,0,absent),(1,0,0)),actual)
        self.assertNotIn(((absent,0,2),(0,0,0)),actual)

    def test_canonical_hints_fit_full_and_optional_prefix_ordering(self):
        keys = tuple(row_key(index) for index in range(4))
        buckets = (keys[:2],keys[2:])
        releases = (0,0,2,2)
        absent = 6
        starts, finishes = (4,8,2,3), (5,9,7,4)
        lots = []
        for key,release,start,end in zip(keys,releases,starts,finishes):
            cp = dict(step='CP1',lotKey=key,lotId=key,opIndex=0,blockStart=start,start=start,end=end)
            lots.append(dict(key=key,id=key,release=release,complete=end,routeTasks=[cp]))
        source = dict(lots=lots,start=0,monthEnd=absent,cpTasks=[lot['routeTasks'][0] for lot in lots])
        original = deepcopy(source)
        first_ordered = canonical_lot_hint(source,(keys,))
        monthly_ordered = canonical_month_hint(first_ordered,(keys[:2],keys[2:]))
        self.assertEqual(source,original)
        self.assertEqual([lot['release'] for lot in monthly_ordered['lots']],list(releases))
        self.assertEqual([lot['routeTasks'][0]['blockStart'] for lot in first_ordered['lots']],[2,3,4,8])
        self.assertEqual([lot['routeTasks'][0]['blockStart'] for lot in monthly_ordered['lots']],[3,2,4,8])
        self.assertEqual([lot['complete']<absent for lot in monthly_ordered['lots']],[True,False,True,False])
        for optional,hint in ((False,first_ordered),(True,monthly_ordered)):
            with self.subTest(optional=optional):
                model = cp_model.CpModel()
                if optional:
                    routes, monthly = self.prefix_variables(model,keys,releases,absent,raw_maximum=9)
                    add_lot_month_ordering(model,monthly,(keys[:2],keys[2:]))
                else:
                    routes = {key: [SimpleNamespace(block_start=model.new_int_var(release,9,key))]
                              for key,release in zip(keys,releases)}
                add_release_ordering(model,routes,(buckets,),absent_at=absent if optional else None)
                for lot in hint['lots']:
                    key = lot['key']
                    first = routes[key][0]
                    start = lot['routeTasks'][0]['blockStart']
                    model.add_hint(first.block_start,start)
                    if optional:
                        model.add_hint(first.present,int(start<absent))
                        model.add_hint(monthly[key],int(lot['complete']<absent))
                solver = cp_model.CpSolver()
                solver.parameters.num_workers = 1
                solver.parameters.fix_variables_to_their_hinted_value = True
                self.assertEqual(solver.solve(model),cp_model.OPTIMAL)

    @staticmethod
    def prefix_variables(model, keys, releases, absent, raw_maximum):
        routes, monthly = {}, {}
        for key,release in zip(keys,releases):
            block = model.new_int_var(release,raw_maximum,key+'_block')
            present = model.new_bool_var(key+'_present')
            model.add(block<absent).only_enforce_if(present)
            routes[key] = [SimpleNamespace(block_start=block,present=present)]
            monthly[key] = model.new_bool_var(key+'_monthly')
            model.add_implication(monthly[key],present)
        return routes,monthly

    def collect(self, model, observe):
        outcomes = set()

        class Collect(cp_model.CpSolverSolutionCallback):
            def on_solution_callback(self):
                outcomes.add(observe(self.value))

        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.enumerate_all_solutions = True
        self.assertEqual(solver.solve(model,Collect()),cp_model.OPTIMAL)
        return outcomes


if __name__ == '__main__':
    unittest.main()
