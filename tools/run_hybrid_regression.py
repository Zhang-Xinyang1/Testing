"""Replay XMC acceptance scenarios. Use the exact-scheduling Python 3.11 environment."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
import multiprocessing as mp
from pathlib import Path
import sys
from time import perf_counter, process_time
import traceback

REPO = Path(__file__).resolve().parents[1]
from run_exact_experiment import (
    SCENARIOS, file_sha256, normalized_numbers, rank, read_json, reference_summary,
    require, verify_schedule, work_root, write_json,
)

SCORE_KEYS = ("completedWafers", "monthlyChangeovers", "wholeChangeovers",
              "lastLotEndMs", "occupiedThroughMs")
LOGICAL_CORE = None


def pin_worker(queue):
    global LOGICAL_CORE
    if queue is not None:
        import psutil
        LOGICAL_CORE = queue.get()
        psutil.Process().cpu_affinity([LOGICAL_CORE])


def baselines(fixtures, name):
    data, digest, frozen_sha, options, metrics, path = work_root(fixtures, name)
    ga = reference_summary(fixtures, name, data, digest, frozen_sha, metrics, path)
    root = fixtures / "exact-scheduling" / "matched-raw-m24-regression-r02" / name / "campaign"
    cp = read_json(root / "metrics.json")
    require(cp["case"] == name and cp["seed"] == options["seed"], "CP reference scenario mismatch")
    require(cp["reference"]["inputSha256"] == digest, "CP input hash mismatch")
    require(cp["reference"]["scheduleSha256"] == ga["scheduleSha256"], "different GA reference")
    require(cp["budgetSeconds"] == metrics["solveSeconds"], "different historical budget")
    stored = root / "schedule.json.gz"
    require(file_sha256(stored) == cp["scheduleSha256"], "CP schedule hash mismatch")
    old, _ = verify_schedule(fixtures, data, digest, read_json(stored))
    require(list(old["score"]) == cp["audit"]["score"], "historical CP score mismatch")
    require(old["businessSignature"] == cp["audit"]["businessSignature"], "CP signature mismatch")
    require(not old["hardViolations"] and not ga["hardViolations"], "invalid historical schedule")
    old.update(commit=cp["version"]["revision"], scheduleSha256=cp["scheduleSha256"],
               wallSeconds=cp["wallSeconds"], cpuSeconds=cp["cpuSeconds"])
    return data, options, dict(case=name, seed=options["seed"], inputSha256=digest,
                               optionsSha256=metrics["optionsSha256"], scoreFields=SCORE_KEYS,
                               budgetSeconds=metrics["solveSeconds"], ga=ga, cpR2=old)


def run(fixtures, name, output):
    from exact_hybrid import solve_hybrid

    data, options, report = baselines(fixtures, name)
    budget = report["budgetSeconds"]
    source = {f: file_sha256(REPO / "backend" / f)
              for f in ("exact_hybrid.py", "exact_campaign_hint.py")}
    payload = deepcopy(data)
    started, cpu = perf_counter(), process_time()
    result = solve_hybrid(payload, options, wall_seconds=budget)
    elapsed, cost = perf_counter() - started, process_time() - cpu
    require(result.get("schedule") is not None, "hybrid solver produced no schedule")
    audit, _ = verify_schedule(fixtures, data, report["inputSha256"], result["schedule"])
    score = audit["score"]
    require(tuple(result["score"][key] for key in SCORE_KEYS) == score,
            "hybrid score differs from independent recalculation")
    audit.update(wallSeconds=elapsed, parentCpuSeconds=cost, logicalCore=LOGICAL_CORE,
                 timing=result.get("timing"), hybridSearch=result.get("hybridSearch"), sources=source)
    report["cpR3"] = audit
    report["withinBudget"] = elapsed <= budget
    for key in ("ga", "cpR2"):
        old = report[key]["score"]
        report[key + "Comparison"] = dict(
            delta=[n - o for n, o in zip(score, old)],
            lexicographic=(rank(score) > rank(old)) - (rank(score) < rank(old)))
    report["passed"] = (not audit["hardViolations"] and report["withinBudget"] and
                        all(report[k + "Comparison"]["lexicographic"] >= 0 for k in ("cpR2", "ga")))
    write_json(output / (name + ".json"), report)
    return report


def display(report):
    rows = [f'{report["case"]}   seed={report["seed"]}   预算 {report["budgetSeconds"]:.2f} 秒']
    for key, label in (("ga", "历史 GA"), ("cpR2", "历史 CP"), ("cpR3", "新版 CP")):
        audit = report[key]
        score = " / ".join(map(str, normalized_numbers(audit["score"])))
        rows.append(f'  {label}   {score}   硬违规 {len(audit["hardViolations"])}   '
                    f'{audit["wallSeconds"]:.2f} 秒')
    rows.append("  " + ("通过" if report["passed"] else "未通过") +
                ("" if report["withinBudget"] else "，超出预算"))
    print("\n".join(rows), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("fixtures", type=Path, help="Frozen lot-delivery experiment root")
    parser.add_argument("cases", nargs="*", help=", ".join(SCENARIOS))
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    names = list(dict.fromkeys(args.cases or SCENARIOS))
    if not set(names) <= set(SCENARIOS) or args.jobs < 1:
        parser.error("invalid scenario or worker count")
    workers = min(args.jobs, len(names))
    queue = None
    try:
        import psutil
        cores = psutil.Process().cpu_affinity()
    except (ImportError, AttributeError, NotImplementedError):
        cores = []
    if cores:
        workers = min(workers, len(cores))
        queue = mp.Queue()
        for core in (cores[1::2] + cores[::2])[:workers]:
            queue.put(core)
    args.out.mkdir(parents=True, exist_ok=True)
    print("五项评分按月内出片、月内换线、全程换线、末批完工毫秒、资源占用截至毫秒排列", flush=True)
    passed = 0
    inputs = set()
    with ProcessPoolExecutor(max_workers=workers, initializer=pin_worker, initargs=(queue,)) as pool:
        tasks = {pool.submit(run, args.fixtures, name, args.out): name for name in names}
        for future in as_completed(tasks):
            name = tasks[future]
            try:
                report = future.result()
            except Exception:
                message = traceback.format_exc()
                write_json(args.out / (name + ".json"), dict(case=name, passed=False, error=message))
                print(name, message, flush=True)
                continue
            display(report)
            inputs.add(report["inputSha256"])
            passed += int(report["passed"])
    print(f"通过 {passed}/{len(names)} 组，完成复核的不同输入共 {len(inputs)} 份。报告保存在 {args.out}")
    return int(passed != len(names))


if __name__ == "__main__":
    sys.exit(main())
