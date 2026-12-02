"""Build a lexicographic proof ledger from independently audited XMC schedules."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import sqlite3
import subprocess

from exact_incumbents import audit_snapshot, read_incumbent
from exact_proof_evidence import (COMPLETE_SCOPE, TIME_UNIT, git_environment, is_commit,
                                  read_manifests, receipt_label, review_receipt, strict_target)
from run_exact_experiment import (
    DAY, OBJECTIVES, ROOT, SCENARIOS, file_sha256, input_fingerprint, parse_date, rank, read_json,
    require, resolve_wip, row_key, sha256_json, work_root,
)


PROOF_PLAN = "6d1b840e8eaae1fb556a627f37dfcf9b17380d11"
GLOBAL_RELAXATION = "global-completion-relaxation"
FULL_DELIVERY_SCOPE = "complete-production-domain-at-full-monthly-delivery"
CHANGEOVER_SOURCE = "backend/exact_changeover_bound.py"
WEIGHTED_CHANGEOVER_SOURCE = "backend/exact_weighted_changeover_bound.py"
RELEASE_TRANSFER_SOURCE = "backend/exact_release_transfer.py"
RELEASE_TRANSFER = "global-upper-bound-by-lot-release-dominance"


def archive_snapshot(archive):
    database_path = archive / "incumbents.sqlite3"
    require(database_path.is_file(), "missing incumbent archive database")
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=30)) as database:
        database.execute("BEGIN")
        schedules = {name: read_incumbent(database, name) for name in SCENARIOS}
    for case, schedule in schedules.items():
        require(schedule is not None, f"missing archived schedule for {case}")
        artifact = archive / schedule["archiveFile"]
        require(file_sha256(artifact) == schedule["scheduleSha256"], "archived artifact hash mismatch")
    return schedules


def domain_inputs(fixtures, incumbent):
    grouped = {}
    for case in SCENARIOS:
        data, digest, file_digest, options, _, _ = work_root(fixtures, case)
        grace = bool(options.get("borrowTwoWaferGrace", data.get("borrowTwoWaferGrace", False)))
        key = digest, grace
        entry = grouped.setdefault(key, {"data": data, "aliases": [], "referenceOptions": options, "frozenCases": {},
                                         "businessOptions": {"borrowTwoWaferGrace": grace}})
        entry["frozenCases"][case] = {"fileSha256": file_digest, "options": options}
        reference_options = entry["referenceOptions"]
        if reference_options is not None and (
            sha256_json({k: v for k, v in reference_options.items() if k != "seed"})
            != sha256_json({k: v for k, v in options.items() if k != "seed"})
        ):
            # A shared proof identity is not enough to establish identical frozen run controls.
            entry["referenceOptions"] = None
        entry["aliases"].append(case)
        require(incumbent[case]["inputSha256"] == digest, "archive and proof input differ")
    return grouped


def count(value):
    return type(value) is int and value >= 0


def domain_facts(data):
    start = parse_date(data["meta"]["start"])
    month_end = start + data["meta"]["days"] * DAY
    wip = resolve_wip(data)
    excluded = {row["lotKey"] for row in wip}
    excluded.update(row["lotKey"] for row in (data.get("importDiagnostics") or {}).get("excludedLots", ()))
    quantities = [row[3] for index, row in enumerate(data["lots"]) if row_key(index) not in excluded]
    require(all(type(value) in (int, float) and math.isfinite(value) and value > 0 and value == int(value)
                for value in quantities), "nonpositive or nonintegral quantity prevents a demand certificate")
    cp_machines = {m["id"] for m in data["eqp"] if "OVEN" not in m["type"].upper()}
    post_month_cp_wip = sum(
        1 for row in wip
        if not row.get("chamber") and row.get("eqp") in cp_machines and parse_date(row["start"]) >= month_end
    )
    return {
        "rawDemandUpperBound": int(sum(quantities)),
        "scorableLotCount": len(quantities),
        "fixedCpWipEventsStartingAtOrAfterMonthEnd": post_month_cp_wip,
        "monthLengthMs": month_end - start,
    }, start


def evidence_index(paths):
    by_digest = defaultdict(list)
    for path in dict.fromkeys(paths):
        hash_value = file_sha256(path)
        rows = read_json(path)
        if isinstance(rows, dict):
            rows = [rows]
        require(isinstance(rows, list), f"invalid primary-bound payload in {path.name}")
        for row in rows:
            digest = row.get("inputSha256")
            require(isinstance(digest, str), f"missing primary-bound input digest in {path.name}")
            by_digest[digest].append({
                "artifact": f"{path.parent.name}/{path.name}",
                "artifactSha256": hash_value,
                **{key: row.get(key) for key in (
                    "modelScope", "upperBound", "rawDemandUpperBound", "routeUpperBound",
                    "cutoffRelaxation", "status", "boundSource", "engine", "implementationSha256",
                    "wallBudget", "modelTimeQuantumUs", "thresholdWafers", "verifiedIncumbent",
                    "relaxationPrimalWafers",
                )},
            })
    return by_digest


def primary_bound_objection(row, demand):
    """Check that a bound artifact supports an unconditional numeric claim."""
    if row["modelScope"] != GLOBAL_RELAXATION:
        return "restricted scope"
    if row["cutoffRelaxation"] != "closed":
        return "unsupported month cutoff relaxation"
    implementation = row["implementationSha256"]
    if (not isinstance(implementation, str) or len(implementation) != 64
            or any(c not in "0123456789abcdef" for c in implementation)):
        return "missing implementation provenance"
    upper = row["upperBound"]
    if row["rawDemandUpperBound"] != demand or not count(upper) or upper > demand:
        return "bound inconsistent with raw demand"
    status, source = row["status"], row["boundSource"]
    route_upper = row["routeUpperBound"]
    threshold, prior = row["thresholdWafers"], row["verifiedIncumbent"]
    if source == "rawDemand" and status == "DEMAND_ONLY" and upper == demand:
        return None
    if not count(route_upper) or not upper <= route_upper <= demand:
        return "invalid route relaxation bound"
    if threshold is not None and (not count(prior) or not count(threshold) or threshold != prior + 1):
        return "invalid strict-improvement threshold"
    if source == "solverRelaxation" and status in ("OPTIMAL", "FEASIBLE"):
        value = row["relaxationPrimalWafers"]
        if count(value) and (threshold is None or value >= threshold) and value <= upper:
            return None
    if source == "infeasibleRelaxationThreshold" and status == "INFEASIBLE":
        if threshold is not None and upper == threshold - 1:
            return None
    if source == "route" and status == "ROUTE_THRESHOLD_INFEASIBLE":
        if threshold is not None and upper == route_upper < threshold:
            return None
    return "solver status and bound source do not support the claim"


def primary_bounds(primal, demand, candidates):
    verified = []
    selected = {"boundSource": "raw-positive-scorable-lot-demand", "upperBound": demand, "scope": COMPLETE_SCOPE}
    for candidate in candidates:
        reason = primary_bound_objection(candidate, demand)
        verified.append({**candidate, "eligibleForGlobalBound": reason is None, "exclusion": reason})
        if reason is None:
            require(candidate["upperBound"] >= primal,
                    f"global bound contradicts independently feasible schedule in {candidate['artifact']}")
            if candidate["upperBound"] < selected["upperBound"]:
                selected = {**candidate, "scope": COMPLETE_SCOPE}
    return selected, verified


def release_primary_transfers(domains, cases):
    """Bound W using the unchanged schedule of each later-release feasible plan.

    Moving releases earlier preserves that plan's start times, resource use and
    monthly wafer count. Use only each source's direct bound to keep provenance
    independent of the order in which domain pairs are visited.
    """
    from exact_release_transfer import compare_release_inputs

    selected = {key: case["selectedPrimaryUpperBound"] for key, case in cases.items()}
    incoming = {key: [] for key in cases}
    comparisons = []
    for left_key, right_key in combinations(cases, 2):
        left, right = domains[left_key], domains[right_key]
        left_options, right_options = left["referenceOptions"], right["referenceOptions"]
        label = {"leftDomainSha256": cases[left_key]["domainSha256"],
                 "rightDomainSha256": cases[right_key]["domainSha256"]}
        if left_options is None or right_options is None:
            comparisons.append({**label, "status": "ineligible", "reason": "frozen alias options differ outside seed"})
            continue
        try:
            forward = compare_release_inputs(left["data"], right["data"], left_options, right_options).report()
            reverse = compare_release_inputs(right["data"], left["data"], right_options, left_options).report()
        except ValueError as error:
            comparisons.append({**label, "status": "ineligible", "reason": str(error)})
            continue
        comparisons.append({**label, "status": "compared", "leftToRight": forward, "rightToLeft": reverse})

        for source_key, target_key, order, opposite in (
            (left_key, right_key, forward, reverse), (right_key, left_key, reverse, forward),
        ):
            if not order["donorNoLaterThanTarget"]:
                continue
            source, target = cases[source_key], cases[target_key]
            bound = source["selectedPrimaryUpperBound"]
            if bound.get("scope") != COMPLETE_SCOPE or not count(bound.get("upperBound")):
                continue
            upper = bound["upperBound"]
            require(upper >= target["incumbent"]["score"][OBJECTIVES[0]],
                    "release-transferred global upper bound contradicts the audited target incumbent")
            evidence = {
                "boundSource": RELEASE_TRANSFER, "upperBound": upper, "scope": COMPLETE_SCOPE,
                "sourceInputSha256": source["inputSha256"], "sourceDomainSha256": source["domainSha256"],
                "targetInputSha256": target["inputSha256"], "targetDomainSha256": target["domainSha256"],
                "sourcePrimaryUpperBound": bound,
                "sourceToTargetReleases": order, "targetToSourceReleases": opposite,
                "sharedNonSeedOptionsSha256": sha256_json({k: v for k, v in left_options.items() if k != "seed"}),
            }
            incoming[target_key].append(evidence)
            if upper < selected[target_key]["upperBound"]:
                selected[target_key] = evidence
    for key, transfers in incoming.items():
        for evidence in transfers:
            evidence["selectedForTarget"] = selected[key] is evidence
    return selected, incoming, comparisons


def full_delivery_evidence_index(paths, *, wrapped=False):
    by_digest = defaultdict(list)
    rejected = []
    for path in dict.fromkeys(paths):
        provenance = {"artifact": f"{path.parent.name}/{path.name}"}
        try:
            provenance["artifactSha256"] = file_sha256(path)
            result = read_json(path)
            require(isinstance(result, dict), "unrecognized full-delivery bound evidence")
            payload = result.get("certificate") if wrapped else result
            require(isinstance(payload, dict) and isinstance(payload.get("inputSha256"), str),
                    "unrecognized full-delivery bound evidence")
            by_digest[payload["inputSha256"]].append((result, provenance))
        except OSError:
            rejected.append({**provenance, "status": "rejected", "reason": "evidence could not be read"})
        except (ValueError, TypeError) as error:
            rejected.append({**provenance, "status": "rejected", "reason": str(error)})
    return by_digest, rejected


def _source_digests(data):
    normalized = data.replace(b"\r\n", b"\n")
    return {sha256(version).hexdigest() for version in (data, normalized, normalized.replace(b"\n", b"\r\n"))}


def recalculate_profile_capacity(domain, evidence):
    if not evidence:
        return []
    from exact_profile_anchor_certificate import EXCLUDED, profile_capacity_source, replay_profile_capacity_evidence

    # Verify the recorded implementation at its own commit, then
    # reconstruct every certificate field with the current implementation.
    frozen_sources = {item["fileSha256"] for item in domain["frozenCases"].values()}
    reports = []
    for wrapper, provenance in evidence:
        report = dict(provenance)
        try:
            require(wrapper.get("sourceFileSha256") in frozen_sources, "frozen profile input hash mismatch")
            commit = wrapper["codeRevision"]
            require(isinstance(commit, str) and is_commit(commit), "unknown profile implementation commit")
            source_path = profile_capacity_source(wrapper["certificate"])
            blob = subprocess.run(["git", "cat-file", "blob", f"{commit}:{source_path}"], cwd=ROOT,
                                  capture_output=True, check=False, env=git_environment())
            require(blob.returncode == 0 and wrapper.get("implementationSha256") in _source_digests(blob.stdout),
                    "profile implementation differs from its recorded Git commit")
            checked = replay_profile_capacity_evidence(domain["data"], wrapper["certificate"])
            excluded = [row["profileSha256"] for row in checked["profiles"] if row["outcome"] == EXCLUDED]
            report.update(status="accepted", reason=None, recalculated=True, scope=checked["scope"],
                          method=checked["method"], codeRevision=commit, certificateSha256=checked["certificateSha256"],
                          jointTableSha256=checked["jointTableSha256"], threshold=checked["threshold"],
                          fullDeliveryWafers=checked["completeMonthlyWafers"], profileCount=checked["profileCount"],
                          typedCardCover=checked.get("typedCardCover", False), excludedProfiles=len(excluded),
                          prefixIdleAnchor=checked.get("prefixIdleAnchor"),
                          lastMonthlyFinishMs=checked.get("lastMonthlyFinishMs",
                                                          checked.get("gridPrefixCapacity", {}).get("lastMonthlyFinishMs")),
                          openProfiles=checked["profileCount"] - len(excluded), excludedProfileSha256=excluded)
        except (ValueError, TypeError, KeyError, OSError) as error:
            report.update(status="rejected", reason=str(error))
        reports.append(report)
    return reports


def recalculate_changeover_bound(data, evidence):
    if not evidence:
        return []
    from exact_changeover_bound import full_delivery_changeover_bound
    from exact_weighted_changeover_bound import METHOD, weighted_changeover_certificate

    reports = []
    for recorded, provenance in evidence:
        commit = recorded.get("codeCommit")
        report = dict(provenance)
        for key in ("codeCommit", "implementationSha256", "scope"):
            value = recorded.get(key)
            report[key] = value if isinstance(value, str) else None
        for key in ("requiredMonthlyWafers", "monthlyChangeoversLowerBound", "wholeChangeoversLowerBound"):
            value = recorded.get(key)
            report[key] = value if count(value) else None
        try:
            require(recorded.get("scope") == FULL_DELIVERY_SCOPE, "bound is outside the original calendar domain")
            method = recorded.get("method")
            if method == METHOD:
                source_path = WEIGHTED_CHANGEOVER_SOURCE
                parameters = ("recipePrep", "cardPrep", "conservativeCalendar")
                require(all(type(recorded.get(key)) is bool for key in parameters)
                        and type(recorded.get("machineCapacity", False)) is bool, "missing weighted bound settings")
                regions = [(row["types"], row["weight"]) for row in recorded["regions"]]
                result = weighted_changeover_certificate(data, regions, through=recorded["through"],
                    recipe_prep=recorded["recipePrep"], card_prep=recorded["cardPrep"],
                    conservative=recorded["conservativeCalendar"], machine_capacity=recorded.get("machineCapacity", False))
                report.update(method=method, regions=result["regions"],
                              finalBudgetComparison=result["budgetComparisons"][-1],
                              weightedCapacityUpperMs=result["weightedCapacityUpperMs"])
            else:
                require(method is None, "unknown full-delivery lower bound method")
                source_path = CHANGEOVER_SOURCE
                result = full_delivery_changeover_bound(data)
            code = (ROOT / source_path).read_bytes()
            implementation = sha256(code).hexdigest()
            require(recorded.get("implementationSha256") in _source_digests(code),
                    "bound implementation digest differs from the code available to replay")
            require(isinstance(commit, str) and is_commit(commit), "unknown bound implementation commit")
            source = subprocess.run(["git", "cat-file", "blob", f"{commit}:{source_path}"],
                                    cwd=ROOT, capture_output=True, check=False, env=git_environment())
            require(source.returncode == 0
                    and source.stdout.replace(b"\r\n", b"\n") == code.replace(b"\r\n", b"\n"),
                    "implementation source does not match the claimed Git commit")
            git_source = sha256(source.stdout).hexdigest()
            require(all(json.dumps(recorded.get(key), sort_keys=True, allow_nan=False)
                        == json.dumps(value, sort_keys=True, allow_nan=False)
                        for key, value in result.items()), "recalculated bounds or witnesses differ from the artifact")
        except (ValueError, TypeError, KeyError) as error:
            reports.append({**report, "status": "rejected", "reason": str(error)})
        else:
            reports.append({**report, "status": "accepted", "reason": None,
                            "recalculated": True, "recalculatedImplementationSha256": implementation,
                            "gitSourceSha256": git_source})
    return reports


def recalculate_time_bound(domain, evidence):
    if not evidence:
        return []
    from exact_full_delivery_time_bound import (METHOD, SCOPE, SOURCE_PATHS, TYPED_CARD_SOURCE_PATHS,
                                                full_delivery_time_bound, integer_timestamp)

    source_files = {path: (ROOT / path).read_bytes() for path in TYPED_CARD_SOURCE_PATHS}
    reports = []
    for recorded, provenance in evidence:
        report = dict(provenance, method=METHOD)
        try:
            require(recorded.get("method") == METHOD and recorded.get("scope") == SCOPE,
                    "unknown full-delivery time certificate or scope")
            case = recorded["case"]
            require(isinstance(case, str) and case in domain["frozenCases"],
                    "certificate scenario is outside this frozen proof domain")
            source = domain["frozenCases"][case]
            options = source["options"]
            require(recorded.get("frozenFileSha256") == source["fileSha256"], "frozen file hash mismatch")
            require(recorded.get("optionsSha256") == sha256_json(options), "frozen options hash mismatch")
            tightened = recorded.get("typedCardCover", False)
            require(type(tightened) is bool, "invalid typed-card settings")
            paths = TYPED_CARD_SOURCE_PATHS if tightened else SOURCE_PATHS
            recorded_sources = recorded.get("sources", {})
            require(isinstance(recorded_sources, dict) and recorded_sources.keys() == set(paths)
                    and all(recorded_sources[path] in _source_digests(source_files[path]) for path in paths),
                    "time certificate source hash mismatch")
            current_sources = {path: sha256(source_files[path]).hexdigest() for path in paths}
            require(recorded.get("nativeSolverCalled") is False, "unrecognized time replay provenance")
            cutoff = recorded["cutoffMs"]
            require(type(cutoff) is int and cutoff == integer_timestamp(recorded["requestedCutoff"]),
                    "cutoff differs from the recorded absolute timestamp")
            types = recorded["types"]
            require(isinstance(types, list) and all(isinstance(group, str) for group in types),
                    "missing time certificate type settings")
            result = full_delivery_time_bound(domain["data"], types=types, cutoff_ms=cutoff, options=options,
                                              grace_window=recorded["graceWindow"], typed_card_cover=tightened)
            require(all(json.dumps(recorded.get(key), sort_keys=True, allow_nan=False)
                        == json.dumps(value, sort_keys=True, allow_nan=False)
                        for key, value in result.items()), "recalculated deadline or capacity witness differs")
            require(result["status"] == "CUTOFF_EXCLUDED", "capacity replay does not exclude the cutoff")
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError) as error:
            reports.append({**report, "status": "rejected", "reason": str(error)})
        else:
            reports.append({
                **report, "status": "accepted", "reason": None, "recalculated": True, "scope": SCOPE,
                "case": case, "frozenFileSha256": source["fileSha256"], "optionsSha256": sha256_json(options),
                "requiredMonthlyWafers": result["requiredMonthlyWafers"], "types": result["types"],
                "graceWindow": result["graceWindow"], "cutoffMs": cutoff, "requestedCutoff": recorded["requestedCutoff"],
                "typedCardCover": tightened,
                "strictlyAfterRelativeMs": cutoff - result["originMs"], "mandatoryWorkMs": result["mandatoryWorkMs"],
                "capacityUpperMs": result["usedCapacityUpperMs"], "shortageMs": result["shortageMs"],
                "recalculatedSourceSha256": current_sources,
            })
    return reports


def lexicographic_levels(score, facts, primary, *, domain=None, receipts=(), changeover_bounds=(), time_bounds=()):
    demand = facts["rawDemandUpperBound"]
    no_future_cp_wip = facts["fixedCpWipEventsStartingAtOrAfterMonthEnd"] == 0
    require(score[0] <= demand and score[1] <= score[2] and 0 <= score[3] <= score[4],
            "independently verified scores contradict basic production bounds")
    whole_equals_monthly = score[0] == demand and no_future_cp_wip
    if whole_equals_monthly:
        require(score[1] == score[2], "full demand without post-month CP WIP requires equal changeover counts")
    records = {}
    proven_prefix = {}
    required_prefix = {}
    for index, (objective, value) in enumerate(zip(OBJECTIVES, score)):
        prefix_proven = len(proven_prefix) == index
        lower, upper = (value, primary["upperBound"]) if index == 0 else (0, value if prefix_proven else None)
        lower_source = "independently-verified-incumbent" if index == 0 else "nonnegative-count-or-plan-offset"
        upper_source = primary["boundSource"] if index == 0 else (
            "independently-verified-incumbent-under-proved-prefix" if prefix_proven else None
        )
        selected_changeover_bound = None
        selected_time_bound = None
        lower_strict = False
        if index in (1, 2) and proven_prefix.get(OBJECTIVES[0]) == demand:
            field = objective + "LowerBound"
            eligible = [row for row in changeover_bounds if row["status"] == "accepted"
                        and row["requiredMonthlyWafers"] == demand]
            if eligible:
                selected_changeover_bound = max(eligible, key=lambda row: row[field])
                lower = selected_changeover_bound[field]
                require(lower <= value, "full-delivery lower bound exceeds the independently feasible schedule")
                lower_source = ("recalculated-full-delivery-weighted-cp-capacity" if selected_changeover_bound.get("method")
                                else "recalculated-full-delivery-recipe-cover")
        if index == 2 and prefix_proven and whole_equals_monthly:
            # All positive-quantity, scorable lots must finish before the month
            # boundary at this W. Their CP starts precede their own completion.
            # No fixed CP WIP starts outside the month on the right.
            lower, lower_source = score[1], "whole-equals-monthly-at-full-delivery-without-post-month-cp-wip"
        if index == 4 and prefix_proven:
            # The production evaluator defines H as max(last lot, last resource).
            lower, lower_source = score[3], "occupied-through-includes-last-lot"
        if index >= 3 and proven_prefix.get(OBJECTIVES[0]) == demand:
            eligible = [row for row in time_bounds if row["status"] == "accepted"
                        and row["requiredMonthlyWafers"] == demand]
            if eligible:
                selected_time_bound = max(eligible, key=lambda row: row["strictlyAfterRelativeMs"])
                deadline = selected_time_bound["strictlyAfterRelativeMs"]
                require(deadline < value, "excluded deadline contradicts the independently feasible schedule")
                if deadline >= lower:
                    lower, lower_source = deadline, "recalculated-full-delivery-cp-deadline"
                    lower_strict = True
        certificates = [
            review_receipt(receipt, domain, proven_prefix if prefix_proven else None, index, objective, value)
            for receipt in receipts if receipt[1]["claim"].get("objective") == objective
        ]
        accepted = next((evidence for evidence in certificates if evidence["status"] == "accepted"), None)
        if accepted:
            source = "independently-reviewed-" + accepted["method"]
            if index == 0:
                upper, upper_source = value, source
            else:
                lower, lower_source = value, source
                lower_strict = False
        proven = prefix_proven and lower == upper
        target = strict_target(index, value)
        if index >= 3:
            target["requiresLosslessBusinessTimeDomain"] = True
        records[objective] = {
            "status": "proven" if proven else "open",
            "provenScope": COMPLETE_SCOPE if proven else None,
            "incumbentValue": value,
            "unit": "wafers" if index == 0 else "changeovers" if index <= 2 else TIME_UNIT,
            "lowerBound": lower,
            "lowerBoundSource": lower_source,
            "lowerBoundStrict": lower_strict,
            "upperBound": upper,
            "upperBoundSource": upper_source,
            "gap": upper - lower if upper is not None else None,
            "reviewedEvidence": certificates,
            "strictImprovement": {
                **target, "requiredPrefix": dict(required_prefix),
                "provedPrefix": dict(proven_prefix), "prefixProven": prefix_proven,
                "ruledOut": proven,
            },
        }
        selected_full_delivery_bound = selected_changeover_bound or selected_time_bound
        if selected_full_delivery_bound is not None:
            records[objective]["fullDeliveryLowerBoundEvidence"] = {
                "requiredPrefix": {OBJECTIVES[0]: demand},
                **selected_full_delivery_bound,
            }
        if index == 2 and whole_equals_monthly:
            records[objective]["derivedIdentity"] = {
                "equals": OBJECTIVES[1],
                "requiresProvenFullDelivery": demand,
                "fixedCpWipEventsStartingAtOrAfterMonthEnd": 0,
                "closureRequiresProvedMonthlyChangeovers": True,
            }
        required_prefix[objective] = value
        if proven:
            proven_prefix[objective] = value
    return records


ATTEMPT_STAGE_FIELDS = ("objective", "status", "value", "bound", "boundScope",
                        "previousObjectivesProven", "wallSeconds", "branches", "modelProtoSha256")


def _proof_queue_attempt(path, attempt):
    settings = attempt.get("frozenSettings")
    if not isinstance(settings, dict) or not isinstance(settings.get("input"), dict) or not attempt.get("node"):
        return None
    frozen = settings["input"]
    if not isinstance(frozen.get("path"), str) or not frozen["path"]:
        return None
    source = Path(frozen["path"])
    if not source.is_file() or file_sha256(source) != frozen.get("sha256"):
        return None
    payload = read_json(source)
    fingerprint = input_fingerprint(payload.get("input", payload))
    if attempt.get("inputSha256") not in (None, fingerprint):
        return None
    code = attempt.get("reproducedCode") or settings.get("code", {})
    model = {}
    events = path.with_name("events.jsonl")
    if attempt.get("actualQuantumUs") is None and events.is_file() and file_sha256(events) == attempt.get("eventsSha256"):
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    break
                if isinstance(event, dict) and event.get("event") == "model":
                    model = event
                    break
    return fingerprint, {
        "run": path.parent.parent.parent.name, "node": attempt["node"],
        "artifactSha256": file_sha256(path), "eventLogSha256": attempt.get("eventsSha256"),
        "solverLogSha256": attempt.get("logSha256"), "resultSha256": attempt.get("resultSha256"),
        "partitionSha256": attempt.get("partitionSha256"), "sourceRevision": code.get("revision"),
        "engine": code.get("ortools"), "modelMode": settings.get("modelDomain", "full"),
        "modelTimeQuantumUs": attempt.get("actualQuantumUs") or model.get("modelTimeQuantumUs"),
        "requestedQuantumUs": settings.get("timeQuantumUs"),
        "sourceTimeQuantumUs": attempt.get("sourceTimeQuantumUs") or model.get("sourceTimeQuantumUs"),
        "timeAnchorQuantumUs": attempt.get("timeAnchorQuantumUs") or model.get("timeAnchorQuantumUs"),
        "wallBudget": attempt.get("wallBudgetSeconds"), "peakPrivateBytes": attempt.get("peakPrivateBytes"),
        "stoppedForMemory": attempt.get("stoppedForMemory"), "strictObjective": settings.get("objective"),
        "strictImprovement": attempt.get("strictImprovement"), "strictTarget": attempt.get("strictTarget"),
        "assumedPrefix": attempt.get("assumedPrefix"), "outcome": attempt.get("outcome"),
        "stages": [{key: stage.get(key) for key in ATTEMPT_STAGE_FIELDS}
                   for stage in attempt.get("stages") or () if isinstance(stage, dict)],
        "usedToCloseProof": False,
    }


def attempt_index(sources):
    by_digest = defaultdict(list)
    files = {
        item for path in sources
        for item in ((*path.rglob("metrics.json"), *path.rglob("attempt.json")) if path.is_dir() else (path,))
    }
    for path in sorted(files):
        metric = read_json(path)
        if path.name == "attempt.json":
            trace = _proof_queue_attempt(path, metric)
            if trace is not None:
                by_digest[trace[0]].append(trace[1])
            continue
        reference = metric.get("reference", {})
        solver = metric.get("solver", {})
        digest = reference.get("inputSha256")
        if not digest:
            continue
        event_log = path.with_name("events.jsonl")
        by_digest[digest].append({
            "run": path.parent.parent.parent.name,
            "case": metric.get("case"),
            "artifactSha256": file_sha256(path),
            "eventLogSha256": file_sha256(event_log) if event_log.is_file() else None,
            "sourceRevision": (metric.get("version") or {}).get("revision"),
            "engine": solver.get("engine"),
            "temperature": metric.get("temperature"),
            "modelMode": metric.get("mode"),
            "modelTimeQuantumUs": solver.get("modelTimeQuantumUs"),
            "wallBudget": metric.get("budgetSeconds"),
            "strictObjective": (solver.get("strictImprovement") or {}).get("objective"),
            "stages": [{key: stage.get(key) for key in ATTEMPT_STAGE_FIELDS} for stage in solver.get("stages", ())],
            "usedToCloseProof": False,
        })
    return by_digest


def build_ledger(fixtures, archive, bounds, attempts, reviewed_evidence=(), changeover_bounds=(), time_bounds=(),
                 profile_capacity=()):
    snapshots = archive_snapshot(archive)
    audits = audit_snapshot(archive, fixtures, snapshots)
    domains = domain_inputs(fixtures, snapshots)
    primary_evidence = evidence_index(bounds)
    attempt_evidence = attempt_index(attempts)
    manifests, rejected = read_manifests(reviewed_evidence)
    changeover_evidence, unmatched_changeover = full_delivery_evidence_index(changeover_bounds)
    time_evidence, unmatched_time = full_delivery_evidence_index(time_bounds)
    profile_evidence, unmatched_profiles = full_delivery_evidence_index(profile_capacity, wrapped=True)
    certificates = defaultdict(list)
    known_digests = {digest for digest, _ in domains}
    for group, rejected_bounds in ((changeover_evidence, unmatched_changeover), (time_evidence, unmatched_time),
                                   (profile_evidence, unmatched_profiles)):
        for digest, unmatched in group.items():
            if digest not in known_digests:
                rejected_bounds.extend({**label, "inputSha256": digest, "status": "rejected",
                                        "reason": "input is outside this ledger"}
                                       for _, label in unmatched)
    for receipt in manifests:
        label = receipt_label(receipt)
        if label["inputSha256"] in known_digests and label["objective"] in OBJECTIVES:
            certificates[label["inputSha256"]].append(receipt)
        else:
            rejected.append({**label, "status": "rejected", "reason": "input or objective is outside this ledger"})
    cases = {}
    for key, domain in domains.items():
        digest, _ = key
        facts, start = domain_facts(domain["data"])
        name = max(domain["aliases"], key=lambda case: rank(audits[case]["score"]))
        audit, incumbent = audits[name], snapshots[name]
        require(not audit["hardViolations"], f"hard violations found in {name}")
        require(domain["businessOptions"]["borrowTwoWaferGrace"] or audit["borrowGraceCount"] == 0,
                f"archived schedule uses a borrow exception outside the proof domain in {name}")
        score = tuple(audit["score"][:3]) + tuple(value - start for value in audit["score"][3:])
        primary, evidence = primary_bounds(score[0], facts["rawDemandUpperBound"], primary_evidence[digest])
        identity = dict(inputSha256=digest, businessOptions=domain["businessOptions"],
                        domainSha256=sha256_json((digest, domain["businessOptions"])))
        recipe_bounds = recalculate_changeover_bound(domain["data"], changeover_evidence[digest])
        deadline_bounds = recalculate_time_bound(domain, time_evidence[digest])
        levels = lexicographic_levels(score, facts, primary, domain=identity, receipts=certificates[digest],
                                      changeover_bounds=recipe_bounds, time_bounds=deadline_bounds)
        top_level = levels[OBJECTIVES[0]]
        if top_level["upperBound"] < primary["upperBound"]:
            chosen = next(row for row in top_level["reviewedEvidence"] if row["status"] == "accepted")
            primary = {"boundSource": top_level["upperBoundSource"], "upperBound": top_level["upperBound"],
                       "scope": COMPLETE_SCOPE, "manifestSha256": chosen["manifestSha256"],
                       "certificate": chosen["certificate"]}
        cases[key] = {
            "canonicalCase": domain["aliases"][0],
            "scenarioAliases": domain["aliases"],
            **identity,
            **facts,
            "incumbent": {
                "sourceScenario": incumbent.get("originScenario") or name,
                "run": incumbent.get("run"),
                "kind": incumbent["kind"],
                "solverMode": incumbent.get("mode"),
                "scheduleSha256": incumbent["scheduleSha256"],
                "sourceMetricsSha256": incumbent.get("sourceMetricsSha256"),
                "independentlyVerified": True,
                "hardViolationCount": len(audit["hardViolations"]),
                "score": dict(zip(OBJECTIVES, score)),
            },
            "selectedPrimaryUpperBound": primary,
            "primaryBoundArtifacts": evidence,
            "fullDeliveryChangeoverArtifacts": recipe_bounds,
            "fullDeliveryTimeArtifacts": deadline_bounds,
            "fullDeliveryProfileCapacityArtifacts": recalculate_profile_capacity(domain, profile_evidence[digest]),
            "solverAttempts": attempt_evidence[digest],
            "levels": levels,
            "allLevelsProven": all(item["status"] == "proven" for item in levels.values()),
        }
    selected, transfers, comparisons = release_primary_transfers(domains, cases)
    for key, case in cases.items():
        case["releasePrimaryBoundTransfers"] = transfers[key]
        if selected[key] is case["selectedPrimaryUpperBound"]:
            continue
        case["selectedPrimaryUpperBound"] = selected[key]
        score = tuple(case["incumbent"]["score"][objective] for objective in OBJECTIVES)
        identity = {field: case[field] for field in ("inputSha256", "businessOptions", "domainSha256")}
        levels = lexicographic_levels(score, case, selected[key], domain=identity,
                                      receipts=certificates[key[0]],
                                      changeover_bounds=case["fullDeliveryChangeoverArtifacts"],
                                      time_bounds=case["fullDeliveryTimeArtifacts"])
        case["levels"] = levels
        case["allLevelsProven"] = all(item["status"] == "proven" for item in levels.values())
    return {
        "schemaVersion": 6,
        "releaseComparisonImplementationSha256": file_sha256(ROOT / RELEASE_TRANSFER_SOURCE),
        "releaseComparisons": comparisons,
        "unmatchedReviewedEvidence": rejected,
        "unmatchedFullDeliveryChangeoverEvidence": unmatched_changeover,
        "unmatchedFullDeliveryTimeEvidence": unmatched_time,
        "unmatchedFullDeliveryProfileEvidence": unmatched_profiles,
        "referenceProofPlanCommit": PROOF_PLAN,
        "generatorRevision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, env=git_environment()
        ).strip(),
        "generatorSha256": file_sha256(Path(__file__)),
        "uniqueInputCount": len(cases),
        "levelsProven": sum(
            item["status"] == "proven" for case in cases.values() for item in case["levels"].values()
        ),
        "cases": list(cases.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", required=True, type=Path, help="local frozen fixture evidence root")
    parser.add_argument("--archive", required=True, type=Path, help="local incumbent archive")
    parser.add_argument("--primary-bound", action="append", type=Path, default=[],
                        help="aggregate or per-case JSON from the independent primary bound tool")
    parser.add_argument("--attempt", action="append", type=Path, default=[],
                        help="optional solver metrics or proof queue attempt JSON or directory for traceability")
    parser.add_argument("--reviewed-evidence", action="append", type=Path, default=[],
                        help="local manifest of independently reviewed and replayed global proof receipts")
    parser.add_argument("--full-delivery-changeover-bound", action="append", type=Path, default=[],
                        help="local recipe-cover bound artifact to recalculate against frozen input")
    parser.add_argument("--full-delivery-time-bound", action="append", type=Path, default=[],
                        help="local integer deadline certificate to recalculate against frozen input and options")
    parser.add_argument("--full-delivery-profile-capacity", action="append", type=Path, default=[],
                        help="local joint type profile capacity certificate to replay and index")
    parser.add_argument("--out", type=Path, help="output aggregate ledger JSON")
    args = parser.parse_args()
    result = build_ledger(args.fixtures.resolve(strict=True), args.archive.resolve(strict=True),
                          args.primary_bound, args.attempt, args.reviewed_evidence,
                          args.full_delivery_changeover_bound, args.full_delivery_time_bound,
                          args.full_delivery_profile_capacity)
    text = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
