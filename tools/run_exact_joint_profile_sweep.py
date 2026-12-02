"""Run a guarded serial device-capacity screen for each complete joint profile."""

import argparse
import json
from math import isfinite
from pathlib import Path
import subprocess
import sys
from time import sleep

import psutil

from exact_proof_queue import ROOT, atomic_json, digest
from run_exact_experiment import read_json

from exact_joint_profile_identity import require_joint_profile


def profile_order(profiles, capacity):
    if capacity is None:
        return sorted(profiles)
    recipe_order = next(iter(profiles.values()))['recipeOrder']
    by_mask = {tuple(row['masks'][recipe] for recipe in recipe_order): row['regionLoadMs']
               for row in capacity['profiles']}
    ceilings = capacity['regionalUpperMs']

    def priority(node):
        row = profiles[node]
        if (loads := by_mask.get(tuple(row['typeMasks']))) is None:
            return (0, 0, 0, node)
        slack = [limit - load for limit, load in zip(ceilings, loads, strict=True)]
        return (1, min(slack), sum(slack), node)

    return sorted(profiles, key=priority)


def _infeasible_candidate(result, profile):
    return (result.get('status') in ('INFEASIBLE', 'INFEASIBLE_NECESSARY_PROFILE', 'STATIC_NECESSITY_CONTRADICTION')
            and result.get('profileExcluded') is True
            and result.get('inputSha256') == profile['inputSha256']
            and result.get('threshold') == profile['threshold']
            and result.get('fixedJointProfile') == profile)


def review_capacity_certificate(path, frozen, cover, profiles):
    from exact_profile_anchor_certificate import EXCLUDED, replay_profile_capacity_evidence

    payload = read_json(frozen)
    document = read_json(path)
    if document['sourceFileSha256'] != digest(frozen):
        raise ValueError('The capacity evidence uses a different frozen input file')
    replay = replay_profile_capacity_evidence(payload.get('input', payload), document['certificate'])
    if (replay['regions'] != cover['regions'] or replay['threshold'] != cover['through']
            or replay['inputSha256'] != cover['inputSha256']):
        raise ValueError('The capacity evidence uses different regions, a different input or a different threshold')
    index = {row['profileSha256']: row for row in replay['profiles']}
    if len(index) != len(profiles) or set(index) != {row['profileSha256'] for row in profiles.values()}:
        raise ValueError('Capacity evidence does not cover the same complete joint table')
    closed = {}
    for node, profile in profiles.items():
        row = index[profile['profileSha256']]
        if row['fixedJointProfile'] != profile:
            raise ValueError('The capacity evidence changed the mapping of one joint profile')
        if row['outcome'] == EXCLUDED:
            closed[node] = dict(profileSha256=profile['profileSha256'], evidenceSha256=row['evidenceSha256'],
                                regions=row.get('regions', ()), reason=row.get('reason'))
    return closed


