"""Run and resume one serial rotation of independently audited graph trials."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic

from exact_incumbents import SCHEMA, audit_candidate, consider, load_archived_incumbent, materialize
from run_exact_experiment import ROOT, file_sha256, rank, read_json, reference_summary, work_root


DEFAULT_CASES = ('nine', 'thirteen', 'five', 'single')
CANONICAL_CASES = (*DEFAULT_CASES, 'wip', 'allcp')
TERMINAL = {'promoted', 'no-improvement', 'no-verified-candidate'}
SCHEMA_VERSION = 1


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def _fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                             separators=(',', ':')).encode('utf-8')).hexdigest()


def _write_record(path, value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
    descriptor, temporary_name = tempfile.mkstemp(prefix='.record-', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _outside_git(path):
    path = path.resolve()
    if any((ancestor / '.git').exists() for ancestor in (path, *path.parents)):
        raise ValueError('--out must be outside every Git worktree')
    return path


@contextmanager
def _rotation_lock(path):
    """Prevent two writers to this rotation, with OS release on process exit."""
    with path.open('a+b') as lock:
        if os.fstat(lock.fileno()).st_size == 0:
            lock.write(b'\0')
            lock.flush()
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('Another process owns this rotation') from error
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == 'nt':
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _isolated_environment():
    inherited = {'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE',
                 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES'}
    return {key: value for key, value in os.environ.items() if key.upper() not in inherited}


def _code(fixtures):
    tools = ('exact_rotation.py', 'exact_graph_beam.py', 'exact_incumbents.py', 'run_exact_experiment.py')
    repo_paths = [*sorted((ROOT / 'backend').glob('*.py')), *(ROOT / 'tools' / tool for tool in tools)]
    sources = {path.relative_to(ROOT).as_posix(): file_sha256(path) for path in repo_paths}
    for name in ('cases.py', 'run_acceptance.py', 'witness.py'):
        sources['independent_acceptance/' + name] = file_sha256(fixtures / 'independent_acceptance' / name)
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                                       env=_isolated_environment()).strip()
    return dict(commit=revision, sha256=_fingerprint(sources), sources=sources)


def _source_identity(source):
    _, digest, frozen_sha, options, _, historical = source
    return dict(inputSha256=digest, frozenFileSha256=frozen_sha, optionsSha256=_fingerprint(options),
                referenceScheduleSha256=file_sha256(historical))


def _plan(args):
    cases = tuple(args.case or DEFAULT_CASES)
    if len(set(cases)) != len(cases):
        raise ValueError('Each canonical case can appear only once per cycle')
    inputs = {case: _source_identity(work_root(args.fixtures, case)) for case in cases}
    if len({identity['inputSha256'] for identity in inputs.values()}) != len(cases):
        raise ValueError('The selected cases must have distinct frozen input fingerprints')
    graph = dict(seconds=args.seconds, rounds=args.rounds, width=args.width, placements=args.placements,
                 core=args.core, spreadLate=args.spread_late, preferUpstream=args.prefer_upstream,
                 reduceChangeovers=args.reduce_changeovers, protectClosingSlack=args.protect_closing_slack,
                 minimumReplayMib=args.minimum_replay_mib, memoryWaitSeconds=args.memory_wait_seconds)
    wall = args.wall_seconds if args.wall_seconds is not None else args.seconds + args.memory_wait_seconds + 120
    if not isfinite(wall) or wall <= 0:
        raise ValueError('A finite positive whole-child wall budget is required')
    body = dict(schema=SCHEMA_VERSION, fixtures=str(args.fixtures), archive=str(args.archive), cases=list(cases),
                inputs=inputs, graph=graph, childWallSeconds=wall, cycles=args.cycles)
    return body | {'planSha256': _fingerprint(body)}


def _logical_trials(plan):
    for cycle in range(1, plan['cycles']+1):
        for ordinal, case in enumerate(plan['cases'], 1):
            yield dict(id=f'{cycle:03d}-{ordinal:02d}-{case}', cycle=cycle, ordinal=ordinal, case=case)


def _argv(plan, case, output, hint):
    graph = plan['graph']
    command = [sys.executable, '-u', str(ROOT / 'tools' / 'exact_graph_beam.py'),
               '--fixtures', plan['fixtures'], '--case', case, '--out', str(output), '--hint', str(hint),
               '--seconds', str(graph['seconds']), '--rounds', str(graph['rounds']),
               '--width', str(graph['width']), '--placements', str(graph['placements']),
               '--minimum-replay-mib', str(graph['minimumReplayMib']),
               '--memory-wait-seconds', str(graph['memoryWaitSeconds'])]
    if graph['core'] is not None:
        command.extend(['--core', str(graph['core'])])
    for key, flag in [('spreadLate', '--spread-late'), ('preferUpstream', '--prefer-upstream'),
                      ('reduceChangeovers', '--reduce-changeovers'), ('protectClosingSlack', '--protect-closing-slack')]:
        if graph[key]:
            command.append(flag)
    return command


def _set_phase(path, record, phase, **fields):
    record.update(fields, status=phase, updatedAt=_now())
    _write_record(path, record)


def _previous_attempts(base):
    return sorted(int(path.name.removeprefix('attempt-')) for path in base.glob('attempt-*')
                  if path.is_dir() and path.name.removeprefix('attempt-').isdigit())


def _attempt_dir(base, number):
    return base / f'attempt-{number:04d}'


def _orphan_running(record):
    # Check the unique child destination as well as the executable. This also
    # covers a controller crash between Popen and recording the returned PID.
    import psutil

    path = record.get('runOut')
    if not path:
        return False
    worker = os.path.normcase(str(ROOT / 'tools' / 'exact_graph_beam.py'))
    out = os.path.normcase(path)
    for process in psutil.process_iter(['cmdline']):
        try:
            argv = process.info['cmdline'] or []
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if '--out' not in argv or not any(os.path.normcase(token) == worker for token in argv):
            continue
        index = argv.index('--out') + 1
        if index < len(argv) and os.path.normcase(argv[index]) == out:
            return True
    return False


def _terminate(child):
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)


def _run_child(path, record):
    opened = monotonic()
    destination = path.parent / 'graph.log'
    with destination.open('xb') as log:
        with subprocess.Popen(record['argv'], cwd=ROOT, env=_isolated_environment(), stdout=log,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as child:
            try:
                _set_phase(path, record, 'running', childPid=child.pid)
                deadline = opened + record['budget']['childWallSeconds']
                while child.poll() is None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(record['argv'], record['budget']['childWallSeconds'])
                    try:
                        child.wait(timeout=min(remaining, 10))
                    except subprocess.TimeoutExpired:
                        continue
                return child.returncode, monotonic() - opened
            except BaseException:
                _terminate(child)
                raise


def _candidate_files(record):
    case = Path(record['runOut']) / record['trial']['case']
    return (case / 'warm' / 'metrics.json', case / 'warm' / 'schedule.json.gz',
            case / 'graph-summary.json', case / 'calendar-replays.jsonl')


def _verify_and_promote(plan, path, record):
    case = record['trial']['case']
    fixtures, archive = Path(plan['fixtures']), Path(plan['archive'])
    metrics_path, schedule, graph_path, _ = _candidate_files(record)
    if not all(artifact.is_file() for artifact in (metrics_path, schedule, graph_path)):
        raise ValueError('Graph trial did not produce a complete schedule and provenance record')
    if _code(fixtures)['sha256'] != record['code']['sha256']:
        raise ValueError('Source code changed since this attempt was pinned')
    source = work_root(fixtures, case)
    if _source_identity(source) != record['input']:
        raise ValueError('Frozen input or reference changed since this attempt was pinned')
    data, digest, frozen_sha, _, historical_metric, historical = source
    metrics, graph = read_json(metrics_path), read_json(graph_path)
    expected_hint = record['hint']['sha256']
    if (metrics.get('case') != case or not metrics.get('solverReturnedFeasible')
            or metrics['reference']['inputSha256'] != digest or graph['inputSha256'] != digest
            or metrics['sourceScheduleSha256'] != expected_hint or graph['sourceScheduleSha256'] != expected_hint
            or metrics['probeSha256'] != record['code']['sources']['tools/exact_graph_beam.py']
            or graph['probeSha256'] != metrics['probeSha256']):
        raise ValueError('Child provenance differs from the pinned attempt')
    if file_sha256(Path(record['hint']['snapshot'])) != expected_hint:
        raise ValueError('Pinned hint artifact changed')
    reference = reference_summary(fixtures, case, data, digest, frozen_sha, historical_metric, historical)
    source_meta = dict(run=record['trial']['id'], attempt=record['attempt'], kind='solver',
                       temperature='warm', mode=metrics['mode'], version=metrics.get('version'),
                       budgetKind='extended', budgetSeconds=metrics['budgetSeconds'],
                       wallSeconds=metrics['wallSeconds'], withinBudget=metrics['withinBudget'],
                       optimalInEntireModel=False, newScheduleVersusHint=metrics.get('newScheduleVersusHint'),
                       sourceMetricsSha256=file_sha256(metrics_path), rotationCodeSha256=record['code']['sha256'],
                       inputSha256=digest, claimedScore=metrics['audit']['score'], expectedSha256=metrics['scheduleSha256'])
    independently = audit_candidate(fixtures, data, digest, reference, schedule, source_meta)
    if independently['hardViolations']:
        raise ValueError('Candidate failed the independent frozen acceptance checks')
    independently['meetsReference'] = rank(independently['score']) >= rank(reference['score'])
    audit_path = path.parent / 'independent-audit.json'
    if audit_path.is_file():
        if _fingerprint(read_json(audit_path)) != _fingerprint(independently):
            raise ValueError('Recovered independent audit differs from the durable audit')
    else:
        _write_record(audit_path, independently)
    _set_phase(path, record, 'verified', candidateScore=independently['score'],
               candidateSha256=independently['scheduleSha256'])
    _, _, before = load_archived_incumbent(archive, digest, case)
    installed = False
    if independently['meetsReference'] and rank(independently['score']) > rank(before['score']):
        with closing(sqlite3.connect(archive / 'incumbents.sqlite3', timeout=30)) as database:
            database.executescript(SCHEMA)
            installed = consider(database, archive, case, schedule, independently)
    _, _, after = load_archived_incumbent(archive, digest, case)
    _set_phase(path, record, 'promoted' if installed else 'no-improvement',
               finishedAt=_now(), archiveBestBefore=before['score'], archiveBestAfter=after['score'],
               archiveBestSha256=after['scheduleSha256'])


def _finish_child(plan, path, record, status, elapsed):
    _set_phase(path, record, 'child-finished', exitCode=status, childWallSeconds=elapsed)
    if status == 0:
        _verify_and_promote(plan, path, record)
        return
    _, _, graph, replays = _candidate_files(record)
    if status == 2 and graph.is_file():
        if replays.is_file() and replays.stat().st_size:
            _set_phase(path, record, 'no-verified-candidate', finishedAt=_now())
        else:
            _set_phase(path, record, 'replay-deferred', finishedAt=_now())
        return
    raise ValueError(f'Graph worker exited with code {status}')


def _fresh_attempt(plan, out, trial, base, number):
    directory = _attempt_dir(base, number)
    directory.mkdir(parents=True, exist_ok=False)
    path = directory / 'attempt.json'
    case = trial['case']
    record = dict(schema=SCHEMA_VERSION, planSha256=plan['planSha256'], trial=trial, attempt=number,
                  createdAt=_now(), runOut=str(directory / 'run'), input=plan['inputs'][case],
                  budget=dict(graphSeconds=plan['graph']['seconds'], childWallSeconds=plan['childWallSeconds']))
    _set_phase(path, record, 'preparing')
    try:
        fixtures, archive = Path(plan['fixtures']), Path(plan['archive'])
        artifact, label, archived = load_archived_incumbent(archive, record['input']['inputSha256'], case)
        digest = archived['scheduleSha256']
        snapshot = out / 'hints' / (digest + '.schedule.json.gz')
        materialize(artifact, snapshot, digest)
        _set_phase(path, record, 'planned', code=_code(fixtures),
                   hint=dict(sha256=digest, score=archived['score'], originCase=label,
                             original=str(artifact), snapshot=str(snapshot)),
                   argv=_argv(plan, case, record['runOut'], snapshot), startedAt=_now())
        status, elapsed = _run_child(path, record)
        _finish_child(plan, path, record, status, elapsed)
    except KeyboardInterrupt:
        _set_phase(path, record, 'interrupted', finishedAt=_now(), reason='Controller interrupted')
        raise
    except subprocess.TimeoutExpired:
        _set_phase(path, record, 'timed-out', finishedAt=_now(), reason='Child wall budget exceeded')
    except Exception as error:
        _set_phase(path, record, 'failed', finishedAt=_now(), reason=f'{type(error).__name__}: {error}')
    return record


def _resume(plan, path, record):
    status = record['status']
    if status in TERMINAL:
        return True
    if _orphan_running(record):
        raise ValueError('A previous graph worker for this rotation is still running')
    if status in {'planned', 'running', 'child-finished', 'verified', 'interrupted'}:
        metrics, schedule, graph, _ = _candidate_files(record)
        if all(artifact.is_file() for artifact in (metrics, schedule, graph)):
            try:
                _verify_and_promote(plan, path, record)
                return True
            except Exception as error:
                _set_phase(path, record, 'failed', finishedAt=_now(),
                           reason=f'Could not recover completed child: {type(error).__name__}: {error}')
                return False
    if status in {'preparing', 'planned', 'running', 'child-finished', 'verified'}:
        _set_phase(path, record, 'interrupted', finishedAt=_now(), reason='No complete child on restart')
    return False


def _execute(plan, out):
    outcomes = []
    plan_path = out / 'rotation.json'
    if plan_path.is_file():
        if read_json(plan_path)['planSha256'] != plan['planSha256']:
            raise ValueError('This rotation was created with different sources or configuration; use a new --out')
    else:
        _write_record(plan_path, plan | {'createdAt': _now()})
    trials = list(_logical_trials(plan))
    # Refuse to start any new worker while a later attempt from a stopped
    # controller is still live, even if an earlier failed item will be retried.
    for trial in trials:
        base = out / trial['id']
        for number in _previous_attempts(base):
            saved = _attempt_dir(base, number) / 'attempt.json'
            if saved.is_file():
                prior = read_json(saved)
                if prior['status'] not in TERMINAL and _orphan_running(prior):
                    raise ValueError(f'Worker for {trial["id"]} is still running; resume after it exits')

    for trial in trials:
        base = out / trial['id']
        numbers = _previous_attempts(base)
        previous = numbers[-1] if numbers else 0
        saved = _attempt_dir(base, previous) / 'attempt.json'
        if previous and saved.is_file():
            old = read_json(saved)
            if old['planSha256'] != plan['planSha256'] or old['trial'] != trial or old['attempt'] != previous:
                raise ValueError('A previous attempt has different rotation provenance')
            if _resume(plan, saved, old):
                outcomes.append(old['status'])
                print(trial['id'], old['status'], '(resume)', flush=True)
                continue
        current = _fresh_attempt(plan, out, trial, base, previous+1)
        outcomes.append(current['status'])
        print(trial['id'], current['status'], current.get('candidateScore', ''), flush=True)
    return int(any(status not in TERMINAL for status in outcomes))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', required=True, type=Path)
    parser.add_argument('--archive', type=Path, help='default: <fixtures>/exact-scheduling/incumbents')
    parser.add_argument('--out', required=True, type=Path, help='rotation directory outside every Git worktree')
    parser.add_argument('--case', action='append', choices=CANONICAL_CASES, help='repeat in desired order')
    parser.add_argument('--cycles', type=int, default=1, help='number of complete rotations')
    parser.add_argument('--seconds', type=float, default=120, help='graph search seconds per trial')
    parser.add_argument('--wall-seconds', type=float, help='hard whole-child seconds per trial')
    parser.add_argument('--rounds', type=int, default=5, help='graph search rounds per trial')
    parser.add_argument('--width', type=int, default=6)
    parser.add_argument('--placements', type=int, default=260)
    parser.add_argument('--core', type=int)
    parser.add_argument('--spread-late', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--prefer-upstream', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--reduce-changeovers', action='store_true')
    parser.add_argument('--protect-closing-slack', action='store_true')
    parser.add_argument('--minimum-replay-mib', type=float, default=700)
    parser.add_argument('--memory-wait-seconds', type=float, default=90)
    parser.add_argument('--dry-run', action='store_true', help='verify current sources and print commands without writing')
    args = parser.parse_args(argv)
    if (min(args.cycles, args.rounds, args.width, args.placements) < 1 or (args.core is not None and args.core < 0)
            or not isfinite(args.seconds) or args.seconds <= 0
            or any(not isfinite(x) or x < 0 for x in (args.minimum_replay_mib, args.memory_wait_seconds))):
        parser.error('Positive trial budgets and nonnegative core and memory limits are required')
    try:
        args.fixtures = args.fixtures.resolve(strict=True)
        args.archive = (args.archive or args.fixtures / 'exact-scheduling' / 'incumbents').resolve(strict=True)
        if args.archive == ROOT or ROOT in args.archive.parents:
            raise ValueError('--archive must be outside this worktree')
        out = _outside_git(args.out)
        plan = _plan(args)
        if args.dry_run:
            code = _code(args.fixtures)
            for trial in _logical_trials(plan):
                case = trial['case']
                hint, label, archived = load_archived_incumbent(args.archive, plan['inputs'][case]['inputSha256'], case)
                destination = _attempt_dir(out / trial['id'], 1) / 'run'
                print(json.dumps(dict(trial=trial, input=plan['inputs'][case], codeSha256=code['sha256'],
                                      previewHintSha256=archived['scheduleSha256'], originCase=label,
                                      argv=_argv(plan, case, destination, hint)), ensure_ascii=False))
            return 0
        out.mkdir(parents=True, exist_ok=True)
        with _rotation_lock(out / '.rotation.lock'):
            return _execute(plan, out)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as error:
        print(f'exact rotation: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
