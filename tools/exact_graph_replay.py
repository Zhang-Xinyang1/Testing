"""Replay an explicit CP order or calendar placement and independently audit it."""

import argparse
from pathlib import Path
from time import monotonic

import psutil

from exact_graph_beam import _source
from exact_graph_retiming import render_fixed_calendar_order
from run_exact_experiment import ROOT, SCENARIOS, current_version, file_sha256, rank, read_json, write_gzip, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--case', choices=SCENARIOS, required=True)
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument('--archive', type=Path)
    origin.add_argument('--hint', type=Path)
    parser.add_argument('--template', type=Path, help='complete plan containing a CP order template')
    parser.add_argument('--borrow-starts', type=Path, help='local appointment-ID-to-epoch-millisecond JSON mapping')
    parser.add_argument('--maintenance-starts', type=Path, help='local maintenance-ID-to-epoch-millisecond JSON mapping')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--core', type=int)
    parser.add_argument('--budget-seconds', type=float, default=100)
    parser.add_argument('--prior-search-seconds', type=float, default=0)
    args = parser.parse_args()
    args.input = None
    if args.budget_seconds <= 0 or not 0 <= args.prior_search_seconds <= args.budget_seconds:
        parser.error('Use a positive budget and a nonnegative prior search time within that budget')
    args.out = args.out.resolve()
    if args.out == ROOT or ROOT in args.out.parents:
        parser.error('--out must be outside this worktree')
    if args.core is not None:
        psutil.Process().cpu_affinity([args.core])
    started = monotonic()
    output = args.out / args.case / 'warm'
    output.mkdir(parents=True, exist_ok=False)
    data, options, reference, source, before, sha, audit_schedule = _source(args)
    choices = {}
    if args.template:
        rows = read_json(args.template)['cpTasks']
        choices = {(row['lotKey'], row['opIndex']): row for row in rows}
        if len(choices) != len(rows):
            raise ValueError('Duplicate operations in the CP order template')
    starts = read_json(args.borrow_starts) if args.borrow_starts else None
    maintenance = read_json(args.maintenance_starts) if args.maintenance_starts else None
    rendering = monotonic()
    candidate = render_fixed_calendar_order(data, source, choices, options=options, borrow_starts=starts,
                                             maintenance_starts=maintenance)
    candidate['runMs'] = round(1000 * (args.prior_search_seconds + monotonic() - started))
    verifying = monotonic()
    audit, trajectories = audit_schedule(candidate)
    elapsed = args.prior_search_seconds + monotonic() - started
    improved = not audit['hardViolations'] and rank(audit['score']) > rank(before['score'])
    version = current_version()
    version['sources'][str(Path(__file__).resolve().relative_to(ROOT))] = file_sha256(Path(__file__))
    write_json(output / 'independent-audit.json', audit)
    metrics = dict(case=args.case, temperature='warm', mode='verified-graph-retiming', budgetKind='extended',
                   budgetSeconds=args.budget_seconds, wallSeconds=elapsed, withinBudget=elapsed <= args.budget_seconds,
                   version=version, sourceScheduleSha256=sha, sourceScore=before['score'], reference=reference,
                   templateSha256=file_sha256(args.template) if args.template else None,
                   borrowStartsSha256=file_sha256(args.borrow_starts) if args.borrow_starts else None,
                   maintenanceStartsSha256=file_sha256(args.maintenance_starts) if args.maintenance_starts else None,
                   maintenanceAppointmentsMoved=len(maintenance or {}),
                   borrowedAppointmentsMoved=len(starts or {}), renderSeconds=verifying-rendering,
                   independentVerificationSeconds=monotonic()-verifying, audit=audit,
                   newScheduleVersusHint=audit['businessSignature'] != before['businessSignature'],
                   solverReturnedFeasible=not bool(audit['hardViolations']),
                   solver=dict(optimal=False), gainsVsSource=improved,
                   passed=improved and elapsed <= args.budget_seconds)
    if improved:
        schedule, trace = output / 'schedule.json.gz', output / 'trajectories.json.gz'
        write_gzip(schedule, candidate)
        write_gzip(trace, trajectories)
        metrics.update(scheduleSha256=file_sha256(schedule), trajectoriesSha256=file_sha256(trace))
    write_json(output / 'metrics.json', metrics)
    print('audited', args.case, audit['score'], 'hard violations', len(audit['hardViolations']), 'improved', improved)
    return 0 if improved else 2


if __name__ == '__main__':
    raise SystemExit(main())
