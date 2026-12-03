"""Produce or replay the pure capacity certificate for every original joint CP profile."""

import argparse
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_profile_anchor_certificate import (joint_profile_anchor_certificate, profile_capacity_source,
                                              replay_profile_capacity_evidence)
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
    parser.add_argument('--calendar-propagation', action='store_true',
                        help='propagate whole-operation capacity, appointment windows and carried idle to a fixed point')
    parser.add_argument('--cohort-losses', action='store_true',
                        help='apply regional-only capacity deductions for carried cohorts')
    parser.add_argument('--owner-separation', nargs=4, metavar=('TYPE', 'FIRST', 'SECOND', 'CARRIED'),
                        help='test whether two new recipe segments must use different physical devices')
    parser.add_argument('--owner-chain', nargs=6, metavar=('TYPE', 'FIRST', 'SECOND', 'THIRD', 'FOURTH', 'CARRIED'),
                        help='test whether at least one of two recipe pairs must use different physical devices')
    parser.add_argument('--propagate-owner-mounts', action='store_true',
                        help='propagate the mandatory physical preparation proofs into remaining domains')
    parser.add_argument('--include-domains', action='store_true', help='include the surviving per-operation machine domains')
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
                        or args.grid_prefix or args.calendar_propagation or args.include_domains or args.cohort_losses
                        or args.owner_separation or args.owner_chain or args.propagate_owner_mounts):
        parser.error('Replay uses the recorded regions, threshold and card coverage settings')
    if (args.include_domains or args.cohort_losses or args.owner_separation or args.owner_chain) and not args.calendar_propagation:
        parser.error('Machine domains and regional capacity deductions require calendar propagation')
    if (args.owner_chain or args.propagate_owner_mounts) and not args.owner_separation:
        parser.error('The ordered chain and mount propagation require an independent owner-separation proof')

    payload = read_json(args.input)
    data = payload.get('input', payload)
    source_sha = file_sha256(args.input)
    if args.replay:
        wrapper = read_json(args.replay)
        if wrapper.get('sourceFileSha256', source_sha) != source_sha:
            raise ValueError('Frozen file hash does not match the original evidence')
        evidence = replay_profile_capacity_evidence(data, wrapper.get('certificate', wrapper))
    elif args.calendar_propagation:
        from exact_profile_calendar_pruning import joint_profile_calendar_certificate

        evidence = joint_profile_calendar_certificate(data, threshold=args.threshold,
                                                      regions=[area.split(',') for area in args.region],
                                                      prefix_idle_anchor=args.prefix_idle_anchor,
                                                      include_domains=args.include_domains, cohort_losses=args.cohort_losses,
                                                      owner_separation=args.owner_separation, owner_chain=args.owner_chain,
                                                      propagate_owner_mounts=args.propagate_owner_mounts)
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
                                 implementationSha256=file_sha256(ROOT/profile_capacity_source(evidence))))
    print({key: evidence[key] for key in ('profileCount', 'excludedProfileCount', 'certificateSha256')})
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
