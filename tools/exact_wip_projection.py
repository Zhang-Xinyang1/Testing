"""Replay a WIP donor with complete routes restored on a frozen no-WIP target."""

import argparse
import json
from math import isfinite
from pathlib import Path
from time import monotonic

from exact_transfer import _archived_schedule, _promote, _version
from exact_incumbents import materialize
from run_exact_experiment import (
    ROOT, SCENARIOS, file_sha256, rank, read_json, reference_summary, require, verify_schedule,
    work_root, write_gzip, write_json,
)

# Script and backend share a basename; run_exact_experiment puts the backend on sys.path.
from exact_wip_projection import build_projection_template, compare_projection_inputs


def run(args):
    started = monotonic()
    left = work_root(args.fixtures, args.donor_case)
    right = work_root(args.fixtures, args.target_case)
    data, digest, frozen_sha, options, historical_metrics, historical_path = right
    require(left[1] != digest, 'Projection requires distinct frozen input fingerprints')
    comparison = compare_projection_inputs(left[0], data, left[3], options)
    donor, donor_source = _archived_schedule(args.fixtures, args.archive, args.donor_case, left)
    target, target_source = _archived_schedule(args.fixtures, args.archive, args.target_case, right)
    template, report = build_projection_template(donor, target, comparison)
    transfer = dict(donor=donor_source, target=target_source, projection=report,
                    fixedResourceOrder=True, projectedTemplateIsFeasibleEvidence=False)
    if args.dry_run:
        print(json.dumps(transfer, ensure_ascii=False, indent=2))
        return 0

    args.out.mkdir(parents=True, exist_ok=False)
    output = args.out / args.target_case / 'warm'
    output.mkdir(parents=True)
    for name, source in (('donor', donor_source), ('target', target_source)):
        snapshot = args.out / f'{name}-{source["scheduleSha256"]}.schedule.json.gz'
        materialize(Path(source['archiveFile']), snapshot, source['scheduleSha256'])
        source['snapshot'] = snapshot.name
    template_path = args.out / 'projection-template.json.gz'
    write_gzip(template_path, template)
    transfer.update(templateFile=template_path.name, templateSha256=file_sha256(template_path))
    version = _version(args.fixtures)
    entrypoint = Path(__file__).resolve()
    version['sources'][entrypoint.relative_to(ROOT).as_posix()] = file_sha256(entrypoint)
    reference = reference_summary(args.fixtures, args.target_case, data, digest, frozen_sha,
                                  historical_metrics, historical_path)
    status_path = args.out / 'projection.json'
    record = dict(status='running', transfer=transfer, version=version, core=args.core, solverBudgetSeconds=args.seconds,
                  sourcePreparationSeconds=monotonic()-started)
    write_json(status_path, record)

    try:
        from exact_scheduler import solve_exact

        with (output / 'events.jsonl').open('w', encoding='utf-8', buffering=1) as events:
            def progress(event):
                events.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')

            launch = monotonic()
            result = solve_exact(data, options, wall_seconds=args.seconds, workers=1, hint=target,
                                 mode='fixed-order-calendar', resource_order_template=template, progress=progress)
            elapsed = monotonic() - launch
        schedule = result.pop('schedule')
        require(result['inputSha256'] == digest and result['resourceOrderTemplate']
                and result['resourceTemplateInputSha256'] == left[1], 'Solver input or template fingerprint changed')
        result['optimalWithinSearchScope'] = result['optimal']
        result['optimal'] = False
        transfer['boundScope'] = result['boundScope']
        metrics = dict(case=args.target_case, temperature='warm', mode='fixed-order-calendar', budgetKind='extended',
                       budgetSeconds=args.seconds, wallSeconds=elapsed, withinBudget=elapsed <= args.seconds,
                       reference=reference, version=version, solver=result, solverReturnedFeasible=False,
                       transfer=transfer, sourceScheduleSha256=target_source['scheduleSha256'], passed=False)
        metrics_path = output / 'metrics.json'
        if schedule is None:
            write_json(metrics_path, metrics | dict(totalWallSeconds=monotonic()-started))
            write_json(status_path, record | dict(status='no-schedule', metrics=str(metrics_path.relative_to(args.out))))
            return 2

        staged = output / 'unverified-schedule.json.gz'
        write_gzip(staged, schedule)
        verification = monotonic()
        audit, trajectories = verify_schedule(args.fixtures, data, digest, read_json(staged))
        write_json(output / 'independent-audit.json', audit)
        require(not audit['hardViolations'] and rank(audit['score']) == tuple(result['rank']),
                'Independent target hard checks or score agreement failed')
        candidate = output / 'schedule.json.gz'
        staged.rename(candidate)
        trajectory_path = output / 'trajectories.json.gz'
        write_gzip(trajectory_path, trajectories)
        matched = rank(audit['score']) >= rank(reference['score'])
        improved = rank(audit['score']) > rank(target_source['score'])
        metrics.update(audit=audit, solverReturnedFeasible=True, meetsFullEvaluator=matched,
                       gainsVsTargetArchive=improved, passed=matched and metrics['withinBudget'],
                       newScheduleVersusHint=audit['businessSignature'] != target_source['businessSignature'],
                       independentVerificationSeconds=monotonic()-verification, totalWallSeconds=monotonic()-started,
                       scheduleSha256=file_sha256(candidate), trajectoriesSha256=file_sha256(trajectory_path))
        write_json(metrics_path, metrics)
        promoted = args.promote and _promote(args.archive, args.target_case, candidate, metrics_path, metrics)
        write_json(status_path, record | dict(status='verified', score=audit['score'], promoted=promoted,
                                              metrics=str(metrics_path.relative_to(args.out)),
                                              scheduleSha256=metrics['scheduleSha256']))
        print('verified', args.target_case, audit['score'], 'improved', improved, 'promoted', promoted, flush=True)
        return 0
    except (Exception, KeyboardInterrupt) as error:
        write_json(status_path, record | dict(status='failed', error=f'{type(error).__name__}: {error}'))
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--donor-case', choices=SCENARIOS, default='wip')
    parser.add_argument('--target-case', choices=SCENARIOS, required=True)
    parser.add_argument('--out', type=Path, required=True, help='new results directory outside Git')
    parser.add_argument('--seconds', type=float, required=True)
    parser.add_argument('--core', type=int)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true', help='validate and project sources without solving or writing')
    action.add_argument('--promote', action='store_true', help='install only a strict independently verified target improvement')
    args = parser.parse_args(argv)
    if not isfinite(args.seconds) or args.seconds <= 0:
        parser.error('--seconds must be finite and positive')
    if args.donor_case == args.target_case:
        parser.error('donor and target must be different cases')
    args.fixtures = args.fixtures.resolve(strict=True)
    args.archive = args.archive.resolve(strict=True)
    args.out = args.out.resolve()
    if any((directory / '.git').exists() for directory in (args.out, *args.out.parents)):
        parser.error('--out must be outside every Git worktree')
    if args.out.exists() and not args.dry_run:
        parser.error('--out must be a new directory')
    if args.core is not None:
        import psutil
        psutil.Process().cpu_affinity([args.core])
    return run(args)


if __name__ == '__main__':
    raise SystemExit(main())
