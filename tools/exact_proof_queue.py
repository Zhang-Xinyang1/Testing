"""Persist complementary CP-SAT proof leaves and their reproducible attempts."""

import argparse
from contextlib import closing
import gzip
from hashlib import file_digest
from importlib.metadata import version
import json
from math import isfinite
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from time import sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from exact_partition import IDENTITY_FREE_BRANCHES, MONTHLY_BRANCHES, TYPE_BRANCH, validate_decision


OBJECTIVES = ('completedWafers', 'monthlyChangeovers', 'wholeChangeovers', 'lastLot', 'occupiedThrough')


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def source_identity():
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    sources = sorted((*ROOT.glob('backend/*.py'), ROOT / 'tools/exact_schedule.py',
                      ROOT / 'tools/exact_prefix.py', Path(__file__).resolve()))
    return {'revision': revision, 'python': sys.version, 'ortools': version('ortools'),
            'sourceSha256': {path.relative_to(ROOT).as_posix(): digest(path) for path in sources}}


def identity(path):
    return {'path': str(path.resolve()), 'sha256': digest(path)} if path is not None else None


def atomic_json(path, value):
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    pending.replace(path)


def decode(row):
    return json.loads(row) if row is not None else None


def show(db):
    stored = {node: (decode(path), decode(decision)) for node, path, decision
              in db.execute('SELECT id, path, split FROM nodes')}
    pending, covered = [('root', [])], set()
    while pending:
        node, expected = pending.pop()
        if node not in stored or stored[node][0] != expected:
            raise ValueError('Proof queue does not contain both complementary paths')
        covered.add(node)
        decision = stored[node][1]
        if decision is not None:
            validate_decision(decision)
            for positive in (False, True):
                pending.append((f'{node}/{int(positive)}', [*expected, {'decision': decision, 'positive': positive}]))
    if covered != stored.keys():
        raise ValueError('Proof queue contains orphaned nodes')
    leaves = [dict(node=node, path=decode(path), outcome=outcome, attempts=attempts)
              for node, path, outcome, attempts in db.execute('''
                  SELECT n.id, n.path, n.outcome, count(a.id) FROM nodes n
                  LEFT JOIN attempts a ON a.node = n.id WHERE n.split IS NULL
                  GROUP BY n.id ORDER BY n.id''')]
    if not leaves:
        raise ValueError('Proof queue has no leaves')
    settings = decode(db.execute('SELECT value FROM settings').fetchone()[0])
    if any(leaf['outcome'] == 'verified-witness' for leaf in leaves):
        outcome = 'witness-awaits-independent-review'
    elif any(leaf['outcome'] == 'prefix-witness' for leaf in leaves):
        outcome = 'prefix-witness-awaits-full-replay-and-independent-review'
    elif all(leaf['outcome'] == 'model-infeasible' for leaf in leaves):
        outcome = 'modeled-domain-infeasible-awaits-coverage-and-independent-review'
    else:
        outcome = 'open'
    return dict(outcome=outcome, objective=settings['objective'], allMonthly=settings['allMonthly'],
                monthlyChangeoverCap=settings.get('monthlyChangeoverCap'),
                modelDomain=settings.get('modelDomain', 'full'), leaves=leaves)


def initialize(db, settings):
    db.executescript('''
        CREATE TABLE settings(value TEXT NOT NULL);
        CREATE TABLE nodes(id TEXT PRIMARY KEY, path TEXT NOT NULL, split TEXT, outcome TEXT);
        CREATE TABLE attempts(id TEXT PRIMARY KEY, node TEXT NOT NULL REFERENCES nodes(id), detail TEXT NOT NULL);
    ''')
    with db:
        db.execute('INSERT INTO settings VALUES (?)', (json.dumps(settings),))
        db.execute("INSERT INTO nodes(id, path) VALUES ('root', '[]')")


