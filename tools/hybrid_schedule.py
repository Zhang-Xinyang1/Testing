"""Production CLI for CP-SAT with genetic dispatch and protected delivery repair."""

import argparse
import json
from pathlib import Path
import sys

def main():
    # Spawned GA workers do not need to load OR-Tools or its native libraries.
    from exact_schedule import _open, _read
    from exact_hybrid import solve_hybrid

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--options', type=Path)
    parser.add_argument('--wall-seconds', type=float, default=180)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    payload = _read(args.input)
    options = _read(args.options) if args.options else payload.get('options', {})
    response = solve_hybrid(payload.get('input', payload), options, wall_seconds=args.wall_seconds)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with _open(args.out, 'wt') as stream:
        json.dump(response, stream, ensure_ascii=False, allow_nan=False,
                  indent=None if args.out.suffix == '.gz' else 2)
        stream.write('\n')
    return 2 if response['schedule'] is None else 0


if __name__ == '__main__':
    sys.exit(main())
