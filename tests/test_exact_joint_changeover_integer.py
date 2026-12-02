import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from exact_joint_changeover_integer import (
    check_integer_changeover_assignment, joint_integer_changeover_threshold,
)


def constrained_share():
    start = "2026-09-01T00:00:00+08:00"
    return {
        "meta": {"start": start, "days": 1},
        "eqp": [{"id": "M0", "type": "CP-A", "status": "RUN"},
                {"id": "M1", "type": "CP-A", "status": "RUN"}],
        "recipes": [{"recipe": "R1", "cards": ["C1"]}, {"recipe": "R2", "cards": ["C2"]}],
        "flows": {"J1": [["CP1", "R1", 18 * 60]], "J2": [["CP1", "R2", 18 * 60]]},
        "lots": [[name, name, "CP-A", 1, start] for name in ("J1", "J2", "W1", "W2")],
        "wip": [
            {"lotId": "W1", "eqp": "M0", "recipe": "R1",
             "start": "2026-08-31T23:55:00+08:00", "end": "2026-09-01T00:05:00+08:00"},
            {"lotId": "W2", "eqp": "M0", "recipe": "R2",
             "start": "2026-09-01T00:10:00+08:00", "end": "2026-09-01T00:15:00+08:00"},
        ],
    }


@unittest.skipUnless(importlib.util.find_spec("ortools"), "exact optional dependency is unavailable")
class JointIntegerThresholdTests(unittest.TestCase):
    def test_native_infeasibility_of_threshold_tightens_global_lower_bound(self):
        result = joint_integer_changeover_threshold(constrained_share(), threshold=0, wall_seconds=5)
        self.assertEqual(result["analyticCoverLowerBound"], 0)
        self.assertEqual(result["status"], "INFEASIBLE")
        self.assertTrue(result["provedNoOriginalScheduleAtOrBelowThreshold"])
        self.assertEqual(result["monthlyChangeoversLowerBound"], 1)
        self.assertNotIn("integerAssignment", result)

    def test_relaxed_assignment_is_replayable_and_does_not_tighten_bound(self):
        data = constrained_share()
        result = joint_integer_changeover_threshold(data, threshold=1, wall_seconds=5)
        self.assertEqual(result["status"], "OPTIMAL")
        self.assertFalse(result["provedNoOriginalScheduleAtOrBelowThreshold"])
        self.assertEqual(result["monthlyChangeoversLowerBound"], 0)
        assignment = result["integerAssignment"]
        check = check_integer_changeover_assignment(data, assignment)
        self.assertEqual(check["relaxationChangeoverCost"], 1)
        with self.assertRaisesRegex(ValueError, "violates row"):
            check_integer_changeover_assignment(data, {**assignment, "values": [0] * len(assignment["values"])})
        with self.assertRaisesRegex(ValueError, "different input"):
            check_integer_changeover_assignment(data, {**assignment, "threshold": 0})


if __name__ == "__main__":
    unittest.main()
