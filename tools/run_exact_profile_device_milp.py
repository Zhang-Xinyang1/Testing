"""Build, compare or replay SCIP/CBC for one source-derived saturated CP leaf."""

import argparse
import os
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_joint_changeover_threshold import _WindowsMemoryJob
from exact_profile_device_milp import (
    ENGINES, replay_profile_device_infeasibility, replay_profile_device_witness, solve_profile_device_milp,
)
from exact_proof_evidence import git_environment


MIN_FREE_MIB = 3738  # 3.65 GiB rounded upward to whole MiB.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--selector', type=Path, help='one source-derived fixed joint profile')
    choice.add_argument('--replay-assignment', type=Path)
    choice.add_argument('--replay-infeasibility', type=Path, help='rebuild a floating candidate as an integer CP-SAT matrix')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--engine', choices=ENGINES, default='SCIP')
    parser.add_argument('--region', action='append', help='supply twice with comma-separated CP types')
    parser.add_argument('--wall-seconds', type=float, default=60)
    parser.add_argument('--window-days', type=int, default=0)
    parser.add_argument('--johnson', action='store_true')
    parser.add_argument('--typed-card-cover', action='store_true')
    parser.add_argument('--build-only', action='store_true', help='build and hash the sparse matrix without OR-Tools')
    parser.add_argument('--memory-mib', type=int, default=420)
    parser.add_argument('--min-free-mib', type=int, default=MIN_FREE_MIB)
    parser.add_argument('--core', type=int)
    args = parser.parse_args()
    out = args.out.resolve()
    if any((directory/'.git').exists() for directory in out.parents):
        parser.error('Save source-specific matrices and integer witnesses outside Git worktrees')
    if args.selector and len(args.region or ()) != 2:
        parser.error('Provide two --region flags matching the original profile cover')
    if not args.selector and (args.region or args.window_days or args.johnson or args.typed_card_cover):
        parser.error('A replay uses the original matrix settings')
    if not 1 <= args.memory_mib <= 420 or args.min_free_mib < MIN_FREE_MIB:
        parser.error(f'Choose a hard limit up to 420 MiB and at least {MIN_FREE_MIB} MiB free physical memory')
    payload = read_json(args.input)
    data = payload.get('input', payload)
    source_hash = file_sha256(args.input)
    code = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                                   env=git_environment()).strip()
    versioned = dict(sourceFileSha256=source_hash, codeRevision=code,
                     implementationSha256=file_sha256(ROOT/'backend'/'exact_profile_device_milp.py'))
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
            raise ValueError('MILP witness uses a different frozen input file')
        replay = replay_profile_device_witness(data, report)
        save({key: report[key] for key in ('inputSha256', 'matrixSha256', 'fixedJointProfile', 'engine')} |
             dict(integerWitnessReplay=replay, status='VERIFIED_RELAXED_WITNESS'))
        return 0

    candidate = read_json(args.replay_infeasibility) if args.replay_infeasibility else None
    if candidate and candidate['sourceFileSha256'] != source_hash:
        raise ValueError('The floating report uses a different frozen input file')
    selector = candidate['fixedJointProfile'] if candidate else read_json(args.selector)
    regions = candidate['regions'] if candidate else [text.split(',') for text in args.region]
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
    progress_record = {}

    def progress(record):
        progress_record.update(record)
        if job is not None:
            available = psutil.virtual_memory().available
            progress_record['hostFreeBeforeNativeBytes'] = available
            if available <= minimum:
                save(progress_record | budget | dict(status='UNKNOWN', termination='HOST_MEMORY_GUARD',
                                                      peakJobCommitBytes=job.peak_bytes()))
                raise SystemExit('Available physical memory dropped before native execution')
        save(progress_record | budget)

    try:
        if candidate:
            result = replay_profile_device_infeasibility(data, candidate, wall_seconds=args.wall_seconds,
                                                        build_only=args.build_only, progress=progress)
            result['floatingReportSha256'] = file_sha256(args.replay_infeasibility)
        else:
            result = solve_profile_device_milp(data, threshold=selector['threshold'], regions=regions, selector=selector,
                                               engine=args.engine, window_days=args.window_days, johnson=args.johnson,
                                               typed_card_cover=args.typed_card_cover,
                                               wall_seconds=args.wall_seconds, build_only=args.build_only, progress=progress)
    except MemoryError:
        if job is not None and progress_record:
            save(progress_record | budget | dict(status='UNKNOWN', termination='MEMORY_LIMIT',
                                                 peakJobCommitBytes=job.peak_bytes()))
        return 2
    if job is not None:
        budget['peakJobCommitBytes'] = job.peak_bytes()
        budget['hostFreeBeforeNativeBytes'] = progress_record.get('hostFreeBeforeNativeBytes')
    save(result | budget)
    for key in ('status', 'engine', 'solverVersion', 'variables', 'constraints', 'matrixSha256', 'wallSeconds'):
        if key in result:
            print(f'{key}={result[key]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
