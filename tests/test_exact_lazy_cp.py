"""Small CP certificates for lazy predecessor links."""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
import sys
import unittest

from ortools.sat.python import cp_model


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_cp_resources import add_cp_resources
from exact_lazy_cp import add_lazy_cp_resources
from scheduler import MIN, parse_date


ORIGIN = parse_date('2026-09-01')


def _ticks(instant):
    return (instant - ORIGIN) // MIN


def _instant(ticks):
    return ORIGIN + ticks * MIN


@dataclass(frozen=True)
class _Operation:
    lot_key: str
    op_index: int
    allowed_types: list
    recipe: str
    block_start: object
    start: object
    end: object
    present: object = None


def _machine(key, recipe, card, periods=()):
    return dict(id=key, type='A', available=True, initialRecipe=recipe, initialCard=card,
                wip=[row for _, _, row in periods],
                _blocks=[(_instant(left), _instant(right)) for left, right, _ in periods])


def _build(builder, machines, operations, cutoff, horizon, borrow=False):
    model = cp_model.CpModel()
    data = {'meta': {'start': '2026-09-01'}, 'eqp': machines,
            'recipes': [{'recipe': 'R', 'cards': ['C']}, {'recipe': 'S', 'cards': ['F']}],
            'cardSetupMinutes': {'C': 3, 'F': 4}}
    modeled = []
    for key, recipe, duration in operations:
        block = model.new_int_var(0, horizon-duration, key + '_block')
        start = model.new_int_var(0, horizon-duration, key + '_start')
        end = model.new_int_var(duration, horizon, key + '_end')
        model.add(end == start + duration)
        modeled.append(_Operation(key, 0, ['A'], recipe, block, start, end))
    calendars = {}
    if borrow:
        starts = model.new_int_var(18, 22, 'actual_borrow_start')
        calendars['M2'] = [model.new_fixed_size_interval_var(starts, 4, '')]
    cp = builder(model, modeled, machines, data, _ticks, lambda ms: ms // MIN,
                 cutoff, calendar_intervals=calendars)
    return model, cp, modeled


def _solver():
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 2
    return solver


def _close(model, cp):
    for rounds in range(10):
        solver = _solver()
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            return status, solver, rounds
        assert status == cp_model.OPTIMAL, solver.status_name(status)
        if not cp.refine(solver):
            return status, solver, rounds
        assert cp.missing_arcs(solver), 'A stale relaxation witness cannot be certified'
    raise AssertionError('Small lazy model did not close')


def _objective(model, cp, ops, cutoff):
    completed = []
    for op in ops:
        monthly = model.new_bool_var('completed')
        model.add(op.end < cutoff).only_enforce_if(monthly)
        model.add(op.end >= cutoff).only_enforce_if(~monthly)
        completed.append(monthly)
    score = 100 * sum(completed) - 10 * cp.monthly_changes - cp.whole_changes
    model.maximize(score)
    return score


class ExactLazyCpTest(unittest.TestCase):
    def test_lazy_and_eager_have_equal_optimum_with_wip_and_flexible_calendar(self):
        pre = {'start': '2026-08-31T23:58:00+08:00', 'end': '2026-09-01T00:03:00+08:00',
               'recipe': 'R', 'card': 'C', 'cardInferred': True}
        future = {'start': '2026-09-01T01:40:00+08:00', 'end': '2026-09-01T01:50:00+08:00',
                  'recipe': 'S', 'card': 'F'}
        machines = [_machine('M1', 'R', 'C', [(-2, 3, pre), (100, 110, future)]), _machine('M2', 'R', 'C')]
        routes = [('U', 'R', 5), ('V', 'R', 6), ('W', 'S', 8)]
        eager_model, eager, eager_ops = _build(add_cp_resources, machines, routes, 150, 160, True)
        eager_score = _objective(eager_model, eager, eager_ops, 150)
        expected = _solver()
        self.assertEqual(expected.solve(eager_model), cp_model.OPTIMAL)

        for sparse in (False, True):
            with self.subTest(sparse=sparse):
                builder = partial(add_lazy_cp_resources, lazy_uniqueness=sparse)
                lazy_model, lazy, lazy_ops = _build(builder, machines, routes, 150, 160, True)
                score = _objective(lazy_model, lazy, lazy_ops, 150)
                self.assertFalse(any(row.HasField('element') for row in lazy_model.proto.constraints))
                if sparse:
                    self.assertFalse(any(row.HasField('all_diff') for row in lazy_model.proto.constraints))
                status, actual, rounds = _close(lazy_model, lazy)
                self.assertEqual(status, cp_model.OPTIMAL)
                self.assertGreater(rounds, 0)
                self.assertFalse(lazy.missing_arcs(actual))
                self.assertEqual(actual.value(score), expected.value(eager_score))
                for op in lazy_ops:
                    selected = lazy.selected(actual, op.lot_key, op.op_index)
                    self.assertEqual(actual.value(op.start - op.block_start),
                                     selected.recipe_prep_ticks + selected.card_prep_ticks)

    def test_relaxed_primary_challenge_closes_infeasible_when_setup_is_linked(self):
        machines = [_machine('M1', 'R', 'C')]
        routes = [('U', 'S', 5), ('V', 'S', 7)]
        eager_model, _, _ = _build(add_cp_resources, machines, routes, 80, 79)
        self.assertEqual(_solver().solve(eager_model), cp_model.INFEASIBLE)
        for sparse in (False, True):
            with self.subTest(sparse=sparse):
                builder = partial(add_lazy_cp_resources, lazy_uniqueness=sparse)
                lazy_model, lazy, _ = _build(builder, machines, routes, 80, 79)
                status, _, rounds = _close(lazy_model, lazy)
                self.assertEqual(status, cp_model.INFEASIBLE)
                self.assertGreater(rounds, 0)


if __name__ == '__main__':
    unittest.main()
