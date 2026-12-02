"""Run or replay the short, memory-limited joint recipe threshold experiment."""
import argparse
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from exact_proof_evidence import git_environment
from exact_joint_changeover_integer import (
    check_integer_changeover_assignment, joint_integer_changeover_threshold,
)


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        'readOperations', 'writeOperations', 'otherOperations', 'readBytes', 'writeBytes', 'otherBytes'
    )]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ('processTime', ctypes.c_longlong), ('jobTime', ctypes.c_longlong),
        ('flags', wintypes.DWORD),
        ('minWorkingSet', ctypes.c_size_t), ('maxWorkingSet', ctypes.c_size_t),
        ('activeProcessLimit', wintypes.DWORD), ('affinity', ctypes.c_size_t),
        ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ('basic', _BasicLimits), ('io', _IoCounters),
        ('processMemoryLimit', ctypes.c_size_t), ('jobMemoryLimit', ctypes.c_size_t),
        ('peakProcessMemory', ctypes.c_size_t), ('peakJobMemory', ctypes.c_size_t),
    ]


class _WindowsMemoryJob:
    info_class = 9
    job_memory_flag = 0x200

    def __init__(self, max_bytes):
        if sys.platform != 'win32':
            raise RuntimeError('No hard memory limiter is configured for this platform')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = wintypes.HANDLE
        pointer = ctypes.c_void_p
        dword = wintypes.DWORD
        kernel.CreateJobObjectW.argtypes = [pointer, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = handle
        kernel.GetCurrentProcess.argtypes = []
        kernel.GetCurrentProcess.restype = handle
        kernel.SetInformationJobObject.argtypes = [handle, ctypes.c_int, pointer, dword]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [handle, handle]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.QueryInformationJobObject.argtypes = [handle, ctypes.c_int, pointer, dword, pointer]
        kernel.QueryInformationJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [handle]
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = self.job_memory_flag
        limits.jobMemoryLimit = max_bytes
        if (not kernel.SetInformationJobObject(job, self.info_class, ctypes.byref(limits), ctypes.sizeof(limits))
                or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
            error = ctypes.get_last_error()
            kernel.CloseHandle(job)
            raise ctypes.WinError(error)
        self.kernel = kernel
        self.handle = job

    def peak_bytes(self):
        limits = _ExtendedLimits()
        if not self.kernel.QueryInformationJobObject(self.handle, self.info_class,
                                                    ctypes.byref(limits), ctypes.sizeof(limits), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return limits.peakJobMemory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='frozen input or input wrapper JSON')
    parser.add_argument('--out', type=Path, required=True, help='local aggregate evidence output')
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--threshold', type=int)
    choice.add_argument('--replay-assignment', type=Path, help='existing evidence with an integer assignment')
    parser.add_argument('--wall-seconds', type=float, default=15)
    parser.add_argument('--period-days', type=int, default=7)
    parser.add_argument('--linearization-level', type=int, choices=(0, 1, 2), default=1)
    parser.add_argument('--core', type=int)
    parser.add_argument('--memory-mib', type=int, default=512)
    args = parser.parse_args()
    if not 1 <= args.memory_mib <= 512:
        parser.error('--memory-mib must be between 1 and 512')
    job = None
    min_host_bytes = int(2.5 * 2**30)
    if args.replay_assignment is None:
        import psutil

        if psutil.virtual_memory().available < min_host_bytes:
            parser.error('host available physical memory is below 2.5 GiB')
        cap = args.memory_mib * 2**20
        try:
            job = _WindowsMemoryJob(cap)
        except (OSError, RuntimeError) as error:
            parser.error(f'cannot start without a hard memory limit: {error}')
        process = psutil.Process()
        if args.core is not None:
            process.cpu_affinity([args.core])
        budget = {'hardJobCommitLimitBytes': cap, 'logicalCoreAffinity': process.cpu_affinity(),
                  'availablePhysicalMemoryAtStartBytes': psutil.virtual_memory().available}

    payload = json.loads(args.input.read_text(encoding='utf-8-sig'))
    data = payload.get('input', payload)
    version = subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True, env=git_environment()
    ).strip()
    args.out.parent.mkdir(parents=True, exist_ok=True)

    def write(record):
        metadata = {
            'codeRevision': version,
            'implementationSha256': sha256((ROOT / 'backend/exact_joint_changeover_integer.py').read_bytes()).hexdigest(),
        }
        text = json.dumps({**record, **metadata}, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
        temporary = args.out.with_suffix(args.out.suffix + '.tmp')
        temporary.write_text(text, encoding='utf-8')
        temporary.replace(args.out)

    if args.replay_assignment:
        previous = json.loads(args.replay_assignment.read_text(encoding='utf-8-sig'))
        certificate = previous['integerAssignment']
        result = check_integer_changeover_assignment(data, certificate)
        write({**result, 'status': 'VERIFIED_RELAXED_ASSIGNMENT',
               'modelSha256': certificate['modelSha256'], 'threshold': certificate['threshold']})
        print(json.dumps(result))
        return 0

    last_progress = {}

    def native_progress(record):
        available = psutil.virtual_memory().available
        if available < min_host_bytes:
            write({**record, **budget, 'status': 'HOST_MEMORY_GUARD', 'hostAvailableBeforeNativeBytes': available})
            raise SystemExit('host available physical memory dropped before native solve')
        last_progress.update(record, hostAvailableBeforeNativeBytes=available)
        write({**last_progress, **budget})

    try:
        result = joint_integer_changeover_threshold(
            data, threshold=args.threshold, period_days=args.period_days, wall_seconds=args.wall_seconds,
            memory_mib=args.memory_mib, linearization_level=args.linearization_level, progress=native_progress,
        )
    except MemoryError:
        write({**last_progress, **budget, 'status': 'MEMORY_ERROR', 'peakJobCommitBytes': job.peak_bytes()})
        return 2
    result.update(budget, peakJobCommitBytes=job.peak_bytes(), workingSetBytes=process.memory_info().rss)
    if last_progress:
        result['hostAvailableBeforeNativeBytes'] = last_progress['hostAvailableBeforeNativeBytes']
    write(result)
    print(json.dumps({key: result[key] for key in (
        'status', 'threshold', 'monthlyChangeoversLowerBound', 'wallSeconds', 'peakJobCommitBytes',
    )}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
