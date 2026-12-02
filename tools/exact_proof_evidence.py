"""Verify the file and claim bindings of independently reviewed proof receipts."""
from __future__ import annotations

from functools import lru_cache
import math
import os
from pathlib import Path
import re
import subprocess

from run_exact_experiment import ROOT, file_sha256, read_json, require, sha256_json


COMPLETE_SCOPE = "complete-production-domain"
TIME_UNIT = "milliseconds-after-planning-start"
SHA256 = re.compile(r"[0-9a-f]{64}")
GIT_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CLAIM_FIELDS = {
    "inputSha256", "domainSha256", "businessOptions", "scope", "objective",
    "direction", "prefix", "incumbentValue", "method", "clock",
}


def strict_target(index, value):
    if index == 0:
        return {"operator": ">=", "value": value + 1}
    if index <= 2:
        return {"operator": "<=", "value": value - 1}
    return {"operator": "<", "value": value}


def nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def typed_same(left, right):
    # Python otherwise equates True with 1 in dictionaries and numbers.
    if isinstance(right, bool):
        return type(left) is bool and left == right
    if type(right) in (int, float):
        return numeric(left) and left == right
    if isinstance(right, dict):
        return isinstance(left, dict) and left.keys() == right.keys() and all(
            typed_same(left[key], value) for key, value in right.items()
        )
    return type(left) is type(right) and left == right


def artifact(path, reference):
    require(isinstance(reference, dict), "invalid artifact reference")
    location, digest = reference.get("path"), reference.get("sha256")
    require(nonempty_string(location), "missing artifact path")
    require(isinstance(digest, str) and SHA256.fullmatch(digest), "invalid artifact hash")
    resolved = (path.parent / location).resolve(strict=True)
    require(file_sha256(resolved) == digest, "evidence artifact hash mismatch")
    return resolved, digest


def git_environment():
    """Remove process-scoped Git configuration from local evidence lookup."""
    return {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}
        and not key.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }


@lru_cache(maxsize=64)
def is_commit(commit):
    if not isinstance(commit, str) or not GIT_COMMIT.fullmatch(commit):
        return False
    git = subprocess.run(["git", "cat-file", "-t", commit], cwd=ROOT,
                         capture_output=True, text=True, check=False, env=git_environment())
    return git.returncode == 0 and git.stdout.strip() == "commit"


def read_manifests(paths):
    receipts = []
    rejected = []
    for path in dict.fromkeys(paths):
        base = {"manifest": path.name}
        try:
            origin = path.resolve(strict=True)
            base["manifestSha256"] = file_sha256(origin)
            data = read_json(origin)
            require(isinstance(data, dict) and type(data.get("schemaVersion")) is int
                    and data["schemaVersion"] == 1, "unsupported proof evidence manifest version")
            require(isinstance(data.get("certificates"), list), "manifest certificates must be a list")
        except OSError:
            rejected.append({**base, "status": "rejected", "reason": "manifest could not be read"})
            continue
        except (ValueError, TypeError) as error:
            rejected.append({**base, "status": "rejected", "reason": str(error)})
            continue
        for index, certificate in enumerate(data["certificates"], 1):
            provenance = {**base, "certificate": index}
            claim = certificate.get("claim") if isinstance(certificate, dict) else None
            if not isinstance(claim, dict):
                rejected.append({**provenance, "status": "rejected", "reason": "missing certificate claim"})
                continue
            receipts.append((origin, certificate, provenance))
    return receipts, rejected


def receipt_label(receipt):
    _, certificate, provenance = receipt
    claim = certificate["claim"]
    labels = {key: claim.get(key) for key in ("inputSha256", "objective", "method", "scope")}
    return {**provenance, **{key: value if isinstance(value, str) else None for key, value in labels.items()}}


def check_clock(clock):
    require(isinstance(clock, dict) and clock.keys() == {"kind", "unit", "quantumUs"}, "invalid proof clock")
    require(clock["unit"] == TIME_UNIT, "proof clock uses a different time origin or unit")
    quantum = clock["quantumUs"]
    require(quantum is None or (type(quantum) is int and quantum > 0), "invalid proof time quantum")
    require(clock["kind"] == "original-business-clock"
            or (clock["kind"] == "reviewed-lossless-transformation" and quantum is not None),
            "proof clock is neither original nor reviewed lossless")


def check_claim(claim, domain, prefix, index, objective, value):
    method = claim.get("method")
    require(method in ("strict-infeasibility", "tight-bound"), "unsupported proof method")
    proof_field = "target" if method == "strict-infeasibility" else "bound"
    require(claim.keys() == CLAIM_FIELDS | {proof_field}, "invalid proof claim fields")
    require(claim["scope"] == COMPLETE_SCOPE, "scope does not cover the complete production domain")
    for key, expected in domain.items():
        require(typed_same(claim[key], expected), f"proof {key} differs from the frozen domain")
    direction = "maximize" if index == 0 else "minimize"
    require(claim["objective"] == objective and claim["direction"] == direction,
            "proof objective or direction differs from the requested level")
    require(prefix is not None, "preceding objectives are not all proved")
    require(typed_same(claim["prefix"], prefix), "proof prefix differs from the closed prefix")
    require(typed_same(claim["incumbentValue"], value), "proof value differs from the independently audited incumbent")
    check_clock(claim["clock"])
    if method == "strict-infeasibility":
        require(typed_same(claim["target"], strict_target(index, value)), "strict-improvement target differs")
    else:
        bound = {"direction": "upper" if index == 0 else "lower", "value": value}
        require(typed_same(claim["bound"], bound), "certified bound does not meet the incumbent in the correct direction")


