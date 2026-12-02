"""Compute a monthly wafer bound or test full-delivery CP recipe blocks."""

import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from scheduler import input_fingerprint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='input JSON or JSON.gz')
    parser.add_argument('--out', type=Path, help='optional aggregate result JSON file')
    parser.add_argument('--wall-seconds', type=float, default=30)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--core', type=int, help='optional logical CPU affinity')
    parser.add_argument('--period-days', type=int, default=7)
    parser.add_argument('--verified-incumbent', type=int, help='independently verified monthly wafer count')
    parser.add_argument('--keep-accepted-borrows', action='store_true',
                        help='condition the bound on retaining accepted production borrow appointments')
    parser.add_argument('--recipe-block-quantum-ms', type=int,
                        help='test the minimum-introduction changeover threshold on an outward-rounded clock')
    parser.add_argument('--recipe-block-through', type=int,
                        help='maximal changeovers allowed in the recipe-block relaxation')
    args = parser.parse_args()
    if args.recipe_block_quantum_ms is not None and (
            args.verified_incumbent is not None or args.keep_accepted_borrows or args.workers != 1):
        parser.error('the recipe block threshold is a single-worker full-delivery relaxation')
    if args.recipe_block_through is not None and args.recipe_block_quantum_ms is None:
        parser.error('--recipe-block-through requires --recipe-block-quantum-ms')

    if args.core is not None:
        from psutil import Process

        Process().cpu_affinity([args.core])
    opener = gzip.open if args.input.suffix.lower() == '.gz' else open
    with opener(args.input, 'rt', encoding='utf-8-sig') as source:
        payload = json.load(source)
    data = payload.get('input', payload)
    fingerprint = input_fingerprint(data)
    if payload.get('inputSha256', fingerprint) != fingerprint:
        parser.error('input fingerprint differs from the frozen wrapper')
    if args.recipe_block_quantum_ms is None:
        from exact_upper_bound import primary_wafer_bound

        result = primary_wafer_bound(data, wall_seconds=args.wall_seconds, workers=args.workers,
                                     verified_incumbent=args.verified_incumbent, period_days=args.period_days,
                                     keep_accepted_borrows=args.keep_accepted_borrows)
        source = ROOT / 'backend' / 'exact_upper_bound.py'
    else:
        from exact_recipe_block_bound import recipe_block_threshold

        def progress(row):
            print(json.dumps(row), file=sys.stderr, flush=True)

        result = recipe_block_threshold(data, wall_seconds=args.wall_seconds,
                                        quantum_ms=args.recipe_block_quantum_ms, through=args.recipe_block_through,
                                        progress=progress)
        source = ROOT / 'backend' / 'exact_recipe_block_bound.py'
        cover = ROOT / 'backend' / 'exact_changeover_bound.py'
        result['coverImplementationSha256'] = sha256(cover.read_bytes()).hexdigest()
    result.update(inputSha256=fingerprint, logicalCore=args.core, implementationSha256=sha256(source.read_bytes()).hexdigest())
    report = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.out is None:
        print(report, end='')
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
