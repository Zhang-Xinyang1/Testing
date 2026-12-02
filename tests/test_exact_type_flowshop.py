"""Exhaust both machine orders for small saturated flow-shop subsets."""

from itertools import permutations
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_type_flowshop import add_saturated_flowshop_bounds, johnson_makespan, saturated_flowshop_bounds
from scheduler import HOUR, MIN


def _brute_makespan(jobs):
    best = None
    for upstream in permutations(range(len(jobs))):
        elapsed = 0
        releases = {}
        for job in upstream:
            first, _, transit = jobs[job]
            elapsed += first
            releases[job] = elapsed + transit
        for downstream in permutations(range(len(jobs))):
            finish = 0
            for job in downstream:
                finish = max(finish, releases[job]) + jobs[job][1]
            best = finish if best is None else min(best, finish)
    return best


def _sample():
    machines = [dict(id='A1', type='A', available=True), dict(id='A2', type='A', available=True),
                dict(id='B1', type='B', available=True)]
    lots = [
        dict(key='a', allowedTypes=['A'], wafer=2, ops=[('CP1', 'R', 5), ('CP2', 'S', 4)]),
        dict(key='b', allowedTypes=['A'], wafer=1,
             ops=[('CP1', 'R', 3), ('QTIME1', '7', 7), ('BAKE', '210C24H', 24), ('CP2', 'S', 11)]),
        dict(key='c', allowedTypes=['A'], wafer=1,
             ops=[('CP1', 'R', 6), ('QTIME1', '28', 28), ('BAKE', '250C24H', 24), ('CP2', 'S', 9)]),
        dict(key='d', allowedTypes=['A', 'B'], wafer=1, ops=[('CP1', 'R', 8), ('CP2', 'S', 8)]),
        dict(key='e', allowedTypes=['B'], wafer=1,
             ops=[('CP1', 'R', 8), ('CP2', 'S', 8), ('CP3', 'R', 3), ('CP4', 'S', 2)]),
    ]
    return dict(machines=machines, lots=lots)