def split(db, node, decision):
    validate_decision(decision)
    with db:
        db.execute('BEGIN IMMEDIATE')
        settings = decode(db.execute('SELECT value FROM settings').fetchone()[0])
        if decision['kind'] == TYPE_BRANCH and not settings.get('monthlyTypeCoverRegions'):
            raise ValueError('A recipe-type branch requires a full monthly type-cover queue')
        if (settings.get('lotSymmetry') or settings.get('releaseOrderSymmetry')) and decision['kind'] not in IDENTITY_FREE_BRANCHES:
            raise ValueError('A lot symmetry root cannot be split by a Lot identity; start a separate queue')
        if settings.get('modelDomain') == 'prefix' and decision['kind'] not in MONTHLY_BRANCHES:
            raise ValueError('A month-prefix queue may only split by monthly delivery decisions')
        row = db.execute('SELECT path, split, outcome FROM nodes WHERE id = ?', (node,)).fetchone()
        if row is None or row[1] is not None or row[2] is not None:
            raise ValueError('Only a pending leaf can be split')
        path = decode(row[0])
        if any(branch['decision'] == decision for branch in path):
            raise ValueError('This decision already appears on the selected path')
        db.execute('UPDATE nodes SET split = ? WHERE id = ?', (json.dumps(decision), node))
        db.executemany('INSERT INTO nodes(id, path) VALUES (?, ?)', [
            (f'{node}/{int(positive)}', json.dumps([*path, {'decision': decision, 'positive': positive}]))
            for positive in (False, True)
        ])


def _stop_family(native):
    import psutil

    try:
        process = psutil.Process(native.pid)
        family = [*process.children(recursive=True), process]
        for member in family:
            try:
                member.kill()
            except psutil.NoSuchProcess:
                pass
    except psutil.NoSuchProcess:
        pass
    native.wait(timeout=15)


def _run_guarded(command, log, limit_bytes):
    import psutil

    with log.open('wb') as handle, subprocess.Popen(command, cwd=ROOT, stdout=handle,
                                                   stderr=subprocess.STDOUT) as native:
        peak = 0
        stopped = False
        try:
            while native.poll() is None:
                try:
                    process = psutil.Process(native.pid)
                    memory = 0
                    for member in [process, *process.children(recursive=True)]:
                        try:
                            counters = member.memory_info()
                            memory += getattr(counters, 'private', counters.rss)
                        except psutil.NoSuchProcess:
                            continue
                    peak = max(peak, memory)
                    if memory >= limit_bytes:
                        stopped = True
                        _stop_family(native)
                        break
                except psutil.NoSuchProcess:
                    break
                sleep(0.25)
        finally:
            if native.poll() is None:
                _stop_family(native)
    return native.returncode, peak, stopped


def classify(result, path, settings):
    if (result.get('proofPartition') != path
            or result.get('modelTimeQuantumUs') != settings['timeQuantumUs']
            or result.get('cpEncoding', 'explicit') != settings.get('cpEncoding', 'explicit')
            or result.get('bakeEncoding', 'explicit') != settings.get('bakeEncoding', 'explicit')
            or bool(result.get('cardDominance')) != settings.get('compactCards', False)
            or result.get('lotSymmetry', False) != settings.get('lotSymmetry', False)
            or result.get('releaseOrderSymmetry', False) != settings.get('releaseOrderSymmetry', False)
            or result.get('lazyPhysicalArcs', False) != settings.get('lazyPhysicalArcs', False)
            or result.get('lazyLinkRoundBudget') != settings.get('lazyLinkSeconds')):
        return None
    if settings.get('modelDomain') == 'prefix':
        stage = result.get('stage', {})
        if (result.get('boundScope') != 'extendible-production-prefix-with-accepted-calendars'
                or stage.get('objective') != settings['objective'] or type(result.get('strictTarget')) is not int
                or (result.get('timing', {}).get('monthlyWindows') is not None)
                != settings.get('prefixMonthlyWindows', False)):
            return None
        if stage.get('status') == 'INFEASIBLE' and result.get('prefix') is None:
            return 'model-infeasible'
        if stage.get('status') in ('FEASIBLE', 'OPTIMAL') and result.get('prefix') is not None:
            return 'prefix-witness'
        return None
    if result.get('mode') != 'full' or result.get('allMonthly') != settings['allMonthly']:
        return None
    cap = settings.get('monthlyChangeoverCap')
    if result.get('monthlyChangeoverCap') != cap:
        return None
    if result.get('monthlyTypeCoverRegions', []) != settings.get('monthlyTypeCoverRegions', []):
        return None
    if result.get('monthlyTypeCardCapacity', False) != settings.get('monthlyTypeCardCapacity', False):
        return None
    if result.get('monthlyTypePrefixIdle') != settings.get('monthlyTypePrefixIdle'):
        return None
    if result.get('monthlyTypeGridPrefix', False) != settings.get('monthlyTypeGridPrefix', False):
        return None
    if result.get('monthlyTypeCalendarPropagation', False) != settings.get('monthlyTypeCalendarPropagation', False):
        return None
    if result.get('monthlyTypeOwnerSeparation') != settings.get('monthlyTypeOwnerSeparation'):
        return None
    if result.get('monthlyTypeOwnerChain') != settings.get('monthlyTypeOwnerChain'):
        return None
    if result.get('monthlyTypePropagateOwnerMounts', False) != settings.get('monthlyTypePropagateOwnerMounts', False):
        return None
    if result.get('profileOwnerHints', False) != bool(settings.get('profile-owner-hints')):
        return None
    challenge = result.get('strictImprovement')
    expected = 'monthlyChangeovers' if cap is not None else settings['objective'] or 'completedWafers'
    if settings['objective'] and (not challenge or challenge.get('objective') != expected):
        return None
    relevant = next((stage for stage in result.get('stages', ()) if stage['objective'] == expected), None)
    if relevant is None:
        return None
    if relevant['status'] == 'INFEASIBLE' and result.get('schedule') is None:
        return 'model-infeasible'
    audit = result.get('productionAudit', {})
    if (relevant['status'] in ('OPTIMAL', 'FEASIBLE') and result.get('schedule')
            and audit.get('hardViolations') == [] and audit.get('completedWafers') == result['rank'][0]):
        return 'verified-witness'
    return None


