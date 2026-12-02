"""Check a frozen schedule's start-bucket projection or a guarded threshold."""

import argparse
import json
from pathlib import Path
import sys

from exact_incumbents import load_archived_incumbent
from exact_joint_changeover_threshold import _WindowsMemoryJob
from run_exact_experiment import ROOT, SCENARIOS, file_sha256, read_json, verify_schedule, work_root, write_json
from exact_segmented_change_integer import SegmentedIntegerCover, segmented_integer_threshold


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--case', choices=SCENARIOS, default='allcp')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--period-days', type=int, default=7)
    parser.add_argument('--wall-seconds', type=float, default=30)
    parser.add_argument('--memory-mib', type=int, default=512)
    parser.add_argument('--core', type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--project-archive', type=Path)
    mode.add_argument('--threshold', type=int)
    args = parser.parse_args(argv)
    if not 1 <= args.memory_mib <= 512:
        parser.error('--memory-mib must be between 1 and 512')
    fixtures = args.fixtures.resolve(strict=True)
    out = args.out.resolve()
    if any((parent / '.git').exists() for parent in (out, *out.parents)):
        parser.error('--out must be outside every Git worktree')
    if out.exists():
        parser.error('--out already exists')
    out.parent.mkdir(parents=True, exist_ok=True)
    sources = [Path(__file__).resolve(), ROOT / 'backend/exact_segmented_change_integer.py',
               ROOT / 'backend/exact_segmented_change_bound.py', ROOT / 'backend/exact_changeover_bound.py']
    version = {path.relative_to(ROOT).as_posix(): file_sha256(path) for path in sources}

    def write(record):
        temporary = out.with_suffix(out.suffix + '.tmp')
        write_json(temporary, record | {'case': args.case, 'sources': version})
        temporary.replace(out)

    if args.project_archive:
        data, digest, _, _, _, _ = work_root(fixtures, args.case)
        schedule_path, _, metadata = load_archived_incumbent(args.project_archive.resolve(strict=True), digest, args.case)
        schedule = read_json(schedule_path)
        audit, _ = verify_schedule(fixtures, data, digest, schedule)
        if audit['hardViolations'] or audit['score'] != tuple(metadata['score']):
            raise ValueError('Projection source failed independent acceptance')
        projected = SegmentedIntegerCover(data, period_days=args.period_days).project(schedule)
        result = projected | dict(originalScheduleSha256=file_sha256(schedule_path), independentScore=audit['score'])
        write(result)
        print(json.dumps(result))
        return 0

    import psutil

    minimum_host = 3 * 2**30
    initial_available = psutil.virtual_memory().available
    budget = dict(requiredHostPhysicalBytes=minimum_host, initialHostAvailableBytes=initial_available,
                  hardJobCommitLimitBytes=args.memory_mib * 2**20, threshold=args.threshold,
                  periodDays=args.period_days, provedNoOriginalScheduleAtOrBelowThreshold=False)
    if initial_available < minimum_host:
        write(budget | {'status': 'HOST_MEMORY_GUARD'})
        print('Host available physical memory is below 3 GiB', file=sys.stderr)
        return 2
    try:
        job = _WindowsMemoryJob(budget['hardJobCommitLimitBytes'])
    except (OSError, RuntimeError) as error:
        write(budget | dict(status='HARD_MEMORY_GUARD_UNAVAILABLE', error=str(error)))
        return 2
    process = psutil.Process()
    if args.core is not None:
        process.cpu_affinity([args.core])
    budget['logicalCores'] = process.cpu_affinity()
    data, _, _, _, _, _ = work_root(fixtures, args.case)
    previous = {}

    def progress(record):
        available = psutil.virtual_memory().available
        previous.update(budget | record, currentHostAvailableBytes=available, peakJobCommitBytes=job.peak_bytes())
        if available < minimum_host:
            write(previous | {'status': 'HOST_MEMORY_GUARD'})
            raise SystemExit(2)
        write(previous)

    try:
        result = segmented_integer_threshold(data, period_days=args.period_days, threshold=args.threshold,
                                             wall_seconds=args.wall_seconds, memory_mib=args.memory_mib, progress=progress)
    except MemoryError:
        write(budget | previous | dict(status='MEMORY_ERROR', peakJobCommitBytes=job.peak_bytes()))
        return 2
    evidence = budget | previous | result
    evidence.update(peakJobCommitBytes=job.peak_bytes(), workingSetBytes=process.memory_info().rss)
    write(evidence)
    print(json.dumps({key: evidence[key] for key in ('status', 'threshold', 'monthlyChangeoversLowerBound',
                                                    'wallSeconds', 'peakJobCommitBytes')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
