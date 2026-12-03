"""Replay a specified set of CP positions on one frozen case and audit the complete schedule."""

from __future__ import annotations

import argparse
from pathlib import Path
from time import monotonic

from run_exact_experiment import (
    SCENARIOS, current_version, file_sha256, rank, read_json, reference_summary, require,
    verify_schedule, work_root, write_gzip, write_json,
)

from exact_late_position_replay import replay_late_positions


def monthly(schedule):
    return {lot['key'] for lot in schedule['lots'] if schedule['start'] <= lot['complete'] < schedule['monthEnd']}


def decode_positions(specification):
    positions = {}
    for row in specification['insertions']:
        key = row['lotKey'], row['opIndex']
        require(type(key[1]) is int and key not in positions, 'Insertion operations must be unique')
        positions[key] = {field: row[field] for field in ('machine', 'card', 'end')}
    bakes = {}
    for row in specification.get('bakes', ()):
        key = row['lotKey'], row['opIndex']
        require(type(key[1]) is int and key not in bakes, 'BAKE operations must be unique')
        bakes[key] = {field: row[field] for field in ('chamber', 'start', 'batch') if field in row}
    return positions, specification['deferred'], bakes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--case', required=True, choices=SCENARIOS)
    parser.add_argument('--source', type=Path, required=True, help='original verified .json.gz schedule')
    parser.add_argument('--specification', type=Path, required=True,
                        help='JSON object with sourceScheduleSha256, insertions, deferred and optional bakes')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()

    begin = monotonic()
    specification = read_json(args.specification)
    source_digest = file_sha256(args.source)
    require(source_digest == specification['sourceScheduleSha256'], 'Replay source artifact hash mismatch')
    data, digest, frozen_sha, options, historical, historical_schedule = work_root(args.fixtures, args.case)
    reference = reference_summary(args.fixtures, args.case, data, digest, frozen_sha, historical, historical_schedule)
    source = read_json(args.source)
    source_audit, _ = verify_schedule(args.fixtures, data, digest, source)
    require(not source_audit['hardViolations'], 'Original schedule failed independent verification')
    inserted, deferred, bakes = decode_positions(specification)
    allow_monthly = specification.get('allowMonthlyDonors') is True
    protected = monthly(source)
    new = replay_late_positions(data, source, inserted, deferred, options=options, bake_positions=bakes,
                                allow_monthly_donors=allow_monthly)
    recovered = monthly(new) - protected
    displaced = protected - monthly(new)
    require(not displaced or allow_monthly and displaced <= deferred.keys(), 'A protected monthly Lot was displaced')
    args.out.mkdir(parents=True, exist_ok=False)
    candidate = args.out / 'schedule.json.gz'
    write_gzip(candidate, new)
    del new, source
    audit, trajectories = verify_schedule(args.fixtures, data, digest, read_json(candidate))
    write_gzip(args.out / 'trajectories.json.gz', trajectories)
    metrics = dict(case=args.case, mode='verified-late-position-pure-graph', nativeSolve=False,
                   temperature='warm', budgetKind='extended', budgetSeconds=None, reference=reference,
                   independentlyReplayed=not audit['hardViolations'],
                   inputSha256=digest, frozenFileSha256=frozen_sha, optionsSha256=historical['optionsSha256'],
                   specificationSha256=file_sha256(args.specification), sourceScheduleSha256=source_digest,
                   scheduleSha256=file_sha256(candidate), sourceScore=source_audit['score'], sourceHardViolations=[],
                   referenceScore=reference['score'], retainedMonthlyLots=len(protected)-len(displaced),
                   recoveredLots=sorted(recovered), displacedLots=sorted(displaced),
                   deferredLots=len(deferred), insertedOperations=len(inserted), placedBakes=len(bakes), audit=audit,
                   improvesSource=rank(audit['score']) > rank(source_audit['score']),
                   meetsFullEvaluator=not audit['hardViolations'] and rank(audit['score']) >= rank(reference['score']),
                   optimalInEntireModel=False, version=current_version(), wallSeconds=monotonic()-begin)
    metrics['version']['replayRunnerSha256'] = file_sha256(Path(__file__).resolve())
    write_json(args.out / 'metrics.json', metrics)
    print(args.case, audit['score'], 'hard violations', len(audit['hardViolations']))
    return int(bool(audit['hardViolations']))


if __name__ == '__main__':
    raise SystemExit(main())
