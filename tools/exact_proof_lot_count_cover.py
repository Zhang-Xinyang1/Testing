"""Build a complete count partition from the current strict wafer proof target."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from exact_joint_profile_queue import load_pinned_input
from exact_prefix import _schedule
from exact_proof_queue import atomic_json, decode, digest, show, source_identity, split

from exact_partition import WAFER_COUNT_BRANCH
from exact_scheduler import _load_lots, _production_calendar
from optimizer import overall_objective
from scheduler import input_fingerprint


def plan_count_cover(lot_sizes, target, size=None):
    counts = Counter(lot_sizes)
    demand = sum(wafers * count for wafers, count in counts.items())
    if not counts or (size is not None and size not in counts):
        raise ValueError('Select a wafer quantity belonging to a scoreable Lot')
    size = max(counts) if size is None else size
    remaining = demand - target
    cap = min(counts[size], remaining // size)
    divisions, leaves = {}, {}

    def visit(node, lower, upper):
        if lower >= upper:
            leaves[node] = dict(minimumLateLots=lower, maximumLateLots=upper)
            return
        threshold = (lower + upper + 1) // 2
        divisions[node] = dict(kind=WAFER_COUNT_BRANCH, lotWafers=size, count=threshold)
        visit(node + '/0', lower, threshold - 1)
        visit(node + '/1', threshold, upper)

    visit('root', 0, cap)
    return dict(strictTarget=target, totalScoreableWafers=demand, maximumLateWafers=remaining,
                lotCountsByWafers=dict(sorted(counts.items())), selectedLotWafers=size,
                selectedLotCount=counts[size], cardinalityUpper=cap, rootInfeasibleByDemand=remaining < 0,
                partitions=divisions, leaves=leaves)


def expand(queue, size=None):
    db_path = queue / 'queue.sqlite3'
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=rw', uri=True, timeout=30)) as db:
        settings = decode(db.execute('SELECT value FROM settings').fetchone()[0])
        current = source_identity()
        if (settings['objective'] != 'completedWafers' or settings.get('allMonthly')
                or any(current[key] != settings['code'][key] for key in ('sourceSha256', 'python', 'ortools'))):
            raise ValueError('Use the pinned strict completedWafers proof queue')
        data, options = load_pinned_input(settings)
        reference = settings.get('strict-reference') or settings.get('hint')
        if reference is None or digest(Path(reference['path'])) != reference['sha256']:
            raise ValueError('The pinned strict reference schedule is missing or changed')
        schedule = _schedule(Path(reference['path']))
        fingerprint = input_fingerprint(data)
        if schedule['changeovers']['inputSha256'] != fingerprint:
            raise ValueError('The strict reference does not belong to the input')
        ctx = _production_calendar(data, dict(options, strategy='attainment', optimizationObjective='overall-mps'))
        _load_lots(ctx)
        target = int(overall_objective(schedule)[0]) + 1
        plan = plan_count_cover([row['wafer'] for row in ctx['lots']], target, size)
        for node, decision in plan['partitions'].items():
            existing = decode(db.execute('SELECT split FROM nodes WHERE id = ?', (node,)).fetchone()[0])
            if existing is None:
                split(db, node, decision)
            elif existing != decision:
                raise ValueError('An existing decision differs from the deterministic count partition')
        status = show(db)
        if {leaf['node'] for leaf in status['leaves']} != plan['leaves'].keys():
            raise ValueError('The saved queue does not cover the selected Lot counts')
    report = dict(plan, inputSha256=fingerprint, sourceInput=settings['input'], sourceReference=reference,
                  proofCode=current, coverageGeneratorSha256=digest(Path(__file__)))
    atomic_json(queue / 'lot-count-cover.json', report)
    return dict(target=target, cases=len(plan['leaves']), size=plan['selectedLotWafers'],
                smallestNecessaryDeliveryCount=plan['selectedLotCount'] - max(0, plan['cardinalityUpper']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, required=True)
    parser.add_argument('--lot-wafers', type=int, help='use the largest source Lot size by default')
    args = parser.parse_args()
    print(json.dumps(expand(args.queue.resolve(strict=True), args.lot_wafers)))


if __name__ == '__main__':
    main()
