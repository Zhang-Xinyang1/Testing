import hashlib
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from exact_proof_evidence import TIME_UNIT, git_environment, is_commit, read_manifests, strict_target
from exact_proof_ledger import (COMPLETE_SCOPE, GLOBAL_RELAXATION, OBJECTIVES, ROOT,
                                RELEASE_TRANSFER, attempt_index, lexicographic_levels, primary_bounds,
                                recalculate_profile_capacity, recalculate_time_bound, release_primary_transfers)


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
    def test_joint_profiles_replay_known_source_across_checkout_line_endings(self):
        from exact_profile_anchor_certificate import joint_profile_anchor_certificate
        from test_exact_profile_anchor_certificate import REGIONS, fixture

        source = ROOT / "backend/exact_profile_anchor_certificate.py"
        canonical = source.read_bytes().replace(b"\r\n", b"\n")
        data = fixture()
        wrapper = {"certificate": joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS),
                   "sourceFileSha256": "frozen", "codeRevision": "verified-commit",
                   "implementationSha256": hashlib.sha256(canonical.replace(b"\n", b"\r\n")).hexdigest()}
        domain = {"data": data, "frozenCases": {"test": {"fileSha256": "frozen"}}}
        with patch("exact_proof_ledger.is_commit", return_value=True), patch(
                "exact_proof_ledger.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=canonical)):
            result, invalid = recalculate_profile_capacity(domain, [(wrapper, {}),
                (wrapper | {"sourceFileSha256": "wrong-data"}, {})])
        self.assertEqual((result["status"], result["profileCount"], result["excludedProfiles"], result["openProfiles"]),
                         ("accepted", 1, 1, 0))
        self.assertEqual(invalid["status"], "rejected")

    def test_guarded_attempt_keeps_the_recorded_clock_without_closing_proof(self):
        frozen = ROOT / "examples/exact-small.json"
        with TemporaryDirectory() as temp:
            location = Path(temp) / "attempts" / "test"
            location.mkdir(parents=True)
            event = location / "events.jsonl"
            event.write_text(json.dumps({"event": "model", "modelTimeQuantumUs": 20000000}) + "\n", encoding="utf-8")
            record = {
                "node": "root/0",
                "frozenSettings": {"modelDomain": "prefix", "objective": "completedWafers",
                                   "input": {"path": str(frozen), "sha256": hashlib.sha256(frozen.read_bytes()).hexdigest()}},
                "eventsSha256": hashlib.sha256(event.read_bytes()).hexdigest(), "stoppedForMemory": True,
                "outcome": "open", "peakPrivateBytes": 1234,
            }
            (location / "attempt.json").write_text(json.dumps(record), encoding="utf-8")
            found = list(attempt_index([Path(temp)]).values())
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][0]["modelTimeQuantumUs"], 20000000)
            self.assertFalse(found[0][0]["usedToCloseProof"])
            self.assertEqual(found[0][0]["stages"], [])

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


    def test_recalculated_changeover_bound_is_conditional_on_proved_full_delivery(self):
        certificate = {
            "status": "accepted", "requiredMonthlyWafers": 100,
            "monthlyChangeoversLowerBound": 55, "wholeChangeoversLowerBound": 55,
        }
        bound = {"upperBound": 100, "boundSource": "rawDemand"}
        levels = lexicographic_levels((99, 264, 264, 1000, 1000), facts(), bound,
                                      changeover_bounds=[certificate])
        self.assertEqual(levels["monthlyChangeovers"]["lowerBound"], 0)
        self.assertIsNone(levels["monthlyChangeovers"]["gap"])
        levels = lexicographic_levels((100, 264, 264, 1000, 1000), facts(), bound,
                                      changeover_bounds=[certificate])
        monthly = levels["monthlyChangeovers"]
        self.assertEqual((monthly["status"], monthly["gap"]), ("open", 209))
        self.assertEqual(monthly["fullDeliveryLowerBoundEvidence"]["requiredPrefix"], {"completedWafers": 100})
        whole = levels["wholeChangeovers"]
        self.assertEqual((whole["status"], whole["lowerBound"], whole["upperBound"]), ("open", 55, None))

    def test_strict_deadline_survives_open_changeover_levels_without_closing_time_levels(self):
        certificate = {"status": "accepted", "requiredMonthlyWafers": 100, "strictlyAfterRelativeMs": 850}
        bound = {"upperBound": 100, "boundSource": "rawDemand"}
        incomplete = lexicographic_levels((99, 2, 2, 1000, 1100), facts(), bound, time_bounds=[certificate])
        self.assertEqual(incomplete["lastLot"]["lowerBound"], 0)
        self.assertNotIn("fullDeliveryLowerBoundEvidence", incomplete["occupiedThrough"])
        levels = lexicographic_levels((100, 2, 2, 1000, 1100), facts(), bound, time_bounds=[certificate])
        for objective in ("lastLot", "occupiedThrough"):
            level = levels[objective]
            self.assertEqual((level["status"], level["lowerBound"], level["upperBound"]), ("open", 850, None))
            self.assertTrue(level["lowerBoundStrict"])
            self.assertFalse(level["strictImprovement"]["prefixProven"])
            self.assertEqual(level["fullDeliveryLowerBoundEvidence"]["requiredPrefix"], {"completedWafers": 100})
        with self.assertRaisesRegex(ValueError, "excluded deadline"):
            lexicographic_levels((100, 2, 2, 850, 1100), facts(), bound, time_bounds=[certificate])

    def test_deadline_evidence_binds_frozen_source_options_cutoff_and_capacity(self):
        from exact_full_delivery_time_bound import SOURCE_PATHS, full_delivery_time_bound, integer_timestamp
        from run_exact_experiment import file_sha256, sha256_json
        from test_exact_scheduler import START, data_for

        data = data_for({"A": [["CP1", "R", 120]]}, [("A", 1, START)])
        options = {"borrowTwoWaferGrace": True, "seed": 17}
        cutoff = "2026-09-01T01:00:00+08:00"
        artifact = full_delivery_time_bound(data, types=["A"], cutoff_ms=integer_timestamp(cutoff), options=options)
        self.assertEqual(artifact["status"], "CUTOFF_EXCLUDED")
        artifact.update(case="tiny", frozenFileSha256="a"*64, requestedCutoff=cutoff, nativeSolverCalled=False,
                        optionsSha256=sha256_json(options), sources={path: file_sha256(ROOT / path) for path in SOURCE_PATHS})
        domain = {"data": data, "frozenCases": {"tiny": {"fileSha256": "a"*64, "options": options}}}
        cases = [
            (artifact, "accepted"),
            (dict(artifact, frozenFileSha256="b"*64), "rejected"),
            (dict(artifact, optionsSha256=sha256_json(dict(options, seed=18))), "rejected"),
            (dict(artifact, requestedCutoff=START), "rejected"),
            (dict(artifact, usedCapacityUpperMs=artifact["usedCapacityUpperMs"]-1), "rejected"),
            (dict(artifact, sources={}), "rejected"),
            (dict(artifact, case="other"), "rejected"),
        ]
        reports = recalculate_time_bound(domain, [(record, {"artifact": "deadline.json"}) for record, _ in cases])
        self.assertEqual([row["status"] for row in reports], [status for _, status in cases])
        self.assertEqual(reports[0]["strictlyAfterRelativeMs"], 3_600_000)


