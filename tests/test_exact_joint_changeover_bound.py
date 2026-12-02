import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from exact_joint_changeover_bound import (
    _Row, _exact_dual, check_joint_changeover_dual, joint_full_delivery_changeover_bound,
)


START = "2026-09-01T00:00:00+08:00"


class JointRecipeCoverTests(unittest.TestCase):
    def test_rational_correction_covers_nonexact_floating_dual(self):
        # x=2 and x<=2y, where y is the charged activation. The optimum
        # is 1. Multipliers 1/2 and -1/2 recover it in exact arithmetic.
        cover = SimpleNamespace(
            activations={(0, "R"): 0}, upper=[1, 2], offset=0,
            rows=lambda: iter((_Row(True, 2, ((1, 1),)),
                               _Row(False, 0, ((1, 1), (0, -2))))),
        )
        self.assertEqual(_exact_dual(cover, 2, [(0, 1), (1, -1)]), (2, 1))
        # Without correction the equality multiplier below would incorrectly
        # yield 2. The x<=2 variable box keeps this certificate valid.
        self.assertEqual(_exact_dual(cover, 2, [(0, 2)]), (0, 0))
        with self.assertRaisesRegex(ValueError, "nonpositive"):
            _exact_dual(cover, 2, [(1, 1)])
        with self.assertRaisesRegex(ValueError, "outside"):
            _exact_dual(cover, 2, [(4, -1)])

    @unittest.skipUnless(importlib.util.find_spec("ortools"), "exact optional dependency is unavailable")
    def test_shared_machine_capacity_strictly_strengthens_recipe_by_recipe_cover(self):
        # Both recipes already occur on the first machine via fixed WIP.
        # Either 18-hour job could use that machine on its own, so their
        # separate recipe covers charge zero. The two jobs together need
        # 36 hours and must open a state on the other machine.
        data = {
            "meta": {"start": START, "days": 1},
            "eqp": [{"id": "M0", "type": "CP-A", "status": "RUN"},
                    {"id": "M1", "type": "CP-A", "status": "RUN"}],
            "recipes": [{"recipe": "R1", "cards": ["C1"]}, {"recipe": "R2", "cards": ["C2"]}],
            "flows": {"J1": [["CP1", "R1", 18 * 60]], "J2": [["CP1", "R2", 18 * 60]]},
            "lots": [[name, name, "CP-A", 1, START] for name in ("J1", "J2", "W1", "W2")],
            "wip": [
                {"lotId": "W1", "eqp": "M0", "recipe": "R1",
                 "start": "2026-08-31T23:55:00+08:00", "end": "2026-09-01T00:05:00+08:00"},
                {"lotId": "W2", "eqp": "M0", "recipe": "R2",
                 "start": "2026-09-01T00:10:00+08:00", "end": "2026-09-01T00:15:00+08:00"},
            ],
        }
        result = joint_full_delivery_changeover_bound(data, wall_seconds=5)
        self.assertEqual(result["status"], "OPTIMAL")
        self.assertEqual(result["analyticCoverLowerBound"], 0)
        self.assertEqual(result["monthlyChangeoversLowerBound"], 1)
        self.assertEqual(result["requiredMonthlyWafers"], 2)
        certificate = result["dualCertificate"]
        replay = check_joint_changeover_dual(data, certificate)
        self.assertEqual(replay["monthlyChangeoversLowerBound"], 1)
        with self.assertRaisesRegex(ValueError, "different frozen input or relaxation"):
            check_joint_changeover_dual(data, {**certificate, "modelSha256": "0" * 64})


if __name__ == "__main__":
    unittest.main()
