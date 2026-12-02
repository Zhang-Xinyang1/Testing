"""Replay one frozen WIP incumbent into successive target scenarios."""

import argparse
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import sqlite3
import sys
from time import sleep

from exact_incumbents import materialize, share_equivalent_inputs
from exact_proof_queue import _run_guarded, source_identity
from exact_transfer import _promote
from run_exact_experiment import ROOT, SCENARIOS, read_json, write_json


def clone_archive(source, snapshot):
    snapshot.mkdir()
    database = source / 'incumbents.sqlite3'
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=30)) as current:
        with closing(sqlite3.connect(snapshot / database.name)) as cloned:
            current.backup(cloned)
            for encoded, in cloned.execute('SELECT metadata FROM incumbent'):
                row = json.loads(encoded)
                artifact = Path(row['archiveFile'])
                if artifact.is_absolute() or '..' in artifact.parts:
                    raise ValueError('An incumbent artifact is outside its local archive')
                materialize(source / artifact, snapshot / artifact, row['scheduleSha256'])


def run(args, targets):
    args.out.mkdir(parents=True, exist_ok=False)
    snapshot = args.out / 'frozen-incumbents'
    clone_archive(args.archive, snapshot)
    write_json(args.out / 'source.json', source_identity())
    updates = {}
    for case in targets:
        if args.min_host_free_mib:
            import psutil

            while psutil.virtual_memory().available < args.min_host_free_mib * 2**20:
                sleep(4)
        path = args.out / f'{args.donor_case}-to-{case}'
        command = [sys.executable, '-u', '-B', 'tools/exact_wip_projection.py', '--fixtures', str(args.fixtures),
                   '--archive', str(snapshot), '--donor-case', args.donor_case, '--target-case', case,
                   '--out', str(path), '--seconds', str(args.seconds)]
        if args.core is not None:
            command.extend(('--core', str(args.core)))
        code, peak, stopped = _run_guarded(command, args.out / f'{case}.log', args.memory_mib * 2**20)
        measured = dict(returnCode=code, peakPrivateBytes=peak, stoppedForMemory=stopped)
        if code in (0, 2) and (path / 'projection.json').is_file():
            result = read_json(path / 'projection.json')
            donor = result['transfer']['donor']
            measured.update(status=result['status'], score=result.get('score'), donorScore=donor['score'],
                            donorScheduleSha256=donor['scheduleSha256'])
            if args.promote and result['status'] == 'verified':
                metrics = path / result['metrics']
                updates[case] = _promote(args.archive, case, metrics.with_name('schedule.json.gz'), metrics,
                                         read_json(metrics))
                measured['promoted'] = updates[case]
        write_json(args.out / f'{case}-monitor.json', measured)
        print(case, json.dumps(measured, ensure_ascii=False), flush=True)
    if any(updates.values()):
        with closing(sqlite3.connect(args.archive / 'incumbents.sqlite3', timeout=30)) as archive:
            peers = share_equivalent_inputs(archive, args.archive, args.fixtures)
        write_json(args.out / 'shared-inputs.json', peers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--donor-case', choices=SCENARIOS, default='wip')
    parser.add_argument('--target-case', action='append', choices=SCENARIOS)
    parser.add_argument('--seconds', type=float, default=90)
    parser.add_argument('--memory-mib', type=int, default=450)
    parser.add_argument('--min-host-free-mib', type=int, default=0)
    parser.add_argument('--core', type=int)
    parser.add_argument('--promote', action='store_true')
    args = parser.parse_args()
    targets = list(dict.fromkeys(args.target_case or ('nine', 'single')))
    if args.donor_case in targets or not isfinite(args.seconds) or args.seconds <= 0:
        parser.error('use distinct target scenarios and a positive finite solve budget')
    if args.memory_mib <= 0 or args.min_host_free_mib < 0:
        parser.error('memory budgets must be positive / nonnegative')
    args.fixtures = args.fixtures.resolve(strict=True)
    args.archive = args.archive.resolve(strict=True)
    args.out = args.out.resolve()
    if args.out.exists() or any((part / '.git').exists() for part in (args.out, *args.out.parents)):
        parser.error('the output must be a new external directory')
    run(args, targets)


if __name__ == '__main__':
    main()
