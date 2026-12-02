"""Produce or replay the pure capacity certificate for every original joint CP profile."""

import argparse
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_profile_anchor_certificate import joint_profile_anchor_certificate, replay_joint_profile_anchor_certificate
from exact_proof_evidence import git_environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--region', action='append', help='supply twice with comma-separated CP types')
    parser.add_argument('--threshold', type=int)
    parser.add_argument('--typed-card-cover', action='store_true', help='bound mounting using actual card coverage within each type')
    parser.add_argument('--prefix-idle-anchor', nargs=2, metavar=('TYPE', 'RECIPE'),
                        help='replay a stronger initial-state idle bound for a carried recipe')
    parser.add_argument('--grid-prefix', action='store_true', help='cut at the last strictly monthly source-clock tick')
    parser.add_argument('--replay', type=Path)
    parser.add_argument('--out', type=Path, help='private full evidence outside the repository')
    args = parser.parse_args()
    if args.out:
        args.out = args.out.resolve()
        if args.out == ROOT or ROOT in args.out.parents:
            parser.error('Full profile data must stay outside the repository')
    if args.replay is None and (args.out is None or len(args.region or ()) != 2 or args.threshold is None):
        parser.error('Generating evidence requires --out, --threshold and two --region flags')
    if args.replay and (args.region or args.threshold is not None or args.typed_card_cover or args.prefix_idle_anchor
                        or args.grid_prefix):
        parser.error('Replay uses the recorded regions, threshold and card coverage settings')

    payload = read_json(args.input)
    data = payload.get('input', payload)
    source_sha = file_sha256(args.input)
    if args.replay:
        wrapper = read_json(args.replay)
        if wrapper.get('sourceFileSha256', source_sha) != source_sha:
            raise ValueError('Frozen file hash does not match the original evidence')
        evidence = replay_joint_profile_anchor_certificate(data, wrapper.get('certificate', wrapper))
    else:
        evidence = joint_profile_anchor_certificate(data, threshold=args.threshold,
                                                    regions=[area.split(',') for area in args.region],
                                                    typed_card_cover=args.typed_card_cover,
                                                    prefix_idle_anchor=args.prefix_idle_anchor,
                                                    grid_prefix=args.grid_prefix)
    if payload.get('inputSha256', evidence['inputSha256']) != evidence['inputSha256']:
        raise ValueError('Frozen wrapper fingerprint differs from the reconstructed source')
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        version = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                                          env=git_environment()).strip()
        write_json(args.out, dict(certificate=evidence, sourceFileSha256=source_sha, codeRevision=version,
                                 implementationSha256=file_sha256(ROOT/'backend'/'exact_profile_anchor_certificate.py')))
    print({key: evidence[key] for key in ('profileCount', 'excludedProfileCount', 'certificateSha256')})
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
