"""Replay an integer CP capacity exclusion for a proposed full-delivery deadline."""

import argparse
import json
from pathlib import Path

from run_exact_experiment import ROOT, SCENARIOS, file_sha256, read_json, sha256_json, work_root, write_json
from exact_full_delivery_time_bound import full_delivery_time_bound, integer_timestamp


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument('--input', type=Path, help='standard raw input JSON or a frozen wrapper')
    sources.add_argument('--fixtures', type=Path, help='local independent frozen acceptance root')
    parser.add_argument('--case', choices=SCENARIOS, default='allcp', help='scenario when using frozen fixtures')
    parser.add_argument('--options', type=Path, help='production run controls for a standard raw input')
    parser.add_argument('--type', dest='types', action='append', required=True, help='CP type, repeat for a union')
    parser.add_argument('--cutoff', required=True, help='absolute time; a local value uses the production time zone')
    parser.add_argument('--out', type=Path, required=True, help='new output JSON file')
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if out.exists():
        parser.error('--out already exists')
    if args.fixtures and args.options:
        parser.error('--fixtures uses its recorded production options')
    if args.fixtures:
        data, digest, frozen_sha, options, _, _ = work_root(args.fixtures.resolve(strict=True), args.case)
        source = {'case': args.case, 'frozenFileSha256': frozen_sha}
    else:
        payload = read_json(args.input.resolve(strict=True))
        data = payload.get('input', payload)
        digest = payload.get('inputSha256') if 'input' in payload else None
        options = payload.get('options', {}) if 'input' in payload else {}
        source = {'inputFileSha256': file_sha256(args.input)}
    if args.options:
        options = options | read_json(args.options.resolve(strict=True))
    certificate = full_delivery_time_bound(data, types=args.types, cutoff_ms=integer_timestamp(args.cutoff), options=options)
    if digest is not None and certificate['inputSha256'] != digest:
        raise ValueError('Source input fingerprint changed after normalization')
    implementation = [Path(__file__).resolve(), ROOT / 'backend/exact_full_delivery_time_bound.py',
                      ROOT / 'backend/exact_changeover_bound.py', ROOT / 'backend/scheduler.py']
    record = certificate | source | dict(requestedCutoff=args.cutoff, optionsSha256=sha256_json(options), nativeSolverCalled=False,
                                         sources={p.relative_to(ROOT).as_posix(): file_sha256(p) for p in implementation})
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, record)
    print(json.dumps({field: record[field] for field in ('status', 'requiredMonthlyWafers', 'mandatoryWorkMs',
                                                       'shortageMs', 'lowerBounds')}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
