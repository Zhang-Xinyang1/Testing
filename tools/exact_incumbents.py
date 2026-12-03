"""Preserve the best independently verified schedule for each frozen instance."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
from shutil import copyfileobj
import sqlite3
import tempfile

from run_exact_experiment import (
    ROOT, SCENARIOS, file_sha256, rank, read_json, reference_summary,
    require, schedule_signature, verify_schedule, work_root,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS incumbent (
    scenario TEXT PRIMARY KEY,
    metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS improvement (
    id INTEGER PRIMARY KEY,
    scenario TEXT NOT NULL,
    metadata TEXT NOT NULL
);
"""


def materialize(source, destination, digest):
    if destination.is_file():
        require(file_sha256(destination) == digest, "archive artifact hash mismatch")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(dir=destination.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as output, source.open("rb") as input_file:
            copyfileobj(input_file, output)
        require(file_sha256(temporary) == digest, "source artifact changed during archiving")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)



def read_incumbent(database, name):
    row = database.execute("SELECT metadata FROM incumbent WHERE scenario = ?", (name,)).fetchone()
    return json.loads(row[0]) if row else None


def load_archived_incumbent(directory, digest, preferred_case):
    """Get the strongest archived schedule for the same exact frozen input."""
    database_path = directory / "incumbents.sqlite3"
    require(database_path.is_file(), "no archive database found")
    candidates = []
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=30)) as database:
        for name, encoded in database.execute("SELECT scenario, metadata FROM incumbent ORDER BY scenario"):
            metadata = json.loads(encoded)
            if metadata["inputSha256"] == digest:
                candidates.append((name, metadata))
    require(candidates, "archive has no schedule for this input fingerprint")
    name, selected = max(candidates, key=lambda item: (rank(item[1]["score"]), item[0] == preferred_case))
    artifact = directory / selected["archiveFile"]
    require(file_sha256(artifact) == selected["scheduleSha256"], "archive artifact hash mismatch")
    return artifact, selected.get("originScenario", name), selected


def consider(database, directory, name, source, candidate):
    """Install only a strict improvement and retain previous artifact files."""
    with database:
        database.execute("BEGIN IMMEDIATE")
        previous = read_incumbent(database, name)
        if previous is not None:
            require(previous["inputSha256"] == candidate["inputSha256"], "archive input fingerprint changed")
            if rank(candidate["score"]) <= rank(previous["score"]):
                return False

        destination = Path(name) / (candidate["scheduleSha256"] + ".schedule.json.gz")
        materialize(source, directory / destination, candidate["scheduleSha256"])
        metadata = dict(candidate, archiveFile=destination.as_posix())
        metadata.setdefault("originScenario", name)
        encoded = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
        database.execute(
            """
            INSERT INTO incumbent (scenario, metadata) VALUES (?, ?)
            ON CONFLICT (scenario) DO UPDATE SET metadata = excluded.metadata
            """,
            (name, encoded),
        )
        database.execute("INSERT INTO improvement (scenario, metadata) VALUES (?, ?)", (name, encoded))
    return True


def run_candidates(roots, name):
    for root in roots:
        scenario_dir = root / name
        if not scenario_dir.is_dir():
            continue
        for temperature in sorted(scenario_dir.iterdir()):
            record = temperature / "metrics.json"
            if not record.is_file():
                continue
            metric = read_json(record)
            require(metric["case"] == name, "run recorded mismatched case")
            source = {
                "run": root.name,
                "temperature": metric["temperature"],
                "mode": metric["mode"],
                "version": metric.get("version"),
                "budgetKind": metric["budgetKind"],
                "budgetSeconds": metric["budgetSeconds"],
                "wallSeconds": metric.get("wallSeconds"),
                "withinBudget": metric.get("withinBudget"),
                "sourceMetricsSha256": file_sha256(record),
                "inputSha256": metric["reference"]["inputSha256"],
            }
            schedule = temperature / "schedule.json.gz"
            if schedule.is_file() and metric.get("independentlyReplayed") is True and metric.get("nativeSolve") is False:
                yield schedule, source | {
                    "kind": "verified-replay",
                    "expectedSha256": metric["scheduleSha256"],
                    "claimedScore": metric["audit"]["score"],
                    "optimalInEntireModel": False,
                }
            if schedule.is_file() and metric.get("solverReturnedFeasible"):
                solver = metric.get("solver", {})
                yield schedule, source | {
                    "kind": "solver",
                    "expectedSha256": metric.get("scheduleSha256"),
                    "claimedScore": metric.get("audit", {}).get("score"),
                    "optimalInEntireModel": solver.get("optimal", False),
                    "newScheduleVersusHint": metric.get("newScheduleVersusHint"),
                    "stageStatuses": [(stage["objective"], stage["status"]) for stage in solver.get("stages", [])],
                }
            generated = temperature / "hint-generated.json.gz"
            if generated.is_file() and metric.get("hint", {}).get("source") == "fresh-production-solve":
                hint = metric["hint"]
                yield generated, source | {
                    "kind": "fresh-production-solve",
                    "wallSeconds": metric.get("productionHintWallSeconds"),
                    "expectedSha256": hint["scheduleSha256"],
                    "claimedScore": hint["score"],
                    "fullDecodes": hint["fullDecodes"],
                }


