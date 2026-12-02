"""Replay a checked resource order under common releases for the four no-WIP fixtures."""

import argparse
import json
from math import isfinite
from pathlib import Path
from time import monotonic

from exact_transfer import _archived_schedule, _version
from run_exact_experiment import ROOT, file_sha256, rank, require, verify_schedule, work_root, write_gzip, write_json

from exact_common_releases import common_releases, release_template
from exact_graph_retiming import render_release_order
from exact_lot_symmetry import first_resource_time
from exact_scheduler import solve_exact
from scheduler import parse_date


CASES = ('single', 'five', 'nine', 'thirteen')


def run(args):
    started = monotonic()
    frozen = {case: work_root(args.fixtures, case) for case in CASES}
    profiles = {case: (values[0], values[3]) for case, values in frozen.items()}
    common = common_releases(profiles, args.base)
    options = profiles[args.base][1]
    origin, provenance = _archived_schedule(args.fixtures, args.archive, args.base, frozen[args.base])
    args.out.mkdir(parents=True, exist_ok=False)
    write_gzip(args.out / 'common-input.json.gz', common.data)
    write_gzip(args.out / 'origin-schedule.json.gz', origin)
    report = dict(base=args.base, origin=provenance, sourceVersion=_version(args.fixtures),
                  candidateScope='common-release-fixed-resource-order', solverBudgetSeconds=args.seconds,
                  groups=len(common.classes), laterPositions=common.later_positions, delaySeconds=common.delay_seconds)
    report['sourceVersion']['sources'][Path(__file__).resolve().relative_to(ROOT).as_posix()] = file_sha256(Path(__file__))

    initial = release_template(origin, common.data, common.classes)
    delays = []
    for lot in initial['lots']:
        first = first_resource_time(lot)
        release = parse_date(lot['release'])
        if first is not None and first < release:
            delays.append(release - first)
    report.update(sourceConflicts=len(delays), sourceConflictMillis=sum(delays))
    write_json(args.out / 'experiment.json', report)

    def audit_and_save(name, data, digest, schedule):
        audit, routes = verify_schedule(args.fixtures, data, digest, schedule)
        require(not audit['hardViolations'], f'Independent hard checks failed for {name}')
        out = args.out / name
        out.mkdir()
        write_json(out / 'audit.json', audit)
        write_gzip(out / 'schedule.json.gz', schedule)
        write_gzip(out / 'trajectories.json.gz', routes)
        return dict(inputSha256=digest, score=audit['score'], hardViolations=0,
                    scheduleSha256=file_sha256(out / 'schedule.json.gz'))

    candidate = render_release_order(common.data, initial, options=options)
    common_digest = candidate['changeovers']['inputSha256']
    report['commonGraph'] = audit_and_save('common-graph', common.data, common_digest, candidate)
    if args.seconds:
        with (args.out / 'solver-events.jsonl').open('w', encoding='utf-8', buffering=1) as events:
            result = solve_exact(common.data, options, wall_seconds=args.seconds, workers=1, hint=candidate,
                                 mode='fixed-order-calendar',
                                 progress=lambda event: events.write(json.dumps(event, allow_nan=False) + '\n'))
        schedule = result.pop('schedule')
        report['solver'] = result
        if schedule is not None:
            checked = audit_and_save('common-solver', common.data, common_digest, schedule)
            require(rank(checked['score']) == tuple(result['rank']), 'The common solver score differs from replay')
            report['commonSolver'] = checked
            if rank(checked['score']) >= rank(report['commonGraph']['score']):
                candidate = schedule

    report['targets'] = {}
    for case, (data, digest, _, target_options, *_) in frozen.items():
        template = release_template(candidate, data, common.target_classes[case], donor_classes=common.classes)
        lifted = render_release_order(data, template, options=target_options)
        report['targets'][case] = audit_and_save(case, data, digest, lifted)
    report['totalWallSeconds'] = monotonic() - started
    write_json(args.out / 'experiment.json', report)
    print(json.dumps({case: target['score'] for case, target in report['targets'].items()}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--base', choices=CASES, default='thirteen')
    parser.add_argument('--seconds', type=float, default=0)
    parser.add_argument('--core', type=int)
    args = parser.parse_args()
    args.out = args.out.resolve()
    if not isfinite(args.seconds) or args.seconds < 0:
        parser.error('Provide a finite nonnegative solve budget')
    if args.out.exists() or any((part / '.git').exists() for part in (args.out, *args.out.parents)):
        parser.error('--out must be a new directory outside all Git worktrees')
    if args.core is not None:
        import psutil

        psutil.Process().cpu_affinity([args.core])
    args.fixtures = args.fixtures.resolve(strict=True)
    args.archive = args.archive.resolve(strict=True)
    run(args)


if __name__ == '__main__':
    main()
