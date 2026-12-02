"""Replay a frozen target's real prefix followed by a verified donor's resource order."""

import argparse
import json
from math import isfinite
from pathlib import Path
from time import monotonic

from exact_incumbents import materialize
from exact_transfer import _archived_schedule, _promote, _version
from run_exact_experiment import (
    ROOT, SCENARIOS, file_sha256, rank, read_json, reference_summary, require, verify_schedule,
    work_root, write_gzip, write_json,
)

from exact_lot_symmetry import template_release_classes
from exact_prefix_splice import build_prefix_splice, check_fixed_splice_prefix
from exact_release_transfer import compare_release_inputs
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import HOUR, parse_date


def run(args):
    started = monotonic()
    from exact_scheduler import _load_lots, _production_calendar, solve_exact

    left = work_root(args.fixtures, args.donor_case)
    right = work_root(args.fixtures, args.target_case)
    data, digest, frozen_sha, options, historical_metrics, historical_path = right
    releases = compare_release_inputs(left[0], data, left[3], options)
    require(left[1] != digest, 'Splice requires different source and target input fingerprints')
    donor, donor_source = _archived_schedule(args.fixtures, args.archive, args.donor_case, left)
    target, target_source = _archived_schedule(args.fixtures, args.archive, args.target_case, right)
    normalized = normalize_platforms(data)
    normalized['wip'] = resolve_wip(normalized)
    ctx = _production_calendar(normalized, options)
    _load_lots(ctx)
    cutoff = max(parse_date(row[4]) for row in data['lots'])
    template, fixed, report = build_prefix_splice(donor, target, template_release_classes(ctx), cutoff)
    suffix_floor = None if args.allow_early_suffix else cutoff
    check_fixed_splice_prefix(target, template, fixed, cutoff=suffix_floor)
    report['cutoffHoursFromOrigin'] = (cutoff-target['start']) / HOUR
    transfer = dict(donor=donor_source, target=target_source, releases=releases.report(), splice=report,
                    fixedResourceOrder=True, suffixStartFloor=suffix_floor, splicedTemplateIsFeasibleEvidence=False)
    if args.dry_run:
        print(json.dumps(transfer, ensure_ascii=False, indent=2))
        return 0

    args.out.mkdir(parents=True, exist_ok=False)
    output = args.out / args.target_case / 'warm'
    output.mkdir(parents=True)
    for tag, source in (('donor', donor_source), ('target', target_source)):
        snapshot = args.out / f'{tag}-{source["scheduleSha256"]}.schedule.json.gz'
        materialize(Path(source['archiveFile']), snapshot, source['scheduleSha256'])
        source['snapshot'] = snapshot.name
    template_path, fixed_path = args.out / 'resource-template.json.gz', args.out / 'fixed-template-operations.json'
    write_gzip(template_path, template)
    write_json(fixed_path, [dict(lotKey=lot, opIndex=op) for lot, op in fixed])
    transfer.update(templateSha256=file_sha256(template_path), fixedOperationsSha256=file_sha256(fixed_path))
    version = _version(args.fixtures)
    entrypoint = Path(__file__).resolve()
    version['sources'][entrypoint.relative_to(ROOT).as_posix()] = file_sha256(entrypoint)
    reference = reference_summary(args.fixtures, args.target_case, data, digest, frozen_sha,
                                  historical_metrics, historical_path)
    status_path = args.out / 'splice.json'
    record = dict(status='running', transfer=transfer, version=version, core=args.core, solverBudgetSeconds=args.seconds,
                  sourcePreparationSeconds=monotonic()-started)
    write_json(status_path, record)

    try:
        with (output / 'events.jsonl').open('w', encoding='utf-8', buffering=1) as events:
            def progress(event):
                events.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')

            launch = monotonic()
            result = solve_exact(data, options, wall_seconds=args.seconds, workers=1, hint=target,
                                 mode='fixed-order-calendar', resource_order_template=template,
                                 fixed_template_operations=fixed, template_suffix_start_floor=suffix_floor,
                                 progress=progress)
            elapsed = monotonic() - launch
        schedule = result.pop('schedule')
        require(result['inputSha256'] == digest and result['resourceOrderTemplate']
                and result['resourceTemplateInputSha256'] == left[1]
                and result['templateSuffixStartFloor'] == suffix_floor, 'Solver input or splice scope changed')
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
        verifying = monotonic()
        restored = read_json(staged)
        check_fixed_splice_prefix(target, restored, fixed, cutoff=suffix_floor)
        audit, trajectories = verify_schedule(args.fixtures, data, digest, restored)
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
                       gainsVsTargetArchive=improved, passed=matched and metrics['withinBudget'], fixedPrefixVerified=True,
                       newScheduleVersusHint=audit['businessSignature'] != target_source['businessSignature'],
                       independentVerificationSeconds=monotonic()-verifying, totalWallSeconds=monotonic()-started,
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
    parser.add_argument('--donor-case', choices=SCENARIOS, default='nine')
    parser.add_argument('--target-case', choices=SCENARIOS, required=True)
    parser.add_argument('--out', type=Path, required=True, help='new results directory outside Git')
    parser.add_argument('--seconds', type=float, required=True)
    parser.add_argument('--core', type=int)
    parser.add_argument('--allow-early-suffix', action='store_true',
                        help='allow donor suffix operations to use idle capacity before the cutoff')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true', help='verify and splice sources without solving or writing')
    action.add_argument('--promote', action='store_true', help='install only a strict independently verified improvement')
    args = parser.parse_args(argv)
    if not isfinite(args.seconds) or args.seconds <= 0:
        parser.error('--seconds must be finite and positive')
    if args.donor_case == args.target_case:
        parser.error('donor and target must be different cases')
    args.fixtures = args.fixtures.resolve(strict=True)
    args.archive = args.archive.resolve(strict=True)
    args.out = args.out.resolve()
    if any((parent / '.git').exists() for parent in (args.out, *args.out.parents)):
        parser.error('--out must be outside every Git worktree')
    if args.out.exists() and not args.dry_run:
        parser.error('--out must be a new directory')
    if args.core is not None:
        import psutil
        psutil.Process().cpu_affinity([args.core])
    return run(args)


if __name__ == '__main__':
    raise SystemExit(main())
