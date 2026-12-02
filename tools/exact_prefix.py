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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--options', type=Path)
    parser.add_argument('--hint', type=Path)
    parser.add_argument('--strict-reference', type=Path)
    parser.add_argument('--objective', choices=OBJECTIVES, default=OBJECTIVES[0])
    parser.add_argument('--wall-seconds', type=float, required=True)
    parser.add_argument('--time-quantum-us', type=int)
    parser.add_argument('--cp-encoding', choices=('explicit', 'lazy'), default='lazy')
    parser.add_argument('--progress-jsonl', type=Path)
    args = parser.parse_args()
    if not isfinite(args.wall_seconds) or args.wall_seconds <= 0:
        parser.error('--wall-seconds must be finite and positive')
    if args.out.exists() or args.progress_jsonl and args.progress_jsonl.exists():
        parser.error('result and progress paths must be new')
    started = monotonic()
    payload = _read(args.input)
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
                              time_quantum_us=args.time_quantum_us, progress=progress if args.progress_jsonl else None)
    else:
        output = dict(prefix=None, stage=dict(status='NOT_RUN', objective=args.objective), timing={})
    output['timing']['wallSeconds'] = monotonic() - started
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with _open(args.out, 'wt') as stream:
        json.dump(output, stream, ensure_ascii=False, allow_nan=False)
        stream.write('\n')
    return 0 if output['stage']['status'] in ('FEASIBLE', 'OPTIMAL', 'INFEASIBLE') else 2


if __name__ == '__main__':
    sys.exit(main())
