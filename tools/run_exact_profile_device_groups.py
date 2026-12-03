"""Rebuild and solve the physical device-group relaxation for one fixed CP profile."""

import argparse
import os
from math import isfinite
from pathlib import Path
from time import monotonic

from run_exact_experiment import ROOT, current_version, file_sha256, read_json, write_json
from exact_profile_device_groups import build_device_group_cover, solve_device_cover_cuts, solve_exact_device_cover


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--certificate', type=Path, required=True)
    parser.add_argument('--profile-index', type=int, required=True)
    parser.add_argument('--machine-type', required=True)
    parser.add_argument('--flexible-carry', required=True)
    parser.add_argument('--last-wave', nargs=2, metavar=('FIRST', 'SECOND'),
                        help='derive the physical restriction forced by the last job of an ordered recipe wave')
    parser.add_argument('--ordered-cards', action='store_true',
                        help='charge noncontinuous card use using only admissible recipe orders')
    parser.add_argument('--wall-seconds', type=float, default=30)
    parser.add_argument('--encoding', choices=('cuts', 'groups'), default='cuts')
    parser.add_argument('--core', type=int)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    output = args.out.resolve()
    if ROOT == output or ROOT in output.parents:
        parser.error('Device group evidence stays outside the Git worktree')
    if not isfinite(args.wall_seconds) or args.wall_seconds <= 0:
        parser.error('Use a positive finite solve budget')
    os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
    if args.core is not None:
        import psutil

        psutil.Process().cpu_affinity([args.core])
    begun = monotonic()
    payload = read_json(args.input)
    receipt = read_json(args.certificate)
    source_hash = file_sha256(args.input)
    if receipt['sourceFileSha256'] != source_hash:
        raise ValueError('The receipt and original input file hashes differ')
    certificate = receipt['certificate']
    index = next(row for row in certificate['profiles'] if row['profileIndex'] == args.profile_index)
    record, groups = build_device_group_cover(payload.get('input', payload), certificate, index['profileSha256'],
                                              args.machine_type, args.flexible_carry, late_wave=args.last_wave,
                                              ordered_cards=args.ordered_cards)
    if payload.get('inputSha256', record['inputSha256']) != record['inputSha256']:
        raise ValueError('The reconstructed device groups have a different business input hash')
    preparation = monotonic() - begun
    if args.encoding == 'cuts':
        proof = solve_device_cover_cuts(groups, record, wall_seconds=args.wall_seconds)
    else:
        proof = solve_exact_device_cover(groups, len(record['recipeOrder']), record['flexibleCarryMs'],
                                        wall_seconds=args.wall_seconds, colocated_caps=record['colocatedCaps'])
    output.parent.mkdir(parents=True, exist_ok=True)
    chosen = proof['groupChoices']
    if chosen is not None:
        proof['ownerWitness'] = {recipe: device for device, index in chosen.items()
                                 for bit, recipe in enumerate(record['recipeOrder'])
                                 if groups[device][index].mask & (1 << bit)}
    result = dict(record, solver=proof, sourceFileSha256=source_hash, certificateFileSha256=file_sha256(args.certificate),
                  implementation=current_version(), preparationSeconds=preparation, totalWallSeconds=monotonic()-begun,
                  wallBudget=args.wall_seconds, encoding=args.encoding,
                  scope='necessary-physical-group-cover-of-fixed-saturated-profile')
    write_json(output, result)
    print(args.profile_index, proof['status'], record['groupCounts'], proof['branches'], proof['wallSeconds'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
