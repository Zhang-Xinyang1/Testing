"""Check conditional block precedence without loading a native solver."""

from collections import defaultdict
from pathlib import Path
import sys
from time import monotonic
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

from exact_recipe_cover_graph import CapacityWindow, RecipeCovers, _compatibility, _search, arc_filter


def recipe(name, machine_bits, *, carried=0):
    signatures = tuple((bit,) for bit in machine_bits)
    supports = ({bit: 1 << index for index, bit in enumerate(machine_bits)},)
    return RecipeCovers(name, carried, 1, (sum(machine_bits),), signatures,
                        tuple((bit,) for bit in machine_bits), supports)


def neighbor_map(supports):
    neighbors = defaultdict(set)
    for left, right in supports:
        neighbors[left].add(right)
    return neighbors


class RecipeCoverGraphTests(unittest.TestCase):
    def test_opposite_orders_only_exclude_same_machine_when_cover_forces_it(self):
        recipes = (recipe('A', (1, 2)), recipe('B', (1, 2)))
        conditions = {(0, 1): {(0, 0): 0}, (1, 0): {(0, 0): 1}}
        supports, examples = _compatibility(recipes, conditions)
        self.assertEqual(supports[0, 1], (0b10, 0b01))
        self.assertEqual(examples[0]['excludedSignatures'], 2)
        self.assertEqual(examples[0]['example']['reason'], 'opposite-route-orders')
        pending = [0b01, 0b11]
        self.assertTrue(arc_filter(pending, supports, neighbor_map(supports)))
        self.assertEqual(pending, [0b01, 0b10])

    def test_paid_block_cannot_precede_the_carried_block_on_its_machine(self):
        recipes = (recipe('A', (1,), carried=1), recipe('B', (1, 2)))
        supports, rows = _compatibility(recipes, {(1, 0): {(0, 0): 1}})
        states = [0b1, 0b11]
        self.assertTrue(arc_filter(states, supports, neighbor_map(supports)))
        self.assertEqual(states, [0b1, 0b10])
        self.assertEqual(rows[0]['example']['reason'], 'route-enters-carried-state-after-paid-block')

    def test_three_way_same_machine_cycle_survives_pair_filter_but_fails_topology(self):
        recipes = tuple(recipe(name, (1,)) for name in 'ABC')
        conditions = {(0, 1): {(0, 0): 0}, (1, 2): {(0, 0): 1}, (2, 0): {(0, 0): 2}}
        supports, examples = _compatibility(recipes, conditions)
        self.assertFalse(examples)
        status, visited, cycles, _, _ = _search([1, 1, 1], recipes, conditions, {}, supports,
                                                 neighbor_map(supports), 2, monotonic() + 1)
        self.assertEqual((status, visited, cycles), ('NECESSARY_CONDITIONS_EXHAUSTED', 1, 1))

    def test_capacity_can_reject_a_topologically_valid_cover_branch(self):
        recipes = (recipe('A', (1, 2)), recipe('B', (1,)))
        capacity = CapacityWindow(1, 0, 100, 7, ((4, 0), (4,)), 4, 8)
        status, _, _, prunes, witness = _search([0b11, 1], recipes, {}, {}, {}, defaultdict(set),
                                                  5, monotonic() + 1, (capacity,))
        self.assertEqual(status, 'NECESSARY_CONDITIONS_WITNESS')
        self.assertEqual(prunes, 1)
        self.assertEqual(witness[0], [0b10, 1])


if __name__ == '__main__':
    unittest.main()
