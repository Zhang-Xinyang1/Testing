"""Write a solver-free, reproducible weighted CP capacity certificate."""

import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'backend/exact_weighted_changeover_bound.py'
sys.path.insert(0, str(SOURCE.parent))


def _region(text):
    weight, divider, group_names = text.partition(':')
    if not divider or not weight.isdecimal() or not group_names:
        raise argparse.ArgumentTypeError('Specify a weighted region as integer:TYPE[,TYPE]')
    return group_names.split(','), int(weight)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--through', type=int, required=True)
    parser.add_argument('--region', action='append', type=_region, required=True)
    parser.add_argument('--processing-only', action='store_true')
    parser.add_argument('--card-prep', action='store_true')
    parser.add_argument('--machine-capacity', action='store_true')
    parser.add_argument('--conservative-calendar', action='store_true')
    args = parser.parse_args()

    from exact_weighted_changeover_bound import weighted_changeover_certificate

    opener = gzip.open if args.input.suffix.lower() == '.gz' else open
    with opener(args.input, 'rt', encoding='utf-8-sig') as stream:
        payload = json.load(stream)
    result = weighted_changeover_certificate(payload.get('input', payload), args.region, through=args.through,
                                            recipe_prep=not args.processing_only, card_prep=args.card_prep,
                                            conservative=args.conservative_calendar,
                                            machine_capacity=args.machine_capacity)
    if payload.get('inputSha256', result['inputSha256']) != result['inputSha256']:
        parser.error('Frozen wrapper fingerprint differs from its actual input')
    result['implementationSha256'] = sha256(SOURCE.read_bytes()).hexdigest()
    result['codeCommit'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    report = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding='utf-8')
    else:
        print(report, end='')


if __name__ == '__main__':
    main()
