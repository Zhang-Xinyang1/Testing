"""Independently audit a replacement of one complete physical Lot trajectory."""

import argparse
from math import isfinite
from pathlib import Path
from time import monotonic

import psutil

from exact_graph_beam import _source
from exact_trajectory_replacement import render_trajectory_replacement
from run_exact_experiment import ROOT, SCENARIOS, current_version, file_sha256, rank, read_json, write_gzip, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--case', choices=SCENARIOS, required=True)
    hint = parser.add_mutually_exclusive_group(required=True)
    hint.add_argument('--hint', type=Path)
    hint.add_argument('--archive', type=Path)
    parser.add_argument('--enter', required=True, help='source row key of the larger late Lot')
    parser.add_argument('--leave', required=True, help='source row key of the smaller on-time Lot')
    parser.add_argument('--borrow-starts', type=Path, help='local appointment ID to epoch millisecond mapping')
    parser.add_argument('--allow-intermediate-loss', type=int, default=0, help='maximum protected wafer displacement')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--core', type=int)
    parser.add_argument('--budget-seconds', type=float, default=90)
    parser.add_argument('--prior-search-seconds', type=float, default=0)
    args = parser.parse_args()
    args.input = None
    if (not isfinite(args.budget_seconds) or not 0 <= args.prior_search_seconds < args.budget_seconds
            or args.allow_intermediate_loss < 0):
        parser.error('Use positive budget, nonnegative prior time inside the budget and nonnegative allowed loss')
    args.out = args.out.resolve()
    if args.out == ROOT or ROOT in args.out.parents:
        parser.error('--out must be outside this worktree')
    if args.core is not None:
        psutil.Process().cpu_affinity([args.core])

    started = monotonic()
    output = args.out / args.case / 'warm'
    output.mkdir(parents=True)
    data, options, reference, source, before, sha, audit_schedule = _source(args)
    starts = read_json(args.borrow_starts) if args.borrow_starts else None
    version = current_version()
    for filename in ('tools/exact_graph_replace.py', 'backend/exact_trajectory_replacement.py'):
        version['sources'][filename] = file_sha256(ROOT / filename)
    metrics = dict(case=args.case, temperature='warm', mode='verified-whole-trajectory-replacement',
                   budgetKind='extended', budgetSeconds=args.budget_seconds, reference=reference, version=version,
                   sourceScheduleSha256=sha, sourceScore=before['score'], borrowAppointmentsMoved=len(starts or {}),
                   borrowStartsSha256=file_sha256(args.borrow_starts) if args.borrow_starts else None,
                   allowedIntermediateLoss=args.allow_intermediate_loss, solver=dict(optimal=False))
    try:
        plan = render_trajectory_replacement(data, source, args.enter, args.leave, options=options,
                                             borrow_starts=starts, allowed_loss_wafer=args.allow_intermediate_loss)
    except ValueError as error:
        metrics.update(status=str(error), passed=False, solverReturnedFeasible=False,
                       wallSeconds=args.prior_search_seconds+monotonic()-started)
        write_json(output / 'metrics.json', metrics)
        print(error, flush=True)
        return 2
    cutoff = plan['monthEnd']
    plan['runMs'] = round(1000*(args.prior_search_seconds+monotonic()-started))
    audit, trace = audit_schedule(plan)
    elapsed = args.prior_search_seconds+monotonic()-started
    monthly = {lot['key'] for lot in plan['lots'] if lot['complete'] < cutoff}
    previous = {lot['key']: lot['wafer'] for lot in source['lots'] if lot['complete'] < cutoff}
    lost = previous.keys() - monthly - {args.leave}
    protected_loss = sum(previous[key] for key in lost)
    feasible = (not audit['hardViolations'] and args.enter in monthly and args.leave not in monthly
                and protected_loss <= args.allow_intermediate_loss)
    improved = feasible and not protected_loss and rank(audit['score']) > rank(before['score'])
    write_json(output / 'independent-audit.json', audit)
    metrics.update(audit=audit, wallSeconds=elapsed, withinBudget=elapsed <= args.budget_seconds,
                   solverReturnedFeasible=feasible, passed=improved and elapsed <= args.budget_seconds,
                   newScheduleVersusHint=audit['businessSignature'] != before['businessSignature'],
                   displacedProtectedWafers=protected_loss, gainsVsSource=improved)
    if feasible:
        schedule_path, trace_path = output / 'schedule.json.gz', output / 'trajectories.json.gz'
        write_gzip(schedule_path, plan)
        write_gzip(trace_path, trace)
        metrics.update(scheduleSha256=file_sha256(schedule_path), trajectoriesSha256=file_sha256(trace_path))
    write_json(output / 'metrics.json', metrics)
    print('audited', args.case, audit['score'], 'hard violations', len(audit['hardViolations']), 'improved', improved)
    return 0 if feasible else 2


if __name__ == '__main__':
    raise SystemExit(main())