class SaturatedFlowShopTest(unittest.TestCase):
    def test_johnson_matches_independent_permutations_and_is_safe_with_variable_wait(self):
        processing = ((2, 7), (4, 3), (7, 1), (3, 6))
        base = johnson_makespan(processing)
        self.assertEqual(base, _brute_makespan([(*job, 0) for job in processing]))
        for waits in ((5, 5, 5, 5), (9, 5, 5, 10), (0, 6, 9, 4), (12, 12, 25, 18)):
            timed = [(*job, wait) for job, wait in zip(processing, waits)]
            for threshold in sorted(set(waits)):
                subset = [job for job in timed if job[2] >= threshold]
                relaxation = johnson_makespan((first, second) for first, second, _ in subset) + threshold
                optimum = _brute_makespan(subset)
                self.assertLessEqual(relaxation, optimum)
                if all(job[2] == threshold for job in subset):
                    self.assertEqual(optimum, relaxation)

    def test_extracts_cp_eligibility_and_process_release_wait_without_cooldown(self):
        ctx = _sample()
        installed = {'A1': 'F', 'A2': 'G', 'B1': 'F'}
        cuts = saturated_flowshop_bounds(ctx, installed, lambda duration: duration // MIN)
        summary = [(cut.machine_type, len(cut.jobs), cut.transit_ticks) for cut in cuts]
        self.assertEqual(summary, [('A', 3, 0), ('A', 2, (26 * HOUR) // MIN + 7), ('B', 2, 0)])
        self.assertEqual(cuts[0].jobs[0].first_ticks, 10)
        self.assertEqual(cuts[0].jobs[0].second_ticks, 8)
        self.assertEqual(cuts[0].jobs[1].second, ('b', 3))
        self.assertEqual(cuts[0].jobs[2].transit_ticks, (26 * HOUR) // MIN + 28)
        self.assertFalse(saturated_flowshop_bounds(ctx, dict(installed, A2='R'), lambda n: n // MIN,
                                                   machine_types=['A']))
        self.assertFalse(saturated_flowshop_bounds(ctx, {'A1': 'F'}, lambda n: n // MIN, machine_types=['A']))

    def test_added_span_uses_pure_start_and_preserves_the_boundary(self):
        ctx = _sample()
        cuts = saturated_flowshop_bounds(ctx, {'A1': 'F', 'A2': 'G', 'B1': 'F'},
                                         lambda duration: duration // MIN, machine_types=['B'])
        cut, = cuts
        self.assertEqual(cut.first_recipe, 'R')
        self.assertEqual(cut.second_recipe, 'S')
        for delta, expected in ((0, cp_model.OPTIMAL), (-1, cp_model.INFEASIBLE)):
            model = cp_model.CpModel()
            starts = [model.new_int_var(5, 8, ''), model.new_int_var(6, 9, '')]
            endings = [model.new_int_var(10, 5 + cut.minimum_span + delta, '') for _ in starts]
            routes = {'e': [SimpleNamespace(block_start=0, start=starts[0]),
                            SimpleNamespace(end=endings[0]), SimpleNamespace(block_start=0, start=starts[1]),
                            SimpleNamespace(end=endings[1])]}
            stats = add_saturated_flowshop_bounds(model, routes, cuts)
            self.assertEqual(stats['maximumFlowshopBoundTicks'], cut.minimum_span)
            self.assertFalse(model.validate())
            solver = cp_model.CpSolver()
            solver.parameters.num_workers = 1
            self.assertEqual(solver.solve(model), expected)

    def test_operation_types_can_create_separate_cross_type_flowshops(self):
        machines = [dict(id=f'{kind}1', type=kind, available=True) for kind in ('A', 'B', 'C')]
        timings = ((2, 7, 7), (4, 3, 14), (7, 1, 7))
        lots, eligibility = [], {}
        for first, second in (('A', 'C'), ('C', 'B')):
            for index, (p, q, delay) in enumerate(timings):
                key = first + second + str(index)
                lots.append(dict(key=key, allowedTypes=[first, second], wafer=1,
                                 ops=[('CP1', 'R', p), ('QTIME1', str(delay), delay), ('CP2', 'R', q)]))
                eligibility[key, 0] = {first}
                eligibility[key, 2] = {second}
        ctx = dict(machines=machines, lots=lots)
        installed = {'A1': 'F', 'B1': 'F', 'C1': 'G'}
        cuts = saturated_flowshop_bounds(ctx, installed, lambda ms: ms // MIN, operation_types=eligibility)
        self.assertEqual({(cut.first_machine_type, cut.second_machine_type) for cut in cuts},
                         {('A', 'C'), ('C', 'B')})
        for cut in cuts:
            self.assertEqual((cut.first_recipe, cut.second_recipe, len(cut.jobs)), ('R', 'R', 3))
            self.assertLessEqual(cut.minimum_span, _brute_makespan(timings))
            self.assertEqual({job.first[0][:2] for job in cut.jobs},
                             {cut.first_machine_type + cut.second_machine_type})
        self.assertFalse(saturated_flowshop_bounds(ctx, installed, lambda ms: ms // MIN))
        self.assertFalse(saturated_flowshop_bounds(ctx, dict(installed, C1='R'), lambda ms: ms // MIN,
                                                   operation_types=eligibility))
        self.assertFalse(saturated_flowshop_bounds(ctx, installed, lambda ms: ms // MIN,
                                                   operation_types=eligibility, machine_types=['C']))

    def test_skipped_stage_counts_cp_bake_and_qtime_and_never_duplicates_endpoint(self):
        lot = dict(key='one', allowedTypes=['A'], wafer=2,
                   ops=[('CP1', 'R', 5), ('CP2', 'S', 9), ('QTIME1', '7', 7),
                        ('BAKE', '210C24H', 24), ('CP3', 'T', 11), ('CP4', 'T', 13)])
        ctx = dict(lots=[lot], machines=[dict(id='A1', type='A', available=True)])
        args = ctx, {'A1': 'F'}, lambda ms: ms // MIN
        self.assertFalse(saturated_flowshop_bounds(*args))
        cuts = saturated_flowshop_bounds(*args, include_skipped_stages=True)
        r_t, = (cut for cut in cuts if (cut.first_recipe, cut.second_recipe) == ('R', 'T'))
        self.assertTrue(r_t.skipped_stages)
        job, = r_t.jobs
        self.assertEqual((job.first, job.second), (('one', 0), ('one', 5)))
        expected_transit = 18 + 7 + 26*60 + 22
        self.assertEqual(job.transit_ticks, expected_transit)
        self.assertEqual(r_t.minimum_span, 10 + expected_transit + 26)

    def test_union_keeps_ambiguous_operations_and_missing_keys_conservative(self):
        ctx = _sample()
        ctx['lots'] = sorted([lot for lot in ctx['lots'] if lot['key'] in ('a', 'd')], key=lambda lot: lot['key'])
        installed = {'A1': 'F', 'A2': 'G', 'B1': 'F'}
        cut_params = (ctx, installed, lambda ms: ms // MIN)
        self.assertFalse(saturated_flowshop_bounds(*cut_params, machine_types=['A'],
                                                   operation_types={('d', 0): {'A'}, ('d', 1): {'A', 'B'}}))
        self.assertFalse(saturated_flowshop_bounds(*cut_params, machine_types=['A'],
                                                   operation_types={('d', 0): {'A'}}))
        self.assertFalse(saturated_flowshop_bounds(*cut_params,
                                                   operation_types={('d', 0): {'A'}, ('d', 1): set()}))
        cut, = saturated_flowshop_bounds(*cut_params,
                                         operation_types={('d', 0): {'A', 'C'}, ('d', 1): {'A'}})
        self.assertEqual((cut.first_machine_type, cut.second_machine_type), ('A', 'A'))
        self.assertEqual([job.first[0] for job in cut.jobs], ['a', 'd'])


if __name__ == '__main__':
    unittest.main()
