"""Prove monthly wafer or changeover bounds with a finite production prefix."""

import argparse
import json
from math import isfinite
from pathlib import Path
import sys
from time import monotonic

from exact_schedule import _open, _read
from exact_prefix_solver import OBJECTIVES, solve_prefix


def _schedule(path):
    if path is None:
        return None
    payload = _read(path)
    schedule = payload.get('schedule', payload)
    if not isinstance(schedule, dict):
        raise ValueError('The supplied file does not contain a full scheduling result')
    return schedule


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name('.part-' + path.name)
    with _open(pending, 'wt') as stream:
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
        stream.write('\n')
    pending.replace(path)


def _complete(data, options, hint, prefix_result, path, seconds):
    from diagnostics import inspect_run
    from exact_prefix_completion import build_prefix_completion_template, replay_prefix_completion

    started = monotonic()
    template, details = build_prefix_completion_template(data, prefix_result, options=options, reference=hint)
    remaining = seconds - (monotonic() - started)
    if remaining <= 0:
        return dict(status='NOT_RUN', reason='completion budget exhausted during template preparation', details=details)
    complete = replay_prefix_completion(data, template, wall_seconds=remaining, options=options)
    schedule = complete.get('schedule')
    report = dict(status='no-complete-schedule', wallSeconds=monotonic() - started, details=details)
    if schedule is not None:
        findings, wafers = inspect_run(dict(input=data, result=schedule))
        hard = [row for row in findings if row['code'].startswith('R')]
        original = prefix_result['stage']
        verified = (not hard and wafers == complete['rank'][0] == original['completedWafers']
                    and -complete['rank'][1] == original['monthlyChangeovers'])
        complete['productionAudit'] = dict(completedWafers=wafers, hardViolations=hard)
        report.update(status='verified' if verified else 'verification-failed', rank=complete['rank'],
                      wallSeconds=monotonic() - started, path=str(path))
    complete['prefixCompletion'] = report
    _write(path, complete)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--options', type=Path)
    parser.add_argument('--hint', type=Path)
    parser.add_argument('--strict-reference', type=Path)
    parser.add_argument('--minimum-wafers', type=int, help='inclusive primary feasibility threshold')
    parser.add_argument('--objective', choices=OBJECTIVES, default=OBJECTIVES[0])
    parser.add_argument('--wall-seconds', type=float, required=True)
    parser.add_argument('--time-quantum-us', type=int)
    parser.add_argument('--cp-encoding', choices=('explicit', 'lazy'), default='lazy')
    parser.add_argument('--bake-encoding', choices=('pooled', 'sorted'), default='pooled')
    parser.add_argument('--lazy-physical-arcs', action='store_true')
    parser.add_argument('--lazy-link-seconds', type=float)
    parser.add_argument('--monthly-windows', action='store_true')
    parser.add_argument('--proof-partition', type=Path, help='JSON path of complementary monthly decisions')
    parser.add_argument('--lot-symmetry', action='store_true', help='order monthly indicators for interchangeable Lots')
    parser.add_argument('--release-order-symmetry', action='store_true',
                        help='order the first CP start across release groups of interchangeable Lots')
    parser.add_argument('--progress-jsonl', type=Path)
    parser.add_argument('--complete-out', type=Path, help='optionally reconstruct and verify the entire route')
    parser.add_argument('--completion-seconds', type=float, default=60)
    args = parser.parse_args()
    if not isfinite(args.wall_seconds) or args.wall_seconds <= 0:
        parser.error('--wall-seconds must be finite and positive')
    outputs = [path.resolve() for path in (args.out, args.complete_out, args.progress_jsonl) if path is not None]
    if len(set(outputs)) != len(outputs) or any(path.exists() for path in outputs):
        parser.error('result and progress paths must be new')
    if args.complete_out and (not isfinite(args.completion_seconds) or args.completion_seconds <= 0):
        parser.error('--completion-seconds must be finite and positive')
    started = monotonic()
    payload = _read(args.input)
    partition = _read(args.proof_partition) if args.proof_partition else []
    if not isinstance(partition, list):
        parser.error('--proof-partition must contain a JSON array')
    options = _read(args.options) if args.options else payload.get('options', {})
    hint, reference = _schedule(args.hint), _schedule(args.strict_reference)
    if args.progress_jsonl:
        args.progress_jsonl.parent.mkdir(parents=True, exist_ok=True)

    def progress(event):
        with args.progress_jsonl.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(event, elapsedSeconds=monotonic() - started)) + '\n')

    remaining = args.wall_seconds - (monotonic() - started)
    if remaining > 0:
        output = solve_prefix(payload.get('input', payload), options, wall_seconds=remaining,
                              objective=args.objective, hint=hint, reference=reference, cp_encoding=args.cp_encoding,
                              time_quantum_us=args.time_quantum_us, progress=progress if args.progress_jsonl else None,
                              lazy_physical_arcs=args.lazy_physical_arcs, minimum_wafers=args.minimum_wafers,
                              lazy_link_seconds=args.lazy_link_seconds, monthly_windows=args.monthly_windows,
                              bake_encoding=args.bake_encoding, partition=partition, lot_symmetry=args.lot_symmetry,
                              release_order_symmetry=args.release_order_symmetry)
    else:
        output = dict(prefix=None, stage=dict(status='NOT_RUN', objective=args.objective), timing={})
    output['timing']['wallSeconds'] = monotonic() - started
    _write(args.out, output)
    if args.complete_out and output.get('prefix') is not None:
        try:
            output['completion'] = _complete(payload.get('input', payload), options, hint, output,
                                             args.complete_out, args.completion_seconds)
        except ValueError as issue:
            output['completion'] = dict(status='no-complete-schedule', reason=str(issue))
        output['timing']['wallWithCompletionSeconds'] = monotonic() - started
        _write(args.out, output)
    if output.get('completion', {}).get('status', 'verified') != 'verified':
        return 2
    return 0 if output['stage']['status'] in ('FEASIBLE', 'OPTIMAL', 'INFEASIBLE') else 2


if __name__ == '__main__':
    sys.exit(main())
