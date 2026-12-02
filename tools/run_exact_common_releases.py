"""Replay a checked resource order under common releases for the four no-WIP fixtures."""

import argparse
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import sqlite3
from time import monotonic

from exact_incumbents import consider, load_archived_incumbent, share_equivalent_inputs
from exact_transfer import _archived_schedule, _version
from run_exact_experiment import (ROOT, file_sha256, rank, read_json, reference_summary, require,
                                  verify_schedule, work_root, write_gzip, write_json)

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
                  campaignDecodeBudget=args.campaign_decodes,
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
    report['selectedSource'] = 'common-graph'
    selected_score = report['commonGraph']['score']
    if args.campaign_decodes:
        from exact_campaign_hint import generate_campaign_hint

        stage_started = monotonic()
        fresh = generate_campaign_hint(common.data, options, max_decodes=args.campaign_decodes)
        report['commonCampaignSeconds'] = monotonic() - stage_started
        report['commonCampaign'] = audit_and_save('common-campaign', common.data, common_digest, fresh)
        if rank(report['commonCampaign']['score']) > rank(selected_score):
            candidate, selected_score = fresh, report['commonCampaign']['score']
            report['selectedSource'] = 'common-campaign'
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
            if rank(checked['score']) >= rank(selected_score):
                candidate = schedule
                report['selectedSource'] = 'common-solver'

    report['targets'] = {}
    for case, (data, digest, _, target_options, *_) in frozen.items():
        template = release_template(candidate, data, common.target_classes[case], donor_classes=common.classes)
        lifted = render_release_order(data, template, options=target_options)
        report['targets'][case] = audit_and_save(case, data, digest, lifted)
    report['totalWallSeconds'] = monotonic() - started
    write_json(args.out / 'experiment.json', report)
    if args.promote:
        print(json.dumps(promote(args, frozen, report), ensure_ascii=False))
    print(json.dumps({case: target['score'] for case, target in report['targets'].items()}, ensure_ascii=False))


def promote(args, frozen, report):
    """Independently replay the saved output before updating any target archive."""
    changed = {}
    report_hash = file_sha256(args.out / 'experiment.json')
    with closing(sqlite3.connect(args.archive / 'incumbents.sqlite3', timeout=30)) as database:
        for case, candidate in report['targets'].items():
            data, digest, frozen_sha, _, historical_metrics, historical = frozen[case]
            _, _, best = load_archived_incumbent(args.archive, digest, case)
            if rank(candidate['score']) <= rank(best['score']):
                continue
            artifact = args.out / case / 'schedule.json.gz'
            require(file_sha256(artifact) == candidate['scheduleSha256'], 'The target artifact changed before promotion')
            replay, _ = verify_schedule(args.fixtures, data, digest, read_json(artifact))
            require(not replay['hardViolations'] and tuple(candidate['score']) == replay['score'],
                    'The target artifact failed independent promotion replay')
            reference = reference_summary(args.fixtures, case, data, digest, frozen_sha, historical_metrics, historical)
            record = dict(run=args.out.name, kind='common-release-replay', mode=report['selectedSource'],
                          version=report['sourceVersion'], temperature='warm', budgetKind='extended',
                          wallSeconds=report['totalWallSeconds'], withinBudget=None, inputSha256=digest,
                          sourceMetricsSha256=report_hash, scheduleSha256=candidate['scheduleSha256'],
                          donorInputSha256=report['commonGraph']['inputSha256'], optimalInEntireModel=False,
                          newScheduleVersusReference=replay['businessSignature'] != reference['businessSignature'])
            changed[case] = consider(database, args.archive, case, artifact, record | replay)
        peers = share_equivalent_inputs(database, args.archive, args.fixtures) if any(changed.values()) else {}
    promotions = dict(targets=changed, equivalentInputs=peers, experimentSha256=report_hash)
    write_json(args.out / 'promotions.json', promotions)
    return promotions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--base', choices=CASES, default='thirteen')
    parser.add_argument('--seconds', type=float, default=0)
    parser.add_argument('--campaign-decodes', type=int, default=0,
                        help='also decode fresh recipe campaigns from the common release input')
    parser.add_argument('--core', type=int)
    parser.add_argument('--promote', action='store_true', help='archive only strict independently verified improvements')
    args = parser.parse_args()
    args.out = args.out.resolve()
    if not isfinite(args.seconds) or args.seconds < 0:
        parser.error('Provide a finite nonnegative solve budget')
    if not 0 <= args.campaign_decodes <= 32:
        parser.error('Use 0 to 32 fresh campaign decodes')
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