class ReleasePrimaryTransferTests(unittest.TestCase):
    @staticmethod
    def domain(days, *, seed=1, grace=True, wip=None):
        return {"data": {"lots": [[f"Lot-{i}", "A", "R", 50, f"2026-12-{day:02} 08:00:00"]
                                  for i, day in enumerate(days)], "wip": wip or []},
                "referenceOptions": {"seed": seed, "borrowTwoWaferGrace": grace}}

    @staticmethod
    def case(key, primal, *candidates):
        return {"inputSha256": f"input-{key}", "domainSha256": f"domain-{key}",
                "selectedPrimaryUpperBound": primary_bounds(primal, 100, candidates)[0],
                "incumbent": {"score": {"completedWafers": primal}}}

    def test_global_release_transfer_strictly_tightens_and_closes_audited_target(self):
        domains = {"late": self.domain([2, 1], seed=7), "early": self.domain([1, 1])}
        artifact = proof_artifact(artifactSha256="b" * 64)
        cases = {"late": self.case("late", 95), "early": self.case("early", 93, artifact)}
        selected, incoming, comparisons = release_primary_transfers(domains, cases)
        evidence = selected["late"]
        self.assertEqual((evidence["boundSource"], evidence["upperBound"]), (RELEASE_TRANSFER, 95))
        self.assertEqual(evidence["sourcePrimaryUpperBound"]["artifactSha256"], "b" * 64)
        self.assertEqual(evidence["sourceInputSha256"], "input-early")
        self.assertEqual(evidence["targetInputSha256"], "input-late")
        self.assertEqual(evidence["sourceToTargetReleases"]["donorEarlierLots"], 1)
        self.assertEqual(evidence["targetToSourceReleases"]["donorLaterLots"], 1)
        self.assertEqual(comparisons[0]["leftToRight"]["equalLots"], 1)
        self.assertEqual(incoming["late"], [evidence])
        self.assertEqual(incoming["early"], [])
        self.assertTrue(evidence["selectedForTarget"])
        levels = lexicographic_levels((95, 8, 9, 1000, 1000), facts(), evidence)
        self.assertEqual(levels["completedWafers"]["provenScope"], COMPLETE_SCOPE)
        self.assertEqual(levels["completedWafers"]["upperBoundSource"], RELEASE_TRANSFER)
        self.assertEqual(levels["monthlyChangeovers"]["status"], "open")

    def test_mixed_releases_wip_options_and_restricted_bounds_cannot_tighten(self):
        earlier_with_bound = self.case("early", 91, proof_artifact())
        for early, late, status in (
            (self.domain([1, 3]), self.domain([2, 2]), "compared"),
            (self.domain([1, 1], wip=[{"x": 1}]), self.domain([2, 2]), "ineligible"),
            (self.domain([1, 1]), self.domain([2, 2], grace=False), "ineligible"),
        ):
            with self.subTest(status=status, early=early, late=late):
                cases = {"early": earlier_with_bound, "late": self.case("late", 93)}
                selected, incoming, comparisons = release_primary_transfers({"early": early, "late": late}, cases)
                self.assertEqual(comparisons[0]["status"], status)
                self.assertEqual(incoming["late"], [])
                self.assertEqual(selected["late"]["upperBound"], 100)
        domains = {"early": self.domain([1, 1]), "late": self.domain([2, 2])}
        cases = {"early": self.case("early", 91, proof_artifact(modelScope="fixed-order")),
                 "late": self.case("late", 93)}
        selected, incoming, _ = release_primary_transfers(domains, cases)
        self.assertEqual(selected["late"]["upperBound"], 100)
        self.assertFalse(incoming["late"][0]["selectedForTarget"])
        self.assertEqual(incoming["late"][0]["sourcePrimaryUpperBound"]["upperBound"], 100)


