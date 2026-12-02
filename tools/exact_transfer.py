"""Replay a verified donor's resource order against another frozen release profile."""

from __future__ import annotations

import argparse
from contextlib import closing
from math import isfinite
from pathlib import Path
import json
import sqlite3
from time import monotonic

from exact_incumbents import SCHEMA, consider, load_archived_incumbent, materialize
from run_exact_experiment import (
    ROOT, SCENARIOS, current_version, file_sha256, rank, read_json, reference_summary, require,
    verify_schedule, work_root, write_gzip, write_json,
)

from exact_release_transfer import compare_release_inputs


def _archived_schedule(fixtures, archive, case, frozen):
    data, digest, frozen_sha, _, historical, historical_schedule = frozen
    artifact, origin, record = load_archived_incumbent(archive, digest, case)
    schedule = read_json(artifact)
    require(schedule['changeovers']['inputSha256'] == digest == record['inputSha256'],
            'Archived schedule does not match its own frozen input fingerprint')
    require(file_sha256(artifact) == record['scheduleSha256'], 'Archived source changed while reading it')
    audit, _ = verify_schedule(fixtures, data, digest, schedule)
    require(not audit['hardViolations'] and not record['hardViolations'],
            f'Archived {case} schedule failed the independent hard checks')
    require(tuple(record['score']) == audit['score'] and record['businessSignature'] == audit['businessSignature'],
            f'Archived {case} score or signature differs from independent verification')
    provenance = dict(case=case, originCase=origin, inputSha256=digest, frozenFileSha256=frozen_sha,
                      optionsSha256=historical['optionsSha256'], referenceScheduleSha256=file_sha256(historical_schedule),
                      archiveFile=str(artifact), scheduleSha256=record['scheduleSha256'], score=audit['score'],
                      businessSignature=audit['businessSignature'])
    return schedule, provenance


def _version(fixtures):
    version = current_version()
    sources = [*sorted((ROOT / 'backend').glob('*.py')), Path(__file__).resolve()]
    version['sources'] = {Path(name).as_posix(): digest for name, digest in version['sources'].items()}
    version['sources'].update({path.relative_to(ROOT).as_posix(): file_sha256(path) for path in sources})
    version['independentAcceptanceSources'] = {
        name: file_sha256(fixtures / 'independent_acceptance' / name)
        for name in ('cases.py', 'run_acceptance.py', 'witness.py')
    }
    return version


def _promote(archive, case, path, metrics_path, metrics):
    digest = metrics['reference']['inputSha256']
    _, _, best = load_archived_incumbent(archive, digest, case)
    if not metrics['meetsFullEvaluator'] or rank(metrics['audit']['score']) <= rank(best['score']):
        return False
    audit = metrics['audit']
    provenance = dict(run=path.parents[2].name, kind='solver', temperature='warm', mode=metrics['mode'],
                      version=metrics['version'], budgetKind=metrics['budgetKind'],
                      budgetSeconds=metrics['budgetSeconds'], wallSeconds=metrics['wallSeconds'],
                      withinBudget=metrics['withinBudget'], inputSha256=digest,
                      scheduleSha256=metrics['scheduleSha256'], sourceMetricsSha256=file_sha256(metrics_path),
                      donorInputSha256=metrics['transfer']['donor']['inputSha256'],
                      donorScheduleSha256=metrics['transfer']['donor']['scheduleSha256'],
                      targetSourceScheduleSha256=metrics['sourceScheduleSha256'],
                      optimalInEntireModel=False, newScheduleVersusHint=metrics['newScheduleVersusHint'],
                      newScheduleVersusReference=audit['businessSignature'] != metrics['reference']['businessSignature'])
    with closing(sqlite3.connect(archive / 'incumbents.sqlite3', timeout=30)) as database:
        database.executescript(SCHEMA)
        return consider(database, archive, case, path, provenance | audit)


