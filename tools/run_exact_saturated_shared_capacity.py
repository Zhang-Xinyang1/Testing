"""Run or replay the saturated CP device-capacity relaxation."""

import argparse
import os
import subprocess
from pathlib import Path

from run_exact_experiment import ROOT, file_sha256, read_json, write_json
from exact_joint_changeover_threshold import _WindowsMemoryJob
from exact_proof_evidence import git_environment
from exact_saturated_shared_capacity import (
    replay_saturated_assignment, saturated_joint_profile_selectors, saturated_shared_capacity,
    verify_saturated_joint_selection,
)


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
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument('--list-joint-profiles', action='store_true', help='save source-derived selectors without native search')
    profile.add_argument('--fix-joint-profile', type=Path, help='one exact selector from the source-derived profile list')
    parser.add_argument('--selector-dir', type=Path, help='optional ordered files for serial single-profile runs')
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
    if args.replay_assignment and (args.list_joint_profiles or args.fix_joint_profile):
        parser.error('Assignment replay uses its recorded profile selector')
    if args.selector_dir and not args.list_joint_profiles:
        parser.error('--selector-dir requires --list-joint-profiles')
    if args.selector_dir:
        args.selector_dir = args.selector_dir.resolve()
        if args.selector_dir == ROOT or ROOT in args.selector_dir.parents:
            parser.error('Full recipe profile selectors must be stored outside the repository')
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
        save({key: report[key] for key in ('inputSha256', 'modelSha256', 'threshold', 'scope', 'fixedJointProfile')
              if key in report} |
             dict(status='VERIFIED_RELAXED_ASSIGNMENT', assignmentReplay=replay))
        print('VERIFIED_RELAXED_ASSIGNMENT')
        return 0

    regions = [text.split(',') for text in args.region]
    if args.list_joint_profiles:
        result = saturated_joint_profile_selectors(data, threshold=args.threshold, regions=regions)
        save(result | {'status': 'VERIFIED_JOINT_PROFILE_SELECTORS'})
        if args.selector_dir:
            args.selector_dir.mkdir(parents=True, exist_ok=True)
            for index, row in enumerate(result['profiles'], 1):
                path = args.selector_dir / f'profile-{index:04d}-{row["profileSha256"][:12]}.json'
                write_json(path, row)
        print(f"jointProfiles={len(result['profiles'])} jointTableSha256={result['jointTableSha256']}")
        return 0
    fixed_profile = read_json(args.fix_joint_profile) if args.fix_joint_profile else None

    import psutil

    min_available = int(3.65 * 2**30)
    available = psutil.virtual_memory().available
    if available <= min_available:
        from scheduler import input_fingerprint

        context = dict(inputSha256=payload.get('inputSha256', input_fingerprint(data)), threshold=args.threshold)
        if fixed_profile is not None:
            context.update(verify_saturated_joint_selection(data, threshold=args.threshold, regions=regions,
                                                            selector=fixed_profile))
        save(context | dict(status='UNKNOWN', termination='HOST_MEMORY_GUARD',
                            availablePhysicalMemoryAtStartBytes=available, hostRequiredBytes=min_available))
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
            save(last | budget | dict(status='UNKNOWN', termination='HOST_MEMORY_GUARD',
                                     peakJobCommitBytes=memory.peak_bytes()))
            raise SystemExit('Available host physical memory dropped before native solve')
        save(last | budget)

    try:
        result = saturated_shared_capacity(data, threshold=args.threshold, wall_seconds=args.wall_seconds,
                                           regions=regions,
                                           card_prep=args.card_prep, progress=progress, build_only=args.build_only,
                                           use_joint_profiles=args.joint_profiles, use_anchor_idle=args.anchor_idle,
                                           fixed_joint_profile=fixed_profile)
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
