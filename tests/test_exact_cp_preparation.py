"""Verify monthly preparation clipping before and after rendering."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_cp_preparation import (fixed_wip_preparation_ms, graph_preparation_ms,
                                  preparation_overlap, schedule_preparation_ms)


class CpPreparationTest(unittest.TestCase):
    def test_half_open_boundaries(self):
        self.assertEqual(preparation_overlap(9, 12, 10, 20), 2)
        self.assertEqual(preparation_overlap(18, 24, 10, 20), 2)
        self.assertEqual(preparation_overlap(20, 24, 10, 20), 0)
        self.assertEqual(preparation_overlap(8, 10, 10, 20), 0)

    def test_graph_and_schedule_count_initial_and_fixed_preparation_equally(self):
        start = 1_788_192_000_000
        cutoff = start + 1000
        machines = [dict(id='A', type='CP-A'), dict(id='B', type='CP-B')]
        tasks = [dict(machine='A', blockStart=start-200, start=start+100),
                 dict(machine='A', blockStart=start+700, start=start+1100),
                 dict(machine='B', blockStart=start, start=start+650),
                 dict(machine='A', blockStart=start+200, start=start+260)]
        fixed = [dict(eqp='A', start=start-500, pureStart=start+20),
                 dict(eqp='B', start=start, pureStart=start+25),
                 dict(eqp='A', start=start)]
        schedule = dict(start=start, monthEnd=cutoff, machines=machines, cpTasks=tasks, wip=fixed)
        self.assertEqual(fixed_wip_preparation_ms(schedule), 20)
        self.assertEqual(schedule_preparation_ms(schedule), 480)

        graph = SimpleNamespace(machines=machines, start=start, cutoff=cutoff)
        operations = [SimpleNamespace(kind='cp', task=task) for task in tasks]
        witness = SimpleNamespace(begin=[task['blockStart'] for task in tasks],
                                  prep=[(None, None, 250, 50), (None, None, 100, 300),
                                        (None, None, 300, 350), None])
        self.assertEqual(graph_preparation_ms(graph, witness, [0, 0, 1, 0], operations, fixed_ms=20),
                         schedule_preparation_ms(schedule))


if __name__ == '__main__':
    unittest.main()