def _release_aligned_template(data, options, donor, protect_delivery=False):
    from exact_lot_symmetry import canonical_lot_hint, first_resource_time, template_release_classes
    from exact_scheduler import _load_lots, _production_calendar
    from input_rules import resolve_wip
    from platforms import normalize_platforms
    from scheduler import HOUR

    prepared = normalize_platforms(data)
    prepared['wip'] = resolve_wip(prepared)
    ctx = _production_calendar(prepared, options)
    _load_lots(ctx)
    ready = {lot['key']: lot['ready'] for lot in ctx['lots']}
    classes = template_release_classes(ctx)
    if protect_delivery:
        from exact_release_matching import priority_release_classes

        classes = priority_release_classes(donor, classes, ready)
    aligned = canonical_lot_hint(donor, classes)

    def conflicts(template):
        delays = [(lot, ready[lot['key']] - start) for lot in template['lots'] if lot['key'] in ready
                  and (start := first_resource_time(lot)) is not None and start < ready[lot['key']]]
        impacted_deliveries = sum(lot.get('complete') is not None
                                  and template['start'] <= lot['complete'] < template['monthEnd']
                                  for lot, _ in delays)
        return {'lots': len(delays), 'totalHours': sum(delay for _, delay in delays) / HOUR,
                'donorMonthlyLotsAffected': impacted_deliveries}

    return aligned, dict(policy='donor-delivery' if protect_delivery else 'release-order',
                         equivalentGroups=len(classes), before=conflicts(donor), after=conflicts(aligned))


