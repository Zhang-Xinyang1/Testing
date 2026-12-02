"""Write or replay a two-region type-cover certificate without OR-Tools."""

import argparse
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_weighted_type_cover import pareto_type_cover, replay_type_cover


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--region', action='append', help='supply twice with comma-separated CP types')
    parser.add_argument('--through', type=int)
    parser.add_argument('--capacity-report', type=Path,
                        help='audited capacity JSON containing typeCapacityUpperMs, or a bare type-to-capacity table')
    parser.add_argument('--state-limit', type=int, default=16_384)
    parser.add_argument('--joint-limit', type=int, help='also enumerate all compatible recipe mask tuples up to this limit')
    parser.add_argument('--exact-type-introductions', type=int, help='require a replayed saturated pure type count')
    parser.add_argument('--no-recipe-prep', action='store_true')
    parser.add_argument('--no-card-prep', action='store_true')
    parser.add_argument('--replay', type=Path, help='previous certificate to recompute against the frozen input')
    parser.add_argument('--out', type=Path, help='local full certificate outside the repository')
    parser.add_argument('--redacted-out', type=Path, help='optional aggregate counts only')
    args = parser.parse_args()
    if args.out is None and args.replay is None:
        parser.error('--out is required when constructing evidence')
    if args.out:
        args.out = args.out.resolve()
        if args.out == ROOT or ROOT in args.out.parents:
            parser.error('Full recipe mask evidence must be written outside the repository')
    if args.redacted_out and args.redacted_out.resolve() == args.out:
        parser.error('Aggregate and full outputs require different files')
    payload = read_json(args.input)
    data = payload.get('input', payload)
    capacity_claim = None
    if args.replay:
        if (args.region or args.through is not None or args.capacity_report or args.no_recipe_prep or args.no_card_prep
                or args.joint_limit is not None or args.exact_type_introductions is not None):
            parser.error('A replay uses the recorded regions, capacity and preparation rules')
        source = read_json(args.replay)
        result = source.get('certificate', source)
        replay_type_cover(data, result)
    else:
        if args.through is None or len(args.region or ()) != 2:
            parser.error('Specify --through and two --region flags')
        if args.capacity_report:
            source = read_json(args.capacity_report)
            capacity_claim = source.get('certificate', source)
        capacities = None if capacity_claim is None else capacity_claim.get('typeCapacityUpperMs', capacity_claim)
        result = pareto_type_cover(data, [region.split(',') for region in args.region], through=args.through,
                                   type_capacity_upper_ms=capacities, state_limit=args.state_limit,
                                   recipe_prep=not args.no_recipe_prep, card_prep=not args.no_card_prep,
                                   joint_limit=args.joint_limit, exact_type_introductions=args.exact_type_introductions)
    if payload.get('inputSha256', result['inputSha256']) != result['inputSha256']:
        parser.error('Frozen wrapper input fingerprint differs from the reconstructed input')
    if capacity_claim and capacity_claim.get('inputSha256', result['inputSha256']) != result['inputSha256']:
        parser.error('Capacity evidence refers to a different input')
    if args.out:
        evidence = dict(certificate=result, sourceFileSha256=file_sha256(args.input),
                        implementationSha256=file_sha256(ROOT/'backend'/'exact_weighted_type_cover.py'))
        if args.capacity_report:
            evidence['capacityFileSha256'] = file_sha256(args.capacity_report)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.out, evidence)
    if result['status'] != 'COMPLETE':
        print('INCOMPLETE', result['reason'])
        return 2
    summary = result['counts'].copy()
    if 'jointStatus' in result:
        summary.update(jointStatus=result['jointStatus'], jointProfiles=result.get('jointProfileCount'))
    if args.redacted_out:
        args.redacted_out.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.redacted_out, summary)
    print(summary)
    return 0 if result.get('jointStatus', 'COMPLETE') == 'COMPLETE' else 2


if __name__ == '__main__':
    raise SystemExit(main())
