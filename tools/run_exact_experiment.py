"""Run CP-SAT experiments on externally supplied frozen XMC fixtures."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import hashlib
import importlib.metadata
import json
import math
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from input_rules import resolve_wip, row_key
from scheduler import DAY, HOUR, calendar_snapshot, input_fingerprint, parse_date


REFERENCE_REVISION = "405062afc74612e86485b53c5e4fdd8af3db3d0e"
REFERENCE_ROUND = "prod-405062a-overall"
OBJECTIVES = (
    "completedWafers",
    "monthlyChangeovers",
    "wholeChangeovers",
    "lastLot",
    "occupiedThrough",
)
SOLUTION_STATUSES = {"FEASIBLE", "OPTIMAL"}


@dataclass(frozen=True)
class Scenario:
    fixture: str
    seed: int
    threshold: tuple[int, int, int]


SCENARIOS = {
    "nine": Scenario("nine", 73129, (10321, 433, 512)),
    "thirteen": Scenario("thirteen", 48117, (10030, 359, 434)),
    "wip": Scenario("wip", 73129, (10141, 467, 560)),
    "thirteen-seed73129": Scenario("thirteen", 73129, (10030, 359, 434)),
    "five": Scenario("five", 73129, (10163, 471, 549)),
    "single": Scenario("single", 73129, (10049, 564, 677)),
    "altseed": Scenario("altseed", 73130, (10132, 469, 552)),
    "allcp": Scenario("allcp", 73129, (9823, 583, 661)),
}


def require(condition, description):
    if not condition:
        raise ValueError(description)


def read_json(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig") as file:
        return json.load(file)


def write_json(path, value):
    encoded = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    path.write_text(encoded + "\n", encoding="utf-8")


def write_gzip(path, value):
    with gzip.open(path, mode="wt", encoding="utf-8", compresslevel=3) as file:
        json.dump(value, file, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def file_sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def sha256_json(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def current_version():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()

    sources = [Path(__file__), *sorted((ROOT / "backend").glob("exact_*.py"))]
    archive_tool = ROOT / "tools" / "exact_incumbents.py"
    if archive_tool.is_file():
        sources.append(archive_tool)
    return {
        "revision": git("rev-parse", "HEAD"),
        "worktreeDirty": bool(git("status", "--porcelain")),
        "sources": {str(path.relative_to(ROOT)): file_sha256(path) for path in sources},
        "python": sys.version,
        "ortools": importlib.metadata.version("ortools"),
    }


def work_root(fixtures, name):
    scenario = SCENARIOS[name]
    frozen = fixtures / "frozen_baseline"
    manifest = read_json(frozen / "frozen-input-manifest.json")
    frozen_record = manifest["cases"][scenario.fixture]
    input_path = frozen / frozen_record["file"]
    frozen_sha = file_sha256(input_path)
    require(frozen_sha == frozen_record["fileSha256"], "frozen file hash mismatch")
    frozen_case = read_json(input_path)
    data = frozen_case["input"]
    digest = input_fingerprint(data)
    require(
        digest == frozen_record["inputSha256"] == frozen_case["inputSha256"],
        "frozen input fingerprint mismatch",
    )
    round_name = REFERENCE_ROUND
    if name != scenario.fixture:
        round_name += "-seed73129"
    case_dir = fixtures / "independent_acceptance" / "runs" / round_name / "on" / scenario.fixture
    metrics = read_json(case_dir / "metrics.json")
    options = read_json(case_dir / "options.json")
    require(metrics["commit"] == REFERENCE_REVISION, "reference revision mismatch")
    require(metrics["inputSha256"] == digest, "reference input fingerprint mismatch")
    require(metrics["optionsSha256"] == sha256_json(options), "reference options hash mismatch")
    require(options["seed"] == scenario.seed, "reference seed mismatch")
    require(options["optimizationObjective"] == "overall-mps", "reference objective mismatch")
    return data, digest, frozen_sha, options, metrics, case_dir / "schedule.json.gz"


def task_id(task):
    return task["lotKey"], task["opIndex"]


def cp_entry(task):
    return (
        task_id(task), task["machine"], task["recipe"], task["card"],
        task["blockStart"], task["start"], task["end"],
    )


def normalized_numbers(value):
    if isinstance(value, (tuple, list)):
        return [normalized_numbers(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def schedule_signature(schedule):
    """Ignore generated batch IDs and display metadata when detecting changes."""
    routes = []
    members = {}
    for lot in schedule["lots"]:
        key = lot["key"]
        timings = []
        for task in lot["routeTasks"]:
            if "batchId" in task:
                members.setdefault(task["batchId"], []).append((key, task["opIndex"]))
            timings.append((task["opIndex"], task["start"], task["end"]))
        routes.append((key, lot["complete"], timings))
    cp = sorted(cp_entry(t) for t in schedule["cpTasks"])
    bake = sorted(
        (tuple(sorted(members[b["id"]])), b["recipe"], b["chamber"], b["start"], b["end"])
        for b in schedule["batches"]
    )
    calendar = sorted(
        (b["id"], b["eqp"], b["status"], b.get("start"), b.get("end"))
        for b in schedule["borrows"]
    )
    pm = sorted((p["id"], p["start"], p["end"], sorted(p["resources"])) for p in schedule["pmRecords"])
    return sha256_json(normalized_numbers((sorted(routes), cp, bake, calendar, pm)))


def rank(score):
    return (score[0], *(-value for value in score[1:]))


def check_calendars(data, wip, schedule):
    nominal_borrows, issues = calendar_snapshot(dict(data, wip=wip))
    require(not issues, "frozen calendar cannot be reconstructed")
    by_id = {record["id"]: record for record in schedule["borrows"]}
    require(len(by_id) == len(schedule["borrows"]) == len(nominal_borrows), "invalid borrow record count")
    for nominal in nominal_borrows:
        actual = by_id[nominal["id"]]
        require(actual["req"] == nominal["req"] and actual["eqp"] == nominal["eqp"], "borrow request changed")
        if "grace" not in actual:
            require(actual["status"] == nominal["status"], "borrow cancellation status changed")
        if actual["status"] != "cancel":
            duration = nominal["req"]["hours"] * HOUR
            require(math.isclose(actual["end"] - actual["start"], duration, rel_tol=0,
                                 abs_tol=math.ulp(actual["end"])), "borrow duration changed")

    oven_ids = {row["id"] for row in data["eqp"] if "OVEN" in row["type"]}
    chamber_count = int(data.get("bakeResources", {}).get("chambers", 4))
    chambers = {oven: [f"{oven}-C{index}" for index in range(1, chamber_count + 1)] for oven in oven_ids}
    for batch in schedule["batches"]:
        require(batch["chamber"] in chambers.get(batch["eqp"], ()), "unknown BAKE chamber")

    sources = {f"PM-{index:02d}": row for index, row in enumerate(data.get("pm", []), 1)}
    require(set(sources) == {record["id"] for record in schedule["pmRecords"]}, "invalid maintenance records")
    require(len(sources) == len(schedule["pmRecords"]), "duplicate maintenance record")
    for pm in schedule["pmRecords"]:
        original = sources[pm["id"]]
        fields = ("eqp", "early", "due", "over", "hours")
        require(all(pm[key] == original[key] for key in fields), "maintenance request changed")
        require(pm["end"] - pm["start"] == original["hours"] * HOUR, "maintenance duration changed")
        require(sorted(pm["resources"]) == sorted(chambers.get(pm["eqp"], [pm["eqp"]])), "maintenance scope changed")
        if original.get("start"):
            require(pm["start"] == parse_date(original["start"]), "fixed maintenance start changed")


def verify_schedule(fixtures, data, digest, schedule):
    """Call the frozen independent acceptance checks without dispatching any lot."""
    require(not sys.flags.optimize, "run the independent checks without Python -O")
    verifier_dir = fixtures / "independent_acceptance"
    sys.path.insert(0, str(verifier_dir))
    try:
        import cases
        import run_acceptance
        import witness
    finally:
        sys.path.remove(str(verifier_dir))

    start = parse_date(data["meta"]["start"])
    month_end = start + data["meta"]["days"] * DAY
    require((schedule["start"], schedule["monthEnd"]) == (start, month_end), "month boundary changed")
    require(schedule["changeovers"]["inputSha256"] == digest, "schedule input fingerprint mismatch")
    require(schedule["metrics"]["unscheduledLots"] == 0, "schedule has unfinished routes")

    # The existing independent verifier reads these fields to attribute GA run statistics.
    audit_view = dict(schedule, optimization={"evaluations": None}, runMs=schedule.get("runMs"))
    wip = resolve_wip(data)
    run_acceptance.WIP = wip
    result = cases.verify(data, audit_view)
    trajectories = run_acceptance.timeline(schedule)
    checks = run_acceptance.hard_checks(data, schedule, trajectories)
    checks.update(witness.input_checks(data, schedule, wip))

    source_lots = {row_key(i): row for i, row in enumerate(data["lots"])}
    for lot in schedule["lots"]:
        release = parse_date(lot["release"])
        require(release == parse_date(source_lots[lot["key"]][4]), "lot release changed")
        ready = max(start, release)
        for task in lot["routeTasks"]:
            if task["step"] == "QTIME1":
                require(task["start"] == ready, "QTIME start differs from lot arrival")
            ready = task["end"]
    route_cp = sorted(
        cp_entry(task) for lot in schedule["lots"] for task in lot["routeTasks"]
        if task["step"].startswith("CP")
    )
    require(route_cp == sorted(cp_entry(task) for task in schedule["cpTasks"]), "CP task list differs from routes")
    require(
        route_cp == sorted(cp_entry(task) for machine in schedule["machines"] for task in machine["tasks"]),
        "machine CP task list differs from routes",
    )
    check_calendars(data, wip, schedule)
    checks["calendarRecordsMatchFrozenRequests"] = True

    actual = run_acceptance.stamp(schedule)
    score = (result["wafers"], result["monthlyChanges"], result["wholeChanges"])
    require(score == (actual["wafers"], actual["monthly"], actual["whole"]), "independent score mismatch")
    planned = Counter()
    for row in data["mps"]:
        planned[row["ppn"]] += row["mps"]
    require(planned == {product: values[1] for product, values in result["products"].items()}, "MPS denominator changed")
    require(result["target"] == schedule["mpsPeriod"]["planned"], "reported MPS denominator mismatch")
    require(score[0] == schedule["mpsPeriod"]["predicted"], "reported MPS completion mismatch")
    require(score[0] == schedule["metrics"]["completedWafers"], "reported completion mismatch")

    occupied_through = max(actual["lastLot"], actual["lastResource"])
    return {
        "score": (*score, actual["lastLot"], occupied_through),
        "hardViolations": result["hardViolations"],
        "independentChecks": checks,
        "businessSignature": schedule_signature(schedule),
        "borrowGraceCount": sum("grace" in record for record in schedule["borrows"]),
    }, trajectories


def reference_summary(fixtures, name, data, digest, frozen_sha, metrics, path):
    schedule = read_json(path)
    audit, _ = verify_schedule(fixtures, data, digest, schedule)
    score = audit["score"]
    summary = metrics["summary"]
    values = (
        summary["wafers"], summary["monthly"], summary["whole"], summary["lastLot"],
        max(summary["lastLot"], summary["lastResource"]),
    )
    require(score == values, "reference metrics disagree with independent recalculation")
    require(score[:3] == SCENARIOS[name].threshold, "reference metrics disagree with acceptance thresholds")
    return audit | {
        "commit": REFERENCE_REVISION,
        "inputSha256": digest,
        "frozenFileSha256": frozen_sha,
        "scheduleSha256": file_sha256(path),
        "wallSeconds": metrics["solveSeconds"],
        "cpuSeconds": metrics["solveCpuSeconds"],
        "fullDecodes": metrics["counts"]["fullDecode"],
        "referenceLogicalCore": metrics["logicalCore"],
    }


def load_hint(args, name, data, digest, reference, reference_path):
    if args.incumbent_archive:
        from exact_incumbents import load_archived_incumbent

        archive_path, source_case, stored = load_archived_incumbent(args.incumbent_archive, digest, name)
        hint = read_json(archive_path)
        audit, _ = verify_schedule(args.fixtures, data, digest, hint)
        require(tuple(stored["score"]) == audit["score"], "archive score differs from independent audit")
        return hint, {
            "source": "incumbent-archive",
            "sourceScenario": source_case,
            "sourceKind": stored["kind"],
            "scheduleSha256": stored["scheduleSha256"],
            "businessSignature": audit["businessSignature"],
            "score": audit["score"],
        }

    if not args.hint_dir:
        return read_json(reference_path), {
            "source": "reference",
            "scheduleSha256": reference["scheduleSha256"],
            "businessSignature": reference["businessSignature"],
            "score": reference["score"],
        }

    hint_dir = args.hint_dir / name / "warm"
    hint_path = hint_dir / "schedule.json.gz"
    prior = read_json(hint_dir / "metrics.json")
    require(prior["case"] == name and prior["reference"]["inputSha256"] == digest,
            "earlier run uses different frozen input")
    require(prior["passed"] and prior["solverReturnedFeasible"], "earlier run did not pass")
    hint_sha = file_sha256(hint_path)
    if "scheduleSha256" in prior:
        require(prior["scheduleSha256"] == hint_sha, "earlier schedule file hash mismatch")
    hint = read_json(hint_path)
    audit, _ = verify_schedule(args.fixtures, data, digest, hint)
    require(rank(audit["score"]) >= rank(reference["score"]), "earlier solution falls below reference")
    return hint, {
        "source": "earlier-run",
        "scheduleSha256": hint_sha,
        "businessSignature": audit["businessSignature"],
        "score": audit["score"],
    }


def solve_candidate(args, name, temperature, output, row, data, digest, options, reference, path):
    from exact_scheduler import solve_exact

    wall_start, cpu_start = time.perf_counter(), time.process_time()
    hint = None
    try:
        with (output / "events.jsonl").open("w", encoding="utf-8", buffering=1) as events:
            def progress(event):
                events.write(json.dumps({"elapsedSeconds": time.perf_counter() - wall_start, **event},
                                        ensure_ascii=False, allow_nan=False) + "\n")

            if temperature in ("hybrid", "campaign"):
                event = "production-hint" if temperature == "hybrid" else "campaign-hint"
                progress({"event": event + "-start"})
                started, cpu = time.perf_counter(), time.process_time()
                if temperature == "hybrid":
                    from exact_hint import generate_production_hint

                    hint = generate_production_hint(data, options)
                else:
                    from exact_campaign_hint import generate_campaign_hint

                    bottleneck, bridge, relief = args.group_chain or (None, None, None)
                    hint = generate_campaign_hint(
                        data, options, max_decodes=args.campaign_decodes,
                        wall_seconds=row["budgetSeconds"] * 0.65, profile=args.campaign_profile,
                        bottleneck=bottleneck, bridge=bridge, relief=relief, progress=progress,
                        operation_bias=args.campaign_priorities,
                        priority_after_decodes=args.campaign_priority_after)
                    row["campaignIncumbent"] = hint.get("campaignHint")
                row["productionHintWallSeconds"] = time.perf_counter() - started
                row["productionHintCpuSeconds"] = time.process_time() - cpu
                progress({
                    "event": event + "-complete",
                    "wallSeconds": row["productionHintWallSeconds"],
                    "cpuSeconds": row["productionHintCpuSeconds"],
                })
            elif temperature == "warm":
                hint, row["hint"] = load_hint(args, name, data, digest, reference, path)
                row["hintLoadSeconds"] = time.perf_counter() - wall_start
            budget = row["budgetSeconds"] - (time.perf_counter() - wall_start)
            if budget <= 0:
                row["searchSkipped"] = "time budget exhausted during hint preparation"
                return {"schedule": None, "stages": []}
            search_options = {}
            if args.mode == "neighborhood":
                search_options.update(neighborhood_size=args.neighborhood_size,
                                      neighborhood_offset=args.neighborhood_offset,
                                      neighborhood_window_hours=args.neighborhood_window_hours,
                                      neighborhood_flexible_calendar=args.neighborhood_flexible_calendar,
                                      neighborhood_fill_on_time=args.neighborhood_fill_on_time)
            if "groupNeighborhood" in row:
                search_options["group_neighborhood"] = row["groupNeighborhood"]
            if args.strict_improve:
                search_options["strict_improve"] = args.strict_improve
            if args.require_monthly_lot:
                search_options["required_monthly_lots"] = args.require_monthly_lot
            if args.all_monthly:
                search_options["all_monthly"] = True
                search_options["capacity_cut_mode"] = args.capacity_cuts
            if args.reorder_cp_machine:
                search_options["cp_reorder_machines"] = args.reorder_cp_machine
            if args.time_quantum_us is not None:
                search_options["time_quantum_us"] = args.time_quantum_us
            return solve_exact(
                data, options, wall_seconds=budget, workers=args.workers,
                hint=hint, mode=args.mode, progress=progress, **search_options,
            )
    finally:
        row["wallSeconds"] = time.perf_counter() - wall_start
        row["cpuSeconds"] = time.process_time() - cpu_start
        if temperature in ("hybrid", "campaign") and hint is not None:
            hint_path = output / "hint-generated.json.gz"
            write_gzip(hint_path, hint)
            verified_at = time.perf_counter()
            audit, _ = verify_schedule(args.fixtures, data, digest, hint)
            row["hint"] = {
                "source": "fresh-production-solve" if temperature == "hybrid" else "fresh-recipe-campaign",
                "scheduleSha256": file_sha256(hint_path),
                "businessSignature": audit["businessSignature"],
                "score": audit["score"],
                "hardViolations": audit["hardViolations"],
                "fullDecodes": hint["optimization"]["totalDecodes"],
                "auditSeconds": time.perf_counter() - verified_at,
            }


def run_candidate(args, name, temperature, case_dir, version, data, digest, options, reference, path):
    import psutil

    output = case_dir / temperature
    output.mkdir()
    process = psutil.Process()
    original_affinity = process.cpu_affinity()
    core = args.logical_core if args.logical_core is not None else reference["referenceLogicalCore"]
    require(args.affinity == "unrestricted" or core in original_affinity, f"logical core {core} is unavailable")
    budget = reference["wallSeconds"] if args.budget == "matched" else args.extended_seconds
    row = {
        "case": name,
        "version": version,
        "reference": reference,
        "mode": args.mode,
        "temperature": temperature,
        "budgetKind": args.budget,
        "budgetSeconds": budget,
        "workers": args.workers,
        "seed": options["seed"],
        "objectives": OBJECTIVES,
    }
    if args.mode == "neighborhood":
        row.update(neighborhoodSize=args.neighborhood_size, neighborhoodOffset=args.neighborhood_offset,
                   neighborhoodWindowHours=args.neighborhood_window_hours,
                   neighborhoodFlexibleCalendar=args.neighborhood_flexible_calendar,
                   neighborhoodFillOnTime=args.neighborhood_fill_on_time)
    if args.group_neighborhood:
        bottleneck, bridge, relief = args.group_chain or ("CP-A", "CP-C", "CP-B")
        row["groupNeighborhood"] = {
            "strategy": args.group_neighborhood,
            "size": args.group_size,
            "window_hours": args.group_window_hours,
            "bottleneck": bottleneck,
            "bridge": bridge,
            "relief": relief,
            "include_receivers": args.group_retime_receivers,
            "minimum_moves": args.group_minimum_moves,
        }
    if args.strict_improve:
        row["strictImprove"] = args.strict_improve
    if args.require_monthly_lot:
        row["requiredMonthlyLots"] = args.require_monthly_lot
    if args.all_monthly:
        row["allMonthly"] = True
        row["capacityCutMode"] = args.capacity_cuts
    if args.reorder_cp_machine:
        row["cpReorderMachines"] = args.reorder_cp_machine
    if args.time_quantum_us is not None:
        row["requestedTimeQuantumUs"] = args.time_quantum_us
    if args.campaign_priority:
        row["campaignOperationPriority"] = args.campaign_priority
        row["campaignPriorityAfterDecodes"] = args.campaign_priority_after
    write_json(output / "options.json", options)
    try:
        if args.affinity == "reference":
            process.cpu_affinity([core])
        row["logicalCoreAffinity"] = process.cpu_affinity()
        write_json(output / "request.json", row)
        response = solve_candidate(args, name, temperature, output, row, data, digest, options, reference, path)
        schedule = response["schedule"]
        row["solver"] = {key: value for key, value in response.items() if key != "schedule"}
        row["solverReturnedFeasible"] = any(
            str(stage["status"]).upper() in SOLUTION_STATUSES for stage in response["stages"]
        )
        if schedule is not None:
            schedule_path = output / "schedule.json.gz"
            write_gzip(schedule_path, schedule)
            row["scheduleSha256"] = file_sha256(schedule_path)
            audit_start = time.perf_counter()
            audit, trajectories = verify_schedule(args.fixtures, data, digest, schedule)
            row["auditSeconds"] = time.perf_counter() - audit_start
            trajectories_path = output / "trajectories.json.gz"
            write_gzip(trajectories_path, {"wip": resolve_wip(data), **trajectories})
            row["trajectoriesSha256"] = file_sha256(trajectories_path)
            row["audit"] = audit
            row["newSchedule"] = audit["businessSignature"] != reference["businessSignature"]
            if "hint" in row:
                row["newScheduleVersusHint"] = audit["businessSignature"] != row["hint"]["businessSignature"]
            row["meetsThreeObjectives"] = rank(audit["score"][:3]) >= rank(reference["score"][:3])
            row["meetsFullEvaluator"] = rank(audit["score"]) >= rank(reference["score"])
        row["withinBudget"] = row["wallSeconds"] <= budget
        row["passed"] = bool(
            row["solverReturnedFeasible"] and row.get("meetsFullEvaluator") and row["withinBudget"]
        )
    except Exception as error:
        row["passed"] = False
        first_line = str(error).splitlines()[:1]
        row["error"] = f"{type(error).__name__}: {first_line[0][:500] if first_line else ''}"
        (output / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        if args.affinity == "reference":
            process.cpu_affinity(original_affinity)
        write_json(output / "metrics.json", row)

    summary = {key: row[key] for key in ("case", "temperature", "budgetKind", "passed")}
    summary["score"] = row.get("audit", {}).get("score")
    summary["stages"] = [stage["status"] for stage in row.get("solver", {}).get("stages", [])]
    if "error" in row:
        summary["error"] = row["error"]
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return row["passed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, required=True, help="local lot-delivery evidence root")
    parser.add_argument("--out", type=Path, required=True, help="local results directory outside this Git worktree")
    parser.add_argument("--case", action="append", choices=SCENARIOS)
    audit_mode = parser.add_mutually_exclusive_group()
    audit_mode.add_argument("--calibrate", action="store_true", help="independently recalculate only historical references")
    audit_mode.add_argument("--audit-schedule", type=Path, help="recheck an existing exact result for one selected case")
    parser.add_argument("--budget", choices=("matched", "extended"), default="matched")
    parser.add_argument("--extended-seconds", type=float)
    parser.add_argument("--temperature", choices=("cold", "warm", "both", "hybrid", "campaign"), default="both")
    parser.add_argument("--campaign-decodes", type=int, default=6)
    parser.add_argument("--campaign-profile")
    parser.add_argument("--campaign-priority", nargs=3, action="append", default=[],
                        metavar=("LOT_KEY", "OP_INDEX", "BIAS"))
    parser.add_argument("--campaign-priority-after", type=int, default=0)
    hint_source = parser.add_mutually_exclusive_group()
    hint_source.add_argument("--hint-dir", type=Path, help="use verified warm schedules from a prior experiment directory")
    hint_source.add_argument("--incumbent-archive", type=Path,
                             help="use the best archived schedule with the same input fingerprint")
    parser.add_argument("--mode",
                        choices=("full", "nominal-calendar", "fixed-assignments", "fixed-order",
                                 "fixed-order-calendar", "neighborhood"),
                        default="full")
    parser.add_argument("--neighborhood-size", type=int)
    parser.add_argument("--reorder-cp-machine", action="append", default=[],
                        help="free CP order only on the named machine; repeat for additional machines")
    parser.add_argument("--neighborhood-offset", type=int)
    parser.add_argument("--neighborhood-window-hours", type=int)
    parser.add_argument("--neighborhood-flexible-calendar", action="store_true")
    parser.add_argument("--neighborhood-fill-on-time", action="store_true")
    parser.add_argument("--group-neighborhood", choices=("wait", "deadline", "spread"))
    parser.add_argument("--group-chain", nargs=3, metavar=("BOTTLENECK", "BRIDGE", "RELIEF"))
    parser.add_argument("--group-size", type=int, default=24)
    parser.add_argument("--group-window-hours", type=int, default=24,
                        help="hours used to select operations for a group neighborhood")
    parser.add_argument("--group-retime-receivers", action="store_true")
    parser.add_argument("--group-minimum-moves", type=int, default=0)
    parser.add_argument("--strict-improve", choices=OBJECTIVES, help="require a strict improvement in one objective")
    parser.add_argument("--require-monthly-lot", action="append", default=[], metavar="LOT_KEY",
                        help="require a particular lot to complete strictly before month end; repeatable")
    parser.add_argument("--all-monthly", action="store_true",
                        help="require all scoreable Lots to complete strictly before month end")
    parser.add_argument("--capacity-cuts", choices=("none", "processing", "setup"), default="none",
                        help="redundant CP capacity constraints for full monthly completion")
    parser.add_argument("--time-quantum-us", type=int,
                        help="refine the inferred time grid by its common divisor with this integer")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--affinity", choices=("reference", "unrestricted"), default="reference")
    parser.add_argument("--logical-core", type=int)
    parser.add_argument("--strict", action="store_true", help="return nonzero when a requested experiment misses acceptance")
    args = parser.parse_args()
    args.fixtures = args.fixtures.resolve()
    args.out = args.out.resolve()
    if args.out == ROOT or ROOT in args.out.parents:
        parser.error("--out must be outside the Git worktree")
    if args.budget == "extended" and not (args.extended_seconds and math.isfinite(args.extended_seconds) and args.extended_seconds > 0):
        parser.error("--budget extended requires positive --extended-seconds")
    if args.extended_seconds is not None and args.budget != "extended":
        parser.error("--extended-seconds requires --budget extended")
    if args.workers <= 0:
        parser.error("--workers must be positive")
    if args.time_quantum_us is not None and args.time_quantum_us <= 0:
        parser.error("--time-quantum-us must be positive")
    audit_only = args.calibrate or args.audit_schedule is not None
    if (args.hint_dir or args.incumbent_archive) and (audit_only or args.temperature not in ("warm", "both")):
        parser.error("--hint-dir and --incumbent-archive require a warm run")
    if args.hint_dir:
        args.hint_dir = args.hint_dir.resolve()
    if args.incumbent_archive:
        args.incumbent_archive = args.incumbent_archive.resolve()
    if args.audit_schedule and len(args.case or ()) != 1:
        parser.error("--audit-schedule requires exactly one --case")
    if args.campaign_decodes <= 0:
        parser.error("campaign decodes must be positive")
    if args.campaign_priority and args.temperature != "campaign":
        parser.error("--campaign-priority requires --temperature campaign")
    if args.campaign_priority_after and (not args.campaign_priority or args.campaign_profile):
        parser.error("--campaign-priority-after requires priority targets and a profile portfolio")
    try:
        args.campaign_priorities = {(key, int(index)): float(bias)
                                    for key, index, bias in args.campaign_priority}
    except ValueError:
        parser.error("campaign priority requires an integer operation index and a numeric bias")
    if args.mode in ("fixed-order", "fixed-order-calendar", "fixed-assignments") and args.temperature not in (
            "warm", "hybrid", "campaign") and not audit_only:
        parser.error("fixed modes require a warm, hybrid or campaign start")
    if args.reorder_cp_machine and (args.mode != "fixed-order-calendar" or not args.all_monthly
                                    or args.temperature != "warm"):
        parser.error("--reorder-cp-machine requires fixed-order-calendar, all-monthly and a verified warm hint")
    if args.mode == "neighborhood":
        if args.temperature not in ("warm", "campaign") and not audit_only:
            parser.error("--mode neighborhood requires a warm or campaign start")
        if args.neighborhood_size is None:
            args.neighborhood_size = 6
        if args.neighborhood_offset is None:
            args.neighborhood_offset = 0
        if args.neighborhood_size <= 0 or args.neighborhood_offset < 0:
            parser.error("neighborhood size must be positive, and offset cannot be negative")
        hours = args.neighborhood_window_hours
        if hours is not None and hours <= 0:
            parser.error("neighborhood time window must be a positive integer")
    elif (args.neighborhood_flexible_calendar or args.neighborhood_fill_on_time
          or any(value is not None for value in (args.neighborhood_size, args.neighborhood_offset,
                                                 args.neighborhood_window_hours))):
        parser.error("neighborhood options require --mode neighborhood")
    if args.group_neighborhood:
        if args.mode != "neighborhood":
            parser.error("--group-neighborhood requires --mode neighborhood")
        if args.group_size <= 0 or args.group_window_hours <= 0:
            parser.error("group selection size and window must be positive")
        if args.group_minimum_moves < 0:
            parser.error("minimum group moves cannot be negative")
    elif args.group_retime_receivers or args.group_minimum_moves:
        parser.error("group receiving times and minimum moves require --group-neighborhood")
    if args.strict_improve and not audit_only and args.temperature != "warm":
        parser.error("--strict-improve requires --temperature warm")
    if args.logical_core is not None and args.affinity != "reference":
        parser.error("--logical-core requires --affinity reference")

    args.out.mkdir(parents=True, exist_ok=True)
    version = {} if audit_only else current_version()
    temperatures = ("cold", "warm") if args.temperature == "both" else (args.temperature,)
    results = []
    for name in dict.fromkeys(args.case or SCENARIOS):
        case_dir = args.out / name
        case_dir.mkdir()
        data, digest, frozen_sha, options, metrics, path = work_root(args.fixtures, name)
        reference = reference_summary(args.fixtures, name, data, digest, frozen_sha, metrics, path)
        if args.budget == "extended" and args.extended_seconds <= reference["wallSeconds"]:
            parser.error("--extended-seconds must exceed each selected reference wall time")
        write_json(case_dir / "reference.json", reference)
        if args.calibrate:
            print(json.dumps({"case": name, **reference}, ensure_ascii=False), flush=True)
            continue
        if args.audit_schedule:
            payload = read_json(args.audit_schedule)
            schedule = payload.get("schedule", payload)
            require(schedule is not None, "the supplied result contains no schedule")
            audit, trajectories = verify_schedule(args.fixtures, data, digest, schedule)
            audit["meetsFullEvaluator"] = rank(audit["score"]) >= rank(reference["score"])
            audit["newSchedule"] = audit["businessSignature"] != reference["businessSignature"]
            write_json(case_dir / "independent-audit.json", audit)
            write_gzip(case_dir / "trajectories.json.gz", {"wip": resolve_wip(data), **trajectories})
            print(json.dumps({"case": name, **audit}, ensure_ascii=False), flush=True)
            results.append(audit["meetsFullEvaluator"])
            continue
        for temperature in temperatures:
            results.append(
                run_candidate(args, name, temperature, case_dir, version, data, digest, options, reference, path)
            )
    return int(args.strict and not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
