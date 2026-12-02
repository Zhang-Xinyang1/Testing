"""Preserve CP chain anchors when both nominated groups move together."""

from collections import namedtuple
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from test_exact_scheduler import ortools

if ortools is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    from exact_recipe_pair import place_pair


Operation = namedtuple('Operation', 'state')


class ControlledGraph:
    def __init__(self):
        self.graph = SimpleNamespace(calculate=lambda: True)

    def install(self, state):
        self.graph.chains = [chain.copy() for chain in state.chains]
        self.graph.assigned = state.assigned.copy()
        self.graph.operations = state.operations.copy()

    def evaluate(self, witness):
        return None

    def capture(self, witness, evaluation, lineage):
        return self.graph


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactRecipePairTests(unittest.TestCase):
    def test_each_group_can_replace_the_other_groups_removed_anchor(self):
        state = SimpleNamespace(chains=[[0, 1, 2], [3, 4, 5]], assigned=[0, 0, 0, 1, 1, 1],
                                operations=[Operation((f'R-{index}', 'old')) for index in range(6)])
        move_first = (-1, 0, 0, 0, 1, 1, (1,), 'new-right')
        move_second = (-1, 0, 0, 1, 0, 1, (4,), 'new-left')
        result = place_pair(ControlledGraph(), state, (move_first, move_second))
        self.assertEqual(result.chains, [[0, 4, 2], [3, 1, 5]])
        self.assertEqual(result.assigned, [0, 1, 0, 1, 0, 1])
        self.assertEqual(result.operations[1].state, ('R-1', 'new-right'))
        self.assertEqual(result.operations[4].state, ('R-4', 'new-left'))
        self.assertEqual(state.chains, [[0, 1, 2], [3, 4, 5]])


if __name__ == '__main__':
    unittest.main()
