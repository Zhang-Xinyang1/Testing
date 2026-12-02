import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from exact_proof_ledger import (COMPLETE_SCOPE, GLOBAL_RELAXATION,
                                lexicographic_levels, primary_bounds)


def proof_artifact(**changes):
    return {
        "artifact": "verified-bound.json",
        "modelScope": GLOBAL_RELAXATION,
        "cutoffRelaxation": "closed",
        "implementationSha256": "a" * 64,
        "rawDemandUpperBound": 100,
        "upperBound": 95,
        "routeUpperBound": 100,
        "verifiedIncumbent": 95,
        "thresholdWafers": 96,
        "relaxationPrimalWafers": None,
        "status": "INFEASIBLE",
        "boundSource": "infeasibleRelaxationThreshold",
        **changes,
    }


def facts(*, wip=0):
    return {"rawDemandUpperBound": 100, "fixedCpWipEventsStartingAtOrAfterMonthEnd": wip}


class ExactProofLedgerTests(unittest.TestCase):
    def test_only_global_supported_bound_can_close_primary(self):
        selected, evidence = primary_bounds(95, 100, [
            proof_artifact(modelScope="completion-relaxation-retaining-accepted-borrows"),
            proof_artifact(status="UNKNOWN"),
        ])
        self.assertEqual(selected["upperBound"], 100)
        self.assertTrue(all(not item["eligibleForGlobalBound"] for item in evidence))

        selected, evidence = primary_bounds(95, 100, [proof_artifact()])
        self.assertEqual(selected["upperBound"], 95)
        self.assertTrue(evidence[0]["eligibleForGlobalBound"])
        levels = lexicographic_levels((95, 8, 9, 1000, 1000), facts(), selected)
        self.assertEqual(levels["completedWafers"]["provenScope"], COMPLETE_SCOPE)

    def test_open_prefix_and_strict_clock_are_reported_without_inferred_proof(self):
        proof = {"upperBound": 100, "boundSource": "rawDemand"}
        levels = lexicographic_levels((95, 0, 0, 1000.25, 1000.25), facts(), proof)
        self.assertIsNone(levels["monthlyChangeovers"]["upperBound"])
        self.assertFalse(levels["monthlyChangeovers"]["strictImprovement"]["prefixProven"])
        time_target = levels["lastLot"]["strictImprovement"]
        self.assertEqual((time_target["operator"], time_target["value"]), ("<", 1000.25))
        self.assertTrue(time_target["requiresLosslessBusinessTimeDomain"])
        self.assertEqual(levels["occupiedThrough"]["status"], "open")

    def test_full_demand_can_transfer_proved_monthly_count_only_without_late_wip(self):
        proof = {"upperBound": 100, "boundSource": "rawDemand"}
        levels = lexicographic_levels((100, 0, 0, 1000, 1000), facts(), proof)
        self.assertEqual(levels["wholeChangeovers"]["provenScope"], COMPLETE_SCOPE)
        self.assertIn("whole-equals-monthly", levels["wholeChangeovers"]["lowerBoundSource"])
        with self.assertRaises(ValueError):
            lexicographic_levels((100, 0, 1, 1000, 1000), facts(), proof)
        other = lexicographic_levels((100, 0, 1, 1000, 1000), facts(wip=1), proof)
        self.assertEqual(other["wholeChangeovers"]["status"], "open")


if __name__ == "__main__":
    unittest.main()