class ReviewedProofTests(unittest.TestCase):
    domain = {
        "inputSha256": "a" * 64,
        "businessOptions": {"borrowTwoWaferGrace": True},
        "domainSha256": "b" * 64,
    }
    score = (95, 8, 9, 1000.25, 1002.25)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, env=git_environment()
        ).strip()

    def blob(self, name, value):
        path = self.directory / name
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        path.write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    def proof(self, index, method, *, score=None, claim_changes=None, replay_changes=None, review_changes=None):
        score = score or self.score
        tag = f"level-{index}"
        claim = {
            **self.domain,
            "scope": COMPLETE_SCOPE,
            "objective": OBJECTIVES[index],
            "direction": "maximize" if index == 0 else "minimize",
            "prefix": dict(zip(OBJECTIVES[:index], score[:index])),
            "incumbentValue": score[index],
            "method": method,
            "clock": {"kind": "reviewed-lossless-transformation", "unit": TIME_UNIT, "quantumUs": 250},
        }
        if method == "tight-bound":
            claim["bound"] = {"direction": "upper" if index == 0 else "lower", "value": score[index]}
        else:
            claim["target"] = strict_target(index, score[index])
        claim.update(claim_changes or {})
        model = self.blob(f"{tag}-model.pb", b"synthetic model bytes")
        binding = {"claim": claim, "codeCommit": self.commit, "modelSha256": model["sha256"]}
        review = self.blob(f"{tag}-review.json", {
            "binding": binding,
            "accepted": True,
            "reviewerId": "independent-example-reviewer",
            "coverageJustification": "Synthetic complete-domain test.",
            "clockJustification": "Synthetic lossless-resolution test.",
            **(review_changes or {}),
        })
        native = {}
        for kind in ("original", "independentReplay"):
            log = self.blob(f"{tag}-{kind}.log", f"synthetic {kind} log".encode())
            result = {
                "binding": binding, "scope": COMPLETE_SCOPE, "restrictions": [],
                "logSha256": log["sha256"], "runId": f"{tag}-{kind}",
                "operatorId": kind, "engine": "Synthetic test engine",
                "parameters": {"workers": 1},
                "status": "OPTIMAL" if method == "tight-bound" else "INFEASIBLE",
            }
            if method == "tight-bound":
                result.update(bound=score[index], value=score[index])
            if kind == "independentReplay":
                result.update(replay_changes or {})
            native[kind] = {"log": log, "result": self.blob(f"{tag}-{kind}.json", result)}
        return {"claim": claim, "codeCommit": self.commit, "model": model,
                "coverageReview": review, **native}

    def levels(self, *certificates, score=None):
        manifest = self.blob("manifest.json", {"schemaVersion": 1, "certificates": list(certificates)})
        receipts, rejected = read_manifests([self.directory / manifest["path"]])
        self.assertFalse(rejected)
        return lexicographic_levels(score or self.score, facts(),
                                    {"upperBound": 100, "boundSource": "rawDemand"},
                                    domain=self.domain, receipts=receipts)

    def test_incomplete_git_config_environment_does_not_block_proof_lookup(self):
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "test.value"}):
            os.environ.pop("GIT_CONFIG_VALUE_0", None)
            is_commit.cache_clear()
            self.assertTrue(is_commit(self.commit))
            self.assertEqual(
                subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
                                        env=git_environment()).strip(),
                self.commit,
            )

    def test_independently_replayed_proofs_close_only_matching_levels_in_order(self):
        original_clock = {"kind": "original-business-clock", "unit": TIME_UNIT, "quantumUs": None}
        certificates = [self.proof(i, method, claim_changes={"clock": original_clock}) for i, method in enumerate((
            "strict-infeasibility", "tight-bound", "strict-infeasibility",
            "tight-bound", "strict-infeasibility",
        ))]
        levels = self.levels(*reversed(certificates))
        for objective, level in levels.items():
            self.assertEqual(level["provenScope"], COMPLETE_SCOPE, objective)
            self.assertEqual(level["reviewedEvidence"][0]["status"], "accepted")
        self.assertEqual(levels["completedWafers"]["upperBound"], 95)
        self.assertEqual(levels["lastLot"]["lowerBound"], 1000.25)

    def test_accepted_monthly_proof_enables_analytic_whole_transfer(self):
        score = (100, 10, 10, 1000, 1000)
        levels = self.levels(self.proof(1, "tight-bound", score=score), score=score)
        self.assertEqual(levels["monthlyChangeovers"]["status"], "proven")
        self.assertEqual(levels["wholeChangeovers"]["status"], "proven")
        self.assertIn("whole-equals-monthly", levels["wholeChangeovers"]["lowerBoundSource"])

    def test_ignored_proofs_record_why_they_do_not_close(self):
        invalid = (
            ({"claim_changes": {"scope": "fixed-order"}}, "complete production domain"),
            ({"claim_changes": {"businessOptions": {"borrowTwoWaferGrace": 1}}}, "businessOptions"),
            ({"claim_changes": {"direction": "minimize"}}, "objective or direction"),
            ({"claim_changes": {"incumbentValue": 94}}, "audited incumbent"),
            ({"claim_changes": {"target": {"operator": ">", "value": 96}}}, "target differs"),
            ({"claim_changes": {"clock": {"kind": "coarse-grid", "unit": TIME_UNIT, "quantumUs": 60}}},
             "neither original nor reviewed lossless"),
            ({"replay_changes": {"scope": "fixed-hint"}}, "restricted or unspecified"),
            ({"replay_changes": {"parameters": {"fix_variables_to_their_hinted_value": True}}}, "fixes hinted"),
            ({"replay_changes": {"status": "UNKNOWN"}}, "did not establish infeasibility"),
            ({"replay_changes": {"operatorId": "original"}}, "separate run and operator"),
            ({"review_changes": {"accepted": False}}, "not independently accepted"),
        )
        for changes, reason in invalid:
            with self.subTest(changes=changes):
                proof = self.proof(0, "strict-infeasibility", **changes)
                row = self.levels(proof)["completedWafers"]
                self.assertEqual(row["status"], "open")
                self.assertIn(reason, row["reviewedEvidence"][0]["reason"])

    def test_prefix_and_replay_artifact_binding(self):
        monthly = self.proof(1, "tight-bound")
        row = self.levels(monthly)["monthlyChangeovers"]
        self.assertIn("preceding objectives", row["reviewedEvidence"][0]["reason"])
        primary = self.proof(0, "strict-infeasibility")
        monthly = self.proof(1, "tight-bound", claim_changes={"prefix": {"completedWafers": 94}})
        row = self.levels(primary, monthly)["monthlyChangeovers"]
        self.assertIn("closed prefix", row["reviewedEvidence"][0]["reason"])
        unknown_code = {**primary, "codeCommit": "f" * 40}
        row = self.levels(unknown_code)["completedWafers"]
        self.assertIn("known full Git commit", row["reviewedEvidence"][0]["reason"])
        replay = primary["independentReplay"]["log"]["path"]
        (self.directory / replay).write_bytes(b"changed replay")
        row = self.levels(primary)["completedWafers"]
        self.assertEqual(row["status"], "open")
        self.assertIn("hash mismatch", row["reviewedEvidence"][0]["reason"])

    def test_nontight_or_disagreeing_bound_is_rejected(self):
        primary = self.proof(0, "tight-bound", replay_changes={"bound": 96})
        row = self.levels(primary)["completedWafers"]
        self.assertIn("did not reproduce the tight bound", row["reviewedEvidence"][0]["reason"])
        primary = self.proof(0, "tight-bound", replay_changes={"status": "FEASIBLE"})
        row = self.levels(primary)["completedWafers"]
        self.assertIn("different statuses", row["reviewedEvidence"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