def _proof_command(settings, predicates, result_path, events, wall_seconds):
    prefix = settings.get('modelDomain') == 'prefix'
    tool = 'exact_prefix.py' if prefix else 'exact_schedule.py'
    command = [sys.executable, '-B', str(ROOT / 'tools' / tool), settings['input']['path'],
               '--out', str(result_path), '--wall-seconds', str(wall_seconds),
               '--time-quantum-us', str(settings['timeQuantumUs']), '--proof-partition', str(predicates),
               '--cp-encoding', settings.get('cpEncoding', 'explicit'),
               '--bake-encoding', settings.get('bakeEncoding', 'explicit'), '--progress-jsonl', str(events)]
    for item in ('options', 'hint', 'profile-owner-hints'):
        if settings.get(item):
            command.extend(('--' + item, settings[item]['path']))
    if prefix:
        reference = settings.get('strict-reference') or settings['hint']
        command.extend(('--strict-reference', reference['path'], '--objective', settings['objective']))
        if settings.get('prefixMonthlyWindows'):
            command.append('--monthly-windows')
        if settings.get('prefixCompletionSeconds') is not None:
            command.extend(('--complete-out', str(result_path.parent / 'complete.json.gz'),
                            '--completion-seconds', str(settings['prefixCompletionSeconds'])))
    else:
        command.extend(('--mode', 'full', '--workers', '1', '--capacity-cuts', settings['capacityCuts'],
                        '--record-model-digest', '--solver-presolve', settings.get('solverPresolve', 'auto')))
        if settings.get('strict-reference'):
            command.extend(('--strict-reference', settings['strict-reference']['path']))
        if settings['objective']:
            command.extend(('--strict-improve', settings['objective']))
        if settings['allMonthly']:
            command.append('--all-monthly')
        if settings.get('monthlyChangeoverCap') is not None:
            command.extend(('--monthly-changeover-cap', str(settings['monthlyChangeoverCap'])))
        for region in settings.get('monthlyTypeCoverRegions', ()):
            command.extend(('--monthly-type-region', ','.join(region)))
        if settings.get('monthlyTypeCardCapacity'):
            command.append('--monthly-type-card-capacity')
        if settings.get('monthlyTypePrefixIdle'):
            command.extend(('--monthly-type-prefix-idle', *settings['monthlyTypePrefixIdle']))
        if settings.get('monthlyTypeGridPrefix'):
            command.append('--monthly-type-grid-prefix')
        if settings.get('monthlyTypeCalendarPropagation'):
            command.append('--monthly-type-calendar-propagation')
        if settings.get('monthlyTypeOwnerSeparation'):
            command.extend(('--monthly-type-owner-separation', *settings['monthlyTypeOwnerSeparation']))
        if settings.get('monthlyTypeOwnerChain'):
            command.extend(('--monthly-type-owner-chain', *settings['monthlyTypeOwnerChain']))
        if settings.get('monthlyTypePropagateOwnerMounts'):
            command.append('--monthly-type-propagate-owner-mounts')
        if settings.get('compactCards'):
            command.append('--compact-cards')
    if settings.get('lotSymmetry'):
        command.append('--lot-symmetry')
    if settings.get('releaseOrderSymmetry'):
        command.append('--release-order-symmetry')
    if settings.get('lazyLinkSeconds') is not None:
        command.extend(('--lazy-link-seconds', str(settings['lazyLinkSeconds'])))
    if settings.get('lazyPhysicalArcs'):
        command.append('--lazy-physical-arcs')
    return command