def audit_candidate(fixtures, data, digest, reference, artifact, source):
    require(digest == source["inputSha256"], "run input fingerprint mismatch")
    artifact_digest = file_sha256(artifact)
    expected_digest = source.pop("expectedSha256")
    if expected_digest is not None:
        require(artifact_digest == expected_digest, "run artifact hash mismatch")
    expected_score = source.pop("claimedScore")
    verify, _ = verify_schedule(fixtures, data, digest, read_json(artifact))
    if expected_score is not None:
        require(tuple(expected_score) == verify["score"], "run score differs from independent audit")
    return source | verify | {
        "scheduleSha256": artifact_digest,
        "newScheduleVersusReference": verify["businessSignature"] != reference["businessSignature"],
    }


def update_case(database, directory, fixtures, roots, name):
    data, digest, frozen_sha, _, metrics, historical = work_root(fixtures, name)
    reference = reference_summary(fixtures, name, data, digest, frozen_sha, metrics, historical)
    baseline = reference | {
        "kind": "accepted-reference",
        "optimalInEntireModel": False,
        "newScheduleVersusReference": False,
    }
    replacements = int(consider(database, directory, name, historical, baseline))
    for artifact, source in run_candidates(roots, name):
        candidate = audit_candidate(fixtures, data, digest, reference, artifact, source)
        replacements += consider(database, directory, name, artifact, candidate)
    return replacements


def share_equivalent_inputs(database, directory, fixtures):
    """Promote a stronger schedule across scenario labels for identical inputs."""
    current = [(name, read_incumbent(database, name)) for name in SCENARIOS]
    updates = {}
    for name, previous in current:
        if previous is None:
            continue
        peers = [(case, peer) for case, peer in current
                 if peer is not None and peer["inputSha256"] == previous["inputSha256"]]
        source_case, best = max(peers, key=lambda record: rank(record[1]["score"]))
        if rank(best["score"]) <= rank(previous["score"]):
            continue
        data, digest, _, _, _, reference_path = work_root(fixtures, name)
        source = directory / best["archiveFile"]
        require(file_sha256(source) == best["scheduleSha256"], "archive artifact hash mismatch")
        audited, _ = verify_schedule(fixtures, data, digest, read_json(source))
        require(tuple(best["score"]) == audited["score"], "peer score differs from independent audit")
        reference_signature = schedule_signature(read_json(reference_path))
        promoted = best | audited | {
            "originScenario": best.get("originScenario", source_case),
            "newScheduleVersusReference": audited["businessSignature"] != reference_signature,
        }
        if consider(database, directory, name, source, promoted):
            updates[name] = 1
    return updates


def audit_snapshot(directory, fixtures, incumbents):
    """Recalculate the archived schedules from their respective frozen inputs."""
    checked = {}
    for name, candidate in incumbents.items():
        require(candidate is not None, f"missing archived schedule for {name}")
        data, digest, _, _, _, reference_path = work_root(fixtures, name)
        require(candidate["inputSha256"] == digest, "archive input fingerprint mismatch")
        artifact = directory / candidate["archiveFile"]
        audit, _ = verify_schedule(fixtures, data, digest, read_json(artifact))
        require(tuple(candidate["score"]) == audit["score"], "archive score differs from independent audit")
        reference = read_json(reference_path)
        require(
            (audit["businessSignature"] != schedule_signature(reference))
            == candidate["newScheduleVersusReference"],
            "archive reference comparison changed",
        )
        checked[name] = audit
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path, help="local archive outside the repository")
    parser.add_argument("--fixtures", type=Path, help="local lot-delivery evidence root")
    parser.add_argument("--run", type=Path, action="append", default=[], help="prior experiment results directory")
    parser.add_argument("--case", action="append", choices=SCENARIOS)
    read_only = parser.add_mutually_exclusive_group()
    read_only.add_argument("--show", action="store_true", help="inspect the current archive")
    read_only.add_argument("--audit", action="store_true", help="independently recheck an archive snapshot")
    args = parser.parse_args()

    directory = args.archive.resolve()
    if directory == ROOT or ROOT in directory.parents:
        parser.error("--archive must be outside the Git worktree")
    if not args.show and args.fixtures is None:
        parser.error("--fixtures is required when updating or auditing the archive")
    if (args.show or args.audit) and args.run:
        parser.error("--run is only used when updating the archive")

    selected = list(dict.fromkeys(args.case or SCENARIOS))
    path = directory / "incumbents.sqlite3"
    read_only = args.show or args.audit
    if read_only:
        require(path.is_file(), "no archive database found")
    else:
        directory.mkdir(parents=True, exist_ok=True)
    fixtures = args.fixtures.resolve(strict=True) if args.fixtures else None
    database_uri = path.as_uri() + "?mode=ro" if read_only else str(path)
    with closing(sqlite3.connect(database_uri, uri=read_only, timeout=30)) as database:
        updates = None
        if not read_only:
            database.executescript(SCHEMA)
            roots = [run.resolve(strict=True) for run in args.run]
            updates = {
                name: update_case(database, directory, fixtures, roots, name)
                for name in selected
            }
            for name, count in share_equivalent_inputs(database, directory, fixtures).items():
                updates[name] = updates.get(name, 0) + count
        database.execute("BEGIN")
        incumbents = {name: read_incumbent(database, name) for name in selected}
        database.rollback()
        for candidate in incumbents.values():
            if candidate is not None:
                artifact = directory / candidate["archiveFile"]
                require(file_sha256(artifact) == candidate["scheduleSha256"], "archive artifact hash mismatch")
        report = {"updates": updates, "incumbents": incumbents}
        if args.audit:
            report["independentAudit"] = audit_snapshot(directory, fixtures, incumbents)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
