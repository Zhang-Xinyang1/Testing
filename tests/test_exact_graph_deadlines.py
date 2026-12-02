"""Check closing times through actual route and resource predecessors."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_graph_deadlines import closing_times


class GraphClosingTimesTest(unittest.TestCase):
    def test_cooldown_binds_same_chamber_and_route_uses_bake_release(self):
        graph = SimpleNamespace(start=0, cutoff=100, edges={(0, 1), (1, 3)}, chains=[[0, 3], [1, 2]],
                                operations=[SimpleNamespace(cooldown=ms) for ms in (0, 2, 2, 0, 0)],
                                lot_routes=[({}, [0, 1, 3]), ({}, [2]), ({}, [4])],
                                assigned=[0, 1, 1, 0, None], locked_cp=set())
        witness = SimpleNamespace(begin=(0, 10, 38, 40, 100), end=(10, 36, 64, 50, 110))
        results = closing_times(graph, witness)
        self.assertAlmostEqual(results.latest_release[1], 72)
        self.assertAlmostEqual(results.latest_block_start[1], 46)
        self.assertAlmostEqual(results.latest_block_start[0], 36)
        self.assertAlmostEqual(results.latest_block_start[3], 90)
        self.assertIsNone(results.latest_release[4])

        graph.chains = [[0, 3], [1], [2]]
        without_shared_chamber = closing_times(graph, witness)
        self.assertAlmostEqual(without_shared_chamber.latest_release[1], 90)
        self.assertAlmostEqual(without_shared_chamber.latest_block_start[0], 54)

    def test_propagates_fixed_clocks_even_on_a_late_route(self):
        graph = SimpleNamespace(start=0, cutoff=100, edges={(0, 1)}, chains=[[0], [1]],
                                operations=[SimpleNamespace(cooldown=0)] * 2, lot_routes=[({}, [0, 1])],
                                assigned=[0, 1], locked_cp={1})
        witness = SimpleNamespace(begin=(80, 95), end=(90, 105))
        result = closing_times(graph, witness)
        self.assertEqual(result.latest_release, (95, 105))
        self.assertEqual(result.latest_block_start, (85, 95))


if __name__ == '__main__':
    unittest.main()