def run_leaf(db, directory, node, wall_seconds, private_gib):
    with db:
        db.execute('BEGIN IMMEDIATE')
        settings = decode(db.execute('SELECT value FROM settings').fetchone()[0])
        actual_code = source_identity()
        if any(actual_code[key] != settings['code'][key] for key in ('sourceSha256', 'python', 'ortools')):
            raise ValueError('Proof queue source files or runtime changed')
        for item in ('input', 'options', 'hint', 'strict-reference', 'profile-owner-hints'):
            frozen = settings.get(item)
            if frozen and identity(Path(frozen['path'])) != frozen:
                raise ValueError('Frozen proof artifact changed: ' + item)
        row = db.execute('SELECT path, split, outcome FROM nodes WHERE id = ?', (node,)).fetchone()
        if row is None or row[1] is not None or row[2] is not None:
            raise ValueError('Only a pending leaf can be run')
        path = decode(row[0])
        attempt = uuid4().hex
        output = directory / 'attempts' / attempt
        output.mkdir(parents=True)
        predicates, result_path, log, events = (output / name for name in (
            'partition.json', 'result.json.gz', 'solver.log', 'events.jsonl'))
        atomic_json(predicates, path)
        command = _proof_command(settings, predicates, result_path, events, wall_seconds)
        detail = dict(node=node, command=command, wallBudgetSeconds=wall_seconds, maxPrivateGiB=private_gib,
                      frozenSettings=settings, reproducedCode=actual_code, partitionSha256=digest(predicates))
        refinement_path = None
        if settings.get('cpEncoding') == 'lazy' and settings.get('modelDomain') != 'prefix':
            refinement_path = directory / 'cp-refinements.json'
            command.extend(('--cp-refinements', str(refinement_path)))
            if refinement_path.is_file():
                input_snapshot = output / 'cp-refinements-before.json'
                shutil.copyfile(refinement_path, input_snapshot)
                detail['inputRefinementsSha256'] = digest(input_snapshot)
        atomic_json(output / 'request.json', detail)
        returncode, peak, stopped = _run_guarded(command, log, int(private_gib * 1024**3))
        detail.update(returnCode=returncode, peakPrivateBytes=peak, stoppedForMemory=stopped, logSha256=digest(log))
        if events.is_file():
            detail['eventsSha256'] = digest(events)
        if refinement_path is not None and refinement_path.is_file():
            output_snapshot = output / 'cp-refinements-after.json'
            shutil.copyfile(refinement_path, output_snapshot)
            detail['outputRefinementsSha256'] = digest(output_snapshot)
        outcome = None
        if not stopped and returncode in (0, 2) and result_path.is_file():
            with gzip.open(result_path, 'rt', encoding='utf-8') as stream:
                result = json.load(stream)
            outcome = classify(result, path, settings)
            detail.update(resultSha256=digest(result_path), stages=result.get('stages', [result.get('stage')]),
                          strictImprovement=result.get('strictImprovement'), actualQuantumUs=result.get('modelTimeQuantumUs'),
                          sourceTimeQuantumUs=result.get('sourceTimeQuantumUs'),
                          timeAnchorQuantumUs=result.get('timeAnchorQuantumUs', result.get('sourceTimeQuantumUs')),
                          monthlyChangeoverCap=result.get('monthlyChangeoverCap'),
                          monthlyTypeCover=result.get('monthlyTypeCover'),
                          inputSha256=result.get('inputSha256'), score=result.get('score'))
            if settings.get('modelDomain') == 'prefix':
                detail.update(assumedPrefix=result.get('assumedPrefix'), strictTarget=result.get('strictTarget'),
                              completion=result.get('completion'), timing=result.get('timing'))
                complete_path = result_path.parent / 'complete.json.gz'
                if complete_path.is_file():
                    detail['completeSha256'] = digest(complete_path)
        detail['outcome'] = outcome or 'open'
        atomic_json(output / 'attempt.json', detail)
        db.execute('INSERT INTO attempts VALUES (?, ?, ?)', (attempt, node, json.dumps(detail)))
        if outcome is not None:
            db.execute('UPDATE nodes SET outcome = ? WHERE id = ?', (outcome, node))
    return dict(attempt=attempt, outcome=detail['outcome'], peakPrivateBytes=peak, stoppedForMemory=stopped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    creation = commands.add_parser('init')
    creation.add_argument('--input', type=Path, required=True)
    creation.add_argument('--options', type=Path)
    creation.add_argument('--hint', type=Path)
    creation.add_argument('--strict-reference', type=Path)
    creation.add_argument('--objective', choices=OBJECTIVES)
    creation.add_argument('--model-domain', choices=('full', 'prefix'), default='full')
    creation.add_argument('--prefix-monthly-windows', action='store_true')
    creation.add_argument('--prefix-completion-seconds', type=float)
    creation.add_argument('--all-monthly', action='store_true')
    creation.add_argument('--monthly-changeover-cap', type=int)
    creation.add_argument('--monthly-type-region', action='append', default=[])
    creation.add_argument('--monthly-type-card-capacity', action='store_true')
    creation.add_argument('--monthly-type-prefix-idle', nargs=2, metavar=('TYPE', 'RECIPE'))
    creation.add_argument('--monthly-type-grid-prefix', action='store_true')
    creation.add_argument('--monthly-type-calendar-propagation', action='store_true')
    creation.add_argument('--monthly-type-owner-separation', nargs=4, metavar=('TYPE', 'FIRST', 'SECOND', 'CARRIED'))
    creation.add_argument('--monthly-type-owner-chain', nargs=6, metavar=('TYPE', 'FIRST', 'SECOND', 'THIRD', 'FOURTH', 'CARRIED'))
    creation.add_argument('--monthly-type-propagate-owner-mounts', action='store_true')
    creation.add_argument('--profile-owner-hints', type=Path)
    creation.add_argument('--time-quantum-us', type=int, required=True)
    creation.add_argument('--capacity-cuts', choices=('none', 'processing', 'setup'), default='none')
    creation.add_argument('--cp-encoding', choices=('explicit', 'lazy', 'sorted'), default='explicit')
    creation.add_argument('--bake-encoding', choices=('explicit', 'pooled', 'sorted'), default='explicit')
    creation.add_argument('--compact-cards', action='store_true')
    creation.add_argument('--lot-symmetry', action='store_true')
    creation.add_argument('--release-order-symmetry', action='store_true')
    creation.add_argument('--solver-presolve', choices=('auto', 'on', 'off', 'light'), default='auto')
    creation.add_argument('--lazy-link-seconds', type=float)
    creation.add_argument('--lazy-physical-arcs', action='store_true')
    division = commands.add_parser('split')
    division.add_argument('node')
    division.add_argument('--decision', type=Path, required=True)
    execution = commands.add_parser('run')
    execution.add_argument('node')
    execution.add_argument('--wall-seconds', type=float, required=True)
    execution.add_argument('--max-private-gib', type=float, required=True)
    commands.add_parser('status')
    args = parser.parse_args()
    queue = args.queue.resolve()
    if queue == ROOT or ROOT in queue.parents:
        parser.error('the private proof queue must be outside the worktree')
    if args.action == 'init':
        if not (args.all_monthly or args.objective) or (args.objective and not (args.hint or args.strict_reference)):
            parser.error('specify all-monthly or a strict objective with an incumbent')
        if args.strict_reference and not args.objective:
            parser.error('--strict-reference requires --objective')
        if args.time_quantum_us <= 0:
            parser.error('the fixed time quantum must be positive')
        if args.monthly_changeover_cap is not None and (args.monthly_changeover_cap < 0 or args.objective is not None
                or not args.all_monthly or args.model_domain != 'full'):
            parser.error('a monthly changeover cap requires a complete all-monthly model and no incumbent objective')
        if args.monthly_type_region and (args.monthly_changeover_cap is None or len(args.monthly_type_region) != 2):
            parser.error('exactly two type regions can strengthen a monthly changeover cap')
        if (args.monthly_type_owner_chain or args.monthly_type_propagate_owner_mounts) and not args.monthly_type_owner_separation:
            parser.error('The ordered chain and mount propagation require an independent owner-separation condition')
        calendar_propagation = bool(args.monthly_type_calendar_propagation or args.monthly_type_owner_separation)
        typed_capacity = bool(args.monthly_type_card_capacity or args.monthly_type_prefix_idle
                              or args.monthly_type_grid_prefix or calendar_propagation)
        if typed_capacity and not args.monthly_type_region:
            parser.error('typed card capacity requires the full joint type-cover options')
        if args.profile_owner_hints and not args.monthly_type_region:
            parser.error('owner hints require the full joint type-cover options')
        if args.model_domain == 'prefix' and (args.objective not in OBJECTIVES[:2] or args.all_monthly
                or args.cp_encoding == 'sorted' or args.bake_encoding == 'explicit'
                or args.compact_cards or args.capacity_cuts != 'none'
                or args.solver_presolve != 'auto'):
            parser.error('prefix proofs require one of the first two scores and supported prefix encodings')
        if args.prefix_monthly_windows and args.model_domain != 'prefix':
            parser.error('prefix time windows require --model-domain prefix')
        if args.prefix_completion_seconds is not None and (args.model_domain != 'prefix'
                or not isfinite(args.prefix_completion_seconds) or args.prefix_completion_seconds <= 0):
            parser.error('prefix completion requires a positive finite budget and --model-domain prefix')
        if args.cp_encoding == 'lazy' and args.capacity_cuts != 'none' and not args.all_monthly:
            parser.error('capacity cuts with lazy CP require --all-monthly')
        if args.compact_cards and args.objective not in (None, 'completedWafers', 'monthlyChangeovers'):
            parser.error('card reduction requires a primary or strict monthly-changeover solve')
        if args.lazy_link_seconds is not None and (args.cp_encoding != 'lazy'
                or not isfinite(args.lazy_link_seconds) or args.lazy_link_seconds <= 0):
            parser.error('link guidance requires lazy CP encoding and a positive finite round budget')
        if args.lazy_physical_arcs and args.cp_encoding != 'lazy':
            parser.error('physical CP refinement requires lazy encoding')
        settings = dict(input=identity(args.input), options=identity(args.options), hint=identity(args.hint),
                        objective=args.objective, allMonthly=args.all_monthly, timeQuantumUs=args.time_quantum_us,
                        monthlyChangeoverCap=args.monthly_changeover_cap,
                        monthlyTypeCoverRegions=[item.split(',') for item in args.monthly_type_region],
                        monthlyTypeCardCapacity=typed_capacity,
                        monthlyTypePrefixIdle=args.monthly_type_prefix_idle,
                        monthlyTypeGridPrefix=args.monthly_type_grid_prefix,
                        monthlyTypeCalendarPropagation=calendar_propagation,
                        monthlyTypeOwnerSeparation=args.monthly_type_owner_separation,
                        monthlyTypeOwnerChain=args.monthly_type_owner_chain,
                        monthlyTypePropagateOwnerMounts=args.monthly_type_propagate_owner_mounts,
                        modelDomain=args.model_domain, prefixMonthlyWindows=args.prefix_monthly_windows,
                        prefixCompletionSeconds=args.prefix_completion_seconds,
                        capacityCuts=args.capacity_cuts, cpEncoding=args.cp_encoding,
                        bakeEncoding=args.bake_encoding,
                        compactCards=args.compact_cards,
                        lotSymmetry=args.lot_symmetry,
                        releaseOrderSymmetry=args.release_order_symmetry,
                        lazyLinkSeconds=args.lazy_link_seconds,
                        lazyPhysicalArcs=args.lazy_physical_arcs,
                        solverPresolve=args.solver_presolve, code=source_identity())
        settings['strict-reference'] = identity(args.strict_reference)
        settings['profile-owner-hints'] = identity(args.profile_owner_hints)
        queue.mkdir(parents=True)
    elif not (queue / 'queue.sqlite3').is_file():
        parser.error('the requested proof queue does not exist')
    with closing(sqlite3.connect(queue / 'queue.sqlite3')) as db:
        if args.action == 'init':
            initialize(db, settings)
        elif args.action == 'split':
            split(db, args.node, json.loads(args.decision.read_text(encoding='utf-8-sig')))
        elif args.action == 'run':
            if any(not isfinite(value) or value <= 0 for value in (args.wall_seconds, args.max_private_gib)):
                parser.error('wall and process memory budgets must be positive finite numbers')
            print(json.dumps(run_leaf(db, queue, args.node, args.wall_seconds, args.max_private_gib)))
            return
        print(json.dumps(show(db), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