def check_review(path, research, binding):
    review_file, review_hash = artifact(path, research)
    review = read_json(review_file)
    require(isinstance(review, dict) and typed_same(review.get("binding"), binding),
            "coverage review is for a different model or claim")
    require(review.get("accepted") is True and nonempty_string(review.get("reviewerId")),
            "complete-domain coverage was not independently accepted")
    for key in ("coverageJustification", "clockJustification"):
        require(nonempty_string(review.get(key)), "missing coverage or business-clock justification")
    return review["reviewerId"], review_hash, review_file


def check_run(path, run, binding):
    result_file, result_hash = artifact(path, run["result"])
    log_file, log_hash = artifact(path, run["log"])
    require(result_file != log_file, "run result and log are the same file")
    result = read_json(result_file)
    require(isinstance(result, dict) and typed_same(result.get("binding"), binding),
            "run result is for a different model or claim")
    require(result.get("logSha256") == log_hash, "run result is not bound to this log")
    for key in ("runId", "operatorId", "engine"):
        require(nonempty_string(result.get(key)), "missing independent run or solver provenance")
    parameters = result.get("parameters")
    require(isinstance(parameters, dict) and parameters, "missing solver parameters")
    summary = {key: result[key] for key in ("runId", "operatorId", "engine")}
    for key in ("status", "scope"):
        summary[key] = result.get(key) if isinstance(result.get(key), str) else None
    summary["unrestrictedDecisions"] = result.get("restrictions") == []
    summary["fixesHintedDecisions"] = any(parameters.get(key) for key in (
        "fix_variables_to_their_hinted_value", "fixVariablesToTheirHintedValue",
    ))
    for key in ("value", "bound"):
        summary[key] = result.get(key) if numeric(result.get(key)) else None
    summary.update(resultSha256=result_hash, logSha256=log_hash, parametersSha256=sha256_json(parameters))
    return summary, {result_file, log_file}


def validate_status(run, claim):
    require(run["scope"] == COMPLETE_SCOPE and run["unrestrictedDecisions"],
            "run reports a restricted or unspecified decision scope")
    require(not run["fixesHintedDecisions"], "solver run fixes hinted decision values")
    status = run["status"]
    if claim["method"] == "strict-infeasibility":
        require(status == "INFEASIBLE", "strict-improvement run did not establish infeasibility")
        return
    require(status in ("OPTIMAL", "FEASIBLE"), "run status does not establish a bound")
    bound, value = run["bound"], run["value"]
    require(typed_same(bound, claim["bound"]["value"]) and numeric(value), "run did not reproduce the tight bound")
    require(value <= bound if claim["direction"] == "maximize" else value >= bound,
            "solver primal contradicts its bound")
    if status == "OPTIMAL":
        require(value == bound, "optimal run primal does not equal its bound")


def review_receipt(receipt, domain, prefix, index, objective, value):
    path, certificate, _ = receipt
    claim = certificate["claim"]
    record = receipt_label(receipt)
    try:
        check_claim(claim, domain, prefix, index, objective, value)
        require(is_commit(certificate.get("codeCommit")), "solver code is not a known full Git commit")
        model_path, model_hash = artifact(path, certificate["model"])
        binding = {"claim": claim, "modelSha256": model_hash, "codeCommit": certificate["codeCommit"]}
        record.update(modelSha256=model_hash, codeCommit=certificate["codeCommit"], clock=claim["clock"])
        reviewer, review_hash, review_path = check_review(path, certificate["coverageReview"], binding)
        record.update(coverageReviewSha256=review_hash, reviewerId=reviewer)
        first, first_paths = check_run(path, certificate["original"], binding)
        record["original"] = first
        replay, replay_paths = check_run(path, certificate["independentReplay"], binding)
        record["independentReplay"] = replay
        require(not first_paths & replay_paths and review_path != model_path
                and not {model_path, review_path} & (first_paths | replay_paths),
                "native run, replay, model and domain review artifacts must be separate")
        require(first["runId"] != replay["runId"] and first["operatorId"] != replay["operatorId"],
                "replay does not identify a separate run and operator")
        require(reviewer != first["operatorId"], "coverage review was not independent of the original run")
        validate_status(first, claim)
        validate_status(replay, claim)
        require(first["status"] == replay["status"], "original run and independent replay report different statuses")
    except OSError:
        return {**record, "status": "rejected", "reason": "evidence artifact could not be read"}
    except (KeyError, TypeError):
        return {**record, "status": "rejected", "reason": "malformed evidence artifact"}
    except ValueError as error:
        return {**record, "status": "rejected", "reason": str(error)}
    return {**record, "status": "accepted", "reason": None, "certifiedValue": value}