def run(args):
    started = monotonic()
    left = work_root(args.fixtures, args.donor_case)
    right = work_root(args.fixtures, args.target_case)
    data, digest, frozen_sha, options, historical_metrics, historical_path = right
    order = compare_release_inputs(left[0], data, left[3], options)
    require(left[1] != digest, 'Release transfer requires two distinct frozen input fingerprints')
    donor, donor_source = _archived_schedule(args.fixtures, args.archive, args.donor_case, left)
    target, target_source = _archived_schedule(args.fixtures, args.archive, args.target_case, right)
    alignment = None
    if args.relabel_by_release:
        donor, alignment = _release_aligned_template(data, options, donor, args.protect_donor_delivery)
    neighborhood = None
    mode = 'fixed-order-calendar'
    search_options = {}
    if args.release_neighborhood_size is not None:
        neighborhood = dict(size=args.release_neighborhood_size, offset=args.release_neighborhood_offset)
        mode = 'neighborhood'
        search_options = dict(neighborhood_flexible_calendar=True, neighborhood_size=neighborhood['size'],
                              neighborhood_offset=neighborhood['offset'])
    transfer = dict(donor=donor_source, target=target_source, releases=order.report(),
                    mode=mode, fixedResourceOrder=neighborhood is None, releaseNeighborhood=neighborhood,
                    releaseAlignment=alignment)
    if args.dry_run:
        print(json.dumps(transfer, ensure_ascii=False, indent=2))
        return 0

    args.out.mkdir(parents=True, exist_ok=False)
    destination = args.out / args.target_case / 'warm'
    destination.mkdir(parents=True)
    for name, source in (('donor', donor_source), ('target', target_source)):
        snapshot = args.out / f'{name}-{source["scheduleSha256"]}.schedule.json.gz'
        materialize(Path(source['archiveFile']), snapshot, source['scheduleSha256'])
        source['snapshot'] = snapshot.name
    version = _version(args.fixtures)
    reference = reference_summary(args.fixtures, args.target_case, data, digest, frozen_sha,
                                  historical_metrics, historical_path)
    record_path = args.out / 'transfer.json'
    record = dict(status='running', transfer=transfer, version=version, core=args.core,
                  solverBudgetSeconds=args.seconds, sourcePreparationSeconds=monotonic()-started)
    write_json(record_path, record)

    try:
        from exact_scheduler import solve_exact

        with (destination / 'events.jsonl').open('w', encoding='utf-8', buffering=1) as events:
            def progress(event):
                events.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')

            solve_started = monotonic()
            solver = solve_exact(data, options, wall_seconds=args.seconds, workers=1, hint=target,
                                 mode=mode, resource_order_template=donor, progress=progress, **search_options)
            wall = monotonic() - solve_started
        schedule = solver.pop('schedule')
        require(solver['inputSha256'] == digest and solver['resourceOrderTemplate']
                and solver['resourceTemplateInputSha256'] == left[1], 'Solver input or template fingerprint changed')
        # The archive treats solver.optimal as full-domain proof. Retain local proof separately.
        solver['optimalWithinSearchScope'] = solver['optimal']
        solver['optimal'] = False
        transfer.update(boundScope=solver['boundScope'], templateReleaseImpactLots=solver['templateReleaseImpactLots'])
        metrics = dict(case=args.target_case, temperature='warm', mode=mode,
                       budgetKind='extended', budgetSeconds=args.seconds, wallSeconds=wall,
                       withinBudget=wall <= args.seconds, reference=reference, version=version,
                       solver=solver, solverReturnedFeasible=False, transfer=transfer,
                       sourceScheduleSha256=target_source['scheduleSha256'], passed=False)
        metrics_path = destination / 'metrics.json'
        if schedule is None:
            write_json(metrics_path, metrics | dict(totalWallSeconds=monotonic()-started))
            write_json(record_path, record | dict(status='no-schedule', metrics=str(metrics_path.relative_to(args.out))))
            return 2

        staged = destination / 'unverified-schedule.json.gz'
        write_gzip(staged, schedule)
        verify_started = monotonic()
        audit, trajectories = verify_schedule(args.fixtures, data, digest, read_json(staged))
        write_json(destination / 'independent-audit.json', audit)
        require(not audit['hardViolations'], 'Candidate failed the independent hard checks')
        require(rank(audit['score']) == tuple(solver['rank']), 'Solver score differs from independent verification')
        schedule_path = destination / 'schedule.json.gz'
        staged.rename(schedule_path)
        trajectories_path = destination / 'trajectories.json.gz'
        write_gzip(trajectories_path, trajectories)
        matched = rank(audit['score']) >= rank(reference['score'])
        improved = rank(audit['score']) > rank(target_source['score'])
        metrics.update(audit=audit, solverReturnedFeasible=True, meetsFullEvaluator=matched,
                       gainsVsTargetArchive=improved, passed=matched and metrics['withinBudget'],
                       newScheduleVersusHint=audit['businessSignature'] != target_source['businessSignature'],
                       independentVerificationSeconds=monotonic()-verify_started, totalWallSeconds=monotonic()-started,
                       scheduleSha256=file_sha256(schedule_path), trajectoriesSha256=file_sha256(trajectories_path))
        write_json(metrics_path, metrics)
        promoted = args.promote and _promote(args.archive, args.target_case, schedule_path, metrics_path, metrics)
        write_json(record_path, record | dict(status='verified', score=audit['score'], promoted=promoted,
                                              metrics=str(metrics_path.relative_to(args.out)),
                                              scheduleSha256=metrics['scheduleSha256']))
        print('verified', args.target_case, audit['score'], 'improved', improved, 'promoted', promoted, flush=True)
        return 0
    except (Exception, KeyboardInterrupt) as error:
        write_json(record_path, record | dict(status='failed', error=f'{type(error).__name__}: {error}'))
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--donor-case', choices=SCENARIOS, required=True)
    parser.add_argument('--target-case', choices=SCENARIOS, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True, help='new results directory outside Git')
    parser.add_argument('--seconds', type=float, required=True, help='wall-clock budget passed to the exact solver')
    parser.add_argument('--core', type=int)
    parser.add_argument('--relabel-by-release', action='store_true',
                        help='match interchangeable donor routes to the target Lot release order')
    parser.add_argument('--protect-donor-delivery', action='store_true',
                        help='prioritize donor trajectories that currently meet the month cutoff when matching')
    parser.add_argument('--release-neighborhood-size', type=int,
                        help='allow changes to donor CP and BAKE order around release-affected lots')
    parser.add_argument('--release-neighborhood-offset', type=int, default=0,
                        help='skip this many lots in the release-impact ranking')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true', help='validate the frozen pair and archives without solving or writing')
    action.add_argument('--promote', action='store_true', help='install only a strict independently verified target improvement')
    args = parser.parse_args(argv)
    if not isfinite(args.seconds) or args.seconds <= 0:
        parser.error('--seconds must be finite and positive')
    if args.release_neighborhood_size is not None and args.release_neighborhood_size <= 0:
        parser.error('--release-neighborhood-size must be positive')
    if args.protect_donor_delivery and not args.relabel_by_release:
        parser.error('--protect-donor-delivery requires --relabel-by-release')
    if args.release_neighborhood_offset < 0 or (args.release_neighborhood_offset and args.release_neighborhood_size is None):
        parser.error('--release-neighborhood-offset requires a size and must be nonnegative')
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
