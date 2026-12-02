"""Run or replay the saturated CP device-capacity relaxation."""

import argparse
import os
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_joint_changeover_threshold import _WindowsMemoryJob
from exact_proof_evidence import git_environment
from exact_saturated_shared_capacity import replay_saturated_assignment, saturated_shared_capacity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--out', type=Path, required=True, help='local evidence output outside the repository')
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--threshold', type=int)
    choice.add_argument('--replay-assignment', type=Path)
    parser.add_argument('--region', action='append', help='supply twice with comma-separated CP types')
    parser.add_argument('--card-prep', action='store_true')
    parser.add_argument('--joint-profiles', action='store_true', help='enforce the replayed full type profile tuples')
    parser.add_argument('--anchor-idle', action='store_true', help='charge unavoidable early idle on retained devices')
    parser.add_argument('--build-only', action='store_true')
    parser.add_argument('--wall-seconds', type=float, default=30)
    parser.add_argument('--memory-mib', type=int, default=420)
    parser.add_argument('--core', type=int)
    args = parser.parse_args()
    output = args.out.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error('Dispatch allocation witnesses must be stored outside the repository')
    if args.replay_assignment is None and len(args.region or ()) != 2:
        parser.error('Specify two --region flags for the saturation replay')
    if not 1 <= args.memory_mib <= 420:
        parser.error('--memory-mib must be between 1 and 420')

    payload = read_json(args.input)
    data = payload.get('input', payload)
    output.parent.mkdir(parents=True, exist_ok=True)
    version = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                                      env=git_environment()).strip()
    metadata = {'codeRevision': version, 'sourceFileSha256': file_sha256(args.input),
                'implementationSha256': file_sha256(ROOT/'backend'/'exact_saturated_shared_capacity.py')}

    def save(record):
        if payload.get('inputSha256', record.get('inputSha256')) != record.get('inputSha256'):
            raise ValueError('Frozen input fingerprint differs from the reconstructed source')
        temporary = output.with_name('.' + output.stem + '.tmp' + output.suffix)
        write_json(temporary, record | metadata)
        temporary.replace(output)

    if args.replay_assignment is not None:
        report = read_json(args.replay_assignment)
        replay = replay_saturated_assignment(data, report)
        if replay != report.get('assignmentReplay'):
            raise ValueError('Recorded integer allocation totals do not match the replay')
        save({key: report[key] for key in ('inputSha256', 'modelSha256', 'threshold')} |
             dict(status='VERIFIED_RELAXED_ASSIGNMENT', assignmentReplay=replay))
        print('VERIFIED_RELAXED_ASSIGNMENT')
        return 0

    import psutil

    min_available = int(3.65 * 2**30)
    available = psutil.virtual_memory().available
    if available <= min_available:
        parser.error('Available host physical memory must exceed 3.65 GiB')
    memory_cap = args.memory_mib * 2**20
    memory = _WindowsMemoryJob(memory_cap)
    process = psutil.Process()
    if args.core is not None:
        process.cpu_affinity([args.core])
    budget = {'hardJobCommitLimitBytes': memory_cap, 'availablePhysicalMemoryAtStartBytes': available,
              'logicalCoreAffinity': process.cpu_affinity()}
    os.environ['OPENBLAS_NUM_THREADS'] = '1'
    os.environ['OMP_NUM_THREADS'] = '1'
    last = {}

    def progress(record):
        current = psutil.virtual_memory().available
        last.update(record, hostAvailableBeforeNativeBytes=current)
        if current <= min_available and not args.build_only:
            save(last | budget | dict(status='HOST_MEMORY_GUARD', peakJobCommitBytes=memory.peak_bytes()))
            raise SystemExit('Available host physical memory dropped before native solve')
        save(last | budget)

    try:
        result = saturated_shared_capacity(data, threshold=args.threshold, wall_seconds=args.wall_seconds,
                                           regions=[text.split(',') for text in args.region],
                                           card_prep=args.card_prep, progress=progress, build_only=args.build_only,
                                           use_joint_profiles=args.joint_profiles, use_anchor_idle=args.anchor_idle)
    except MemoryError:
        if last:
            save(last | budget | dict(status='MEMORY_ERROR', peakJobCommitBytes=memory.peak_bytes()))
        return 2
    result.update(budget, peakJobCommitBytes=memory.peak_bytes(), workingSetBytes=process.memory_info().rss)
    if last:
        result['hostAvailableBeforeNativeBytes'] = last['hostAvailableBeforeNativeBytes']
    save(result)
    for key in ('status', 'threshold', 'demandGroups', 'assignmentVariables', 'constraintCount', 'wallSeconds',
                'monthlyChangeoversLowerBound', 'peakJobCommitBytes'):
        if key in result:
            print(f'{key}={result[key]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
