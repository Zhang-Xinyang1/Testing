"""Build, search or replay one saturated CP recipe segment relaxation."""

import argparse
import os
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_joint_changeover_threshold import _WindowsMemoryJob
from exact_profile_recipe_segments import solve_profile_recipe_segments, verify_profile_segment_witness
from exact_proof_evidence import git_environment

# This smaller model uses a separate hard ceiling of 420 MiB.
MIN_FREE_MIB = 3 * 1024


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--selector', type=Path)
    choice.add_argument('--replay-assignment', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--region', action='append', help='provide the two original recipe cover regions')
    parser.add_argument('--wall-seconds', type=float, default=25)
    parser.add_argument('--quantum-ms', type=int, default=1)
    parser.add_argument('--memory-mib', type=int, default=420)
    parser.add_argument('--min-free-mib', type=int, default=MIN_FREE_MIB)
    parser.add_argument('--core', type=int)
    parser.add_argument('--no-johnson', action='store_true')
    parser.add_argument('--skipped-stages', action='store_true', help='also constrain nonconsecutive forced CP stages')
    parser.add_argument('--coupled-work', action='store_true', help='bound aggregate work across novel recipe segments')
    parser.add_argument('--physical-owners', action='store_true',
                        help='select real eligible owners and use unavoidable calendar overlap')
    parser.add_argument('--build-only', action='store_true')
    args = parser.parse_args()
    out = args.out.resolve()
    if any((directory/'.git').exists() for directory in out.parents):
        parser.error('Write the private profile domain outside Git worktrees')
    if args.selector and len(args.region or ()) != 2:
        parser.error('Provide two --region flags matching the original profile cover')
    if args.skipped_stages and args.no_johnson:
        parser.error('Skipped CP stages require the Johnson bounds')
    if args.replay_assignment and (args.region or args.no_johnson or args.physical_owners or args.quantum_ms != 1
                                   or args.skipped_stages or args.coupled_work):
        parser.error('Witness replay uses its recorded model settings')
    if not 1 <= args.memory_mib <= 420 or args.min_free_mib < MIN_FREE_MIB:
        parser.error(f'Choose a hard limit up to 420 MiB and at least {MIN_FREE_MIB} MiB free physical memory')

    payload = read_json(args.input)
    data = payload.get('input', payload)
    source_hash = file_sha256(args.input)
    code = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                                   env=git_environment()).strip()
    versioned = dict(sourceFileSha256=source_hash, codeRevision=code,
                     implementationSha256=file_sha256(ROOT/'backend'/'exact_profile_recipe_segments.py'))
    out.parent.mkdir(parents=True, exist_ok=True)

    def save(record):
        if payload.get('inputSha256', record['inputSha256']) != record['inputSha256']:
            raise ValueError('Frozen input fingerprint differs from the source wrapper')
        temporary = out.with_name('.'+out.stem+'.tmp'+out.suffix)
        write_json(temporary, record | versioned)
        temporary.replace(out)

    if args.replay_assignment:
        report = read_json(args.replay_assignment)
        if report['sourceFileSha256'] != source_hash:
            raise ValueError('The segment witness uses a different frozen input file')
        replay = verify_profile_segment_witness(data, report)
        save({key: report[key] for key in ('inputSha256', 'segmentDomainSha256', 'fixedJointProfile')} |
             dict(segmentWitnessReplay=replay, status='VERIFIED_SEGMENT_RELAXATION_WITNESS'))
        print('VERIFIED_SEGMENT_RELAXATION_WITNESS')
        return 0

    selector = read_json(args.selector)
    regions = [text.split(',') for text in args.region]
    budget = {}
    job = None
    if not args.build_only:
        import psutil

        minimum = args.min_free_mib*2**20
        available = psutil.virtual_memory().available
        if available <= minimum:
            parser.error('Available physical memory is below the requested guard')
        os.environ['OPENBLAS_NUM_THREADS'] = '1'
        os.environ['OMP_NUM_THREADS'] = '1'
        memory_cap = args.memory_mib*2**20
        job = _WindowsMemoryJob(memory_cap)
        process = psutil.Process()
        if args.core is not None:
            process.cpu_affinity([args.core])
        budget = dict(hardJobCommitLimitBytes=memory_cap, hostFreeAtStartBytes=available,
                      logicalCoreAffinity=process.cpu_affinity())
    partial = {}

    def progress(record):
        partial.update(record)
        if job is not None:
            available = psutil.virtual_memory().available
            partial['hostFreeBeforeNativeBytes'] = available
            if available <= minimum:
                save(partial | budget | dict(status='UNKNOWN', termination='HOST_MEMORY_GUARD',
                                               peakJobCommitBytes=job.peak_bytes()))
                raise SystemExit('Available physical memory dropped before native solve')
        save(partial | budget)

    try:
        result = solve_profile_recipe_segments(data, threshold=selector['threshold'], regions=regions, selector=selector,
                                               quantum_ms=args.quantum_ms, johnson=not args.no_johnson,
                                               physical_owners=args.physical_owners, include_skipped_stages=args.skipped_stages,
                                               coupled_work=args.coupled_work, wall_seconds=args.wall_seconds,
                                               build_only=args.build_only, progress=progress)
    except MemoryError:
        if job is not None and partial:
            save(partial | budget | dict(status='UNKNOWN', termination='MEMORY_LIMIT',
                                         peakJobCommitBytes=job.peak_bytes()))
        return 2
    if job is not None:
        budget['peakJobCommitBytes'] = job.peak_bytes()
        budget['hostFreeBeforeNativeBytes'] = partial.get('hostFreeBeforeNativeBytes')
    save(result | budget)
    for key in ('status', 'newSegments', 'carriedSegments', 'johnsonCohorts', 'segmentDomainSha256', 'wallSeconds'):
        if key in result:
            print(f'{key}={result[key]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