def run(args):
    manifest = read_json(args.queue / 'joint-profile-manifest.json')
    cover = read_json(args.queue / 'joint-profile-replay.json')
    frozen = Path(manifest['input']['path'])
    if digest(frozen) != manifest['input']['sha256']:
        raise ValueError('The archived scheduling input changed')
    files = {node: args.queue / path for node, path in manifest['files'].items()}
    profiles = {node: read_json(path) for node, path in files.items()}
    masks = {tuple(require_joint_profile(cover, record)) for record in profiles.values()}
    if len(masks) != len(profiles) or masks != {tuple(row) for row in cover['jointTypeMasks']}:
        raise ValueError('The selectors do not cover the complete joint table exactly once')
    capacity = read_json(args.priority) if args.priority else None
    if capacity and (capacity['inputSha256'] != cover['inputSha256'] or capacity['strictScoreBudget'] != cover['through']):
        raise ValueError('Priority data does not describe this input and threshold')
    closed = review_capacity_certificate(args.anchor_certificate, frozen, cover, profiles) if args.anchor_certificate else {}
    order = [node for node in profile_order(profiles, capacity) if node not in closed]
    args.out.mkdir(parents=True, exist_ok=True)
    ledger_path = args.out / 'sweep.json'
    segment_quantum = args.physical_segments_quantum_ms
    model_source = 'exact_profile_recipe_segments.py' if segment_quantum else 'exact_saturated_shared_capacity.py'
    settings = dict(manifestSha256=digest(args.queue / 'joint-profile-manifest.json'), threshold=cover['through'],
                    inputSha256=cover['inputSha256'], seconds=args.seconds, regions=cover['regions'],
                    sweepVersionSha256=digest(Path(__file__)),
                    modelSourceSha256=digest(ROOT / 'backend' / model_source),
                    anchorCertificateSha256=digest(args.anchor_certificate) if args.anchor_certificate else None,
                    prioritySha256=digest(args.priority) if args.priority else None)
    if segment_quantum:
        settings['physicalSegmentsQuantumMs'] = segment_quantum
        settings['strengthenedSegments'] = args.strengthened_segments
    ledger = read_json(ledger_path) if ledger_path.is_file() else dict(settings=settings, order=order, attempts={},
                                                                      closedByCapacityCertificate=closed)
    if ledger['settings'] != settings or ledger['order'] != order:
        raise ValueError('Use a new sweep directory for a different source, profile order or budget')
    atomic_json(ledger_path, ledger)
    if args.review_only:
        return dict(profileCount=len(profiles), closedByCapacityCertificate=len(closed), pending=len(order))

    count = 0
    for node in order:
        if node in ledger['attempts']:
            continue
        if args.limit and count == args.limit:
            break
        while psutil.virtual_memory().available < args.min_free_mib * 2**20:
            sleep(4)
        profile = profiles[node]
        row_hash = profile['profileSha256']
        output, log = (args.out / f'{row_hash}.{suffix}' for suffix in ('json', 'log'))
        options = ['--out', str(output), '--wall-seconds', str(args.seconds), '--memory-mib', str(args.memory_mib)]
        if segment_quantum:
            runner = 'run_exact_profile_recipe_segments.py'
            options.extend(('--selector', str(files[node]), '--quantum-ms', str(segment_quantum),
                            '--min-free-mib', str(args.min_free_mib), '--physical-owners'))
            if args.strengthened_segments:
                options.extend(('--skipped-stages', '--coupled-work'))
        else:
            runner = 'run_exact_saturated_shared_capacity.py'
            options.extend(('--threshold', str(cover['through']), '--joint-profiles', '--card-prep',
                            '--anchor-idle', '--fix-joint-profile', str(files[node])))
        command = [sys.executable, '-B', str(ROOT / 'tools' / runner), str(frozen), *options]
        for region in cover['regions']:
            command.extend(('--region', ','.join(region)))
        if args.core is not None:
            command.extend(('--core', str(args.core)))
        with log.open('wb') as stream:
            code = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, check=False).returncode
        result = read_json(output) if output.is_file() else {}
        status = ('infeasible-awaiting-independent-replay' if code == 0 and _infeasible_candidate(result, profile)
                  else 'open')
        ledger['attempts'][node] = dict(profileSha256=row_hash, status=status, returnCode=code,
                                       solverStatus=result.get('status'), resultSha256=digest(output) if result else None,
                                       evidence=output.name if result else None, log=log.name)
        atomic_json(ledger_path, ledger)
        count += 1
        print(node, result.get('status'), status, flush=True)
    return dict(profileCount=len(profiles), closedByCapacityCertificate=len(closed), attempted=len(ledger['attempts']),
                pending=len(order) - len(ledger['attempts']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--priority', type=Path, help='optional local regional-load estimates used only to order search')
    parser.add_argument('--anchor-certificate', type=Path, help='solver-free original-capacity evidence to replay first')
    parser.add_argument('--review-only', action='store_true', help='write the complete capacity review without native search')
    parser.add_argument('--seconds', type=float, default=12)
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--memory-mib', type=int, default=420)
    parser.add_argument('--min-free-mib', type=int, default=3968)
    parser.add_argument('--core', type=int)
    parser.add_argument('--physical-segments-quantum-ms', type=int,
                        help='screen each profile using physical recipe segments on the given relaxed time grid')
    parser.add_argument('--strengthened-segments', action='store_true',
                        help='include skipped CP stages and shared recipe workload in each physical segment screen')
    args = parser.parse_args()
    if not isfinite(args.seconds) or args.seconds <= 0 or not 1 <= args.memory_mib <= 420:
        parser.error('Choose a positive budget and a hard memory cap up to 420 MiB')
    if args.physical_segments_quantum_ms is not None and args.physical_segments_quantum_ms <= 0:
        parser.error('Physical segment screening requires a positive quantum')
    if args.strengthened_segments and args.physical_segments_quantum_ms is None:
        parser.error('The additional cuts require a physical segment screen')
    if args.limit < 0 or args.min_free_mib < 3800:
        parser.error('Choose a nonnegative limit and at least 3800 MiB available physical memory')
    args.out = args.out.resolve()
    args.queue = args.queue.resolve(strict=True)
    if any((directory / '.git').exists() for directory in (args.out, *args.out.parents)):
        parser.error('Write evidence outside Git worktrees')
    print(json.dumps(run(args)))


if __name__ == '__main__':
    main()
