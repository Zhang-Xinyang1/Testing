"""Preserve a verified target prefix and reuse another schedule's resource order."""

from collections import Counter, defaultdict
from math import isfinite


def _index(items, key):
    indexed = {key(item): item for item in items}
    if len(indexed) != len(items):
        raise ValueError('Duplicate lot, operation or batch key in splice source')
    return indexed


def _is_cp(task):
    return task['step'].startswith('CP')


def _resource(task):
    return _is_cp(task) or task['step'] == 'BAKE'


def _resource_start(task):
    return task['blockStart'] if _is_cp(task) else task['start']


def _operations(lots):
    entries = [((key, task['opIndex']), task) for key, lot in lots.items() for task in lot['routeTasks']]
    return {key: task for key, task in _index(entries, lambda row: row[0]).values()}


def _starting_before(operations, cutoff):
    return {key for key, task in operations.items() if _resource(task) and _resource_start(task) < cutoff}


def _pair_lots(donor, target, classes, donor_prefix, target_prefix):
    counts_donor = Counter(lot for lot, _ in donor_prefix)
    counts_target = Counter(lot for lot, _ in target_prefix)
    paired = {key: key for key in donor}
    seen = set()
    for group in classes:
        if len(set(group)) != len(group) or seen.intersection(group) or any(key not in target for key in group):
            raise ValueError('Splice requires disjoint classes of common source lot keys')
        source = sorted(group, key=lambda key: (counts_donor[key], key))
        destination = sorted(group, key=lambda key: (counts_target[key], key))
        paired.update(zip(source, destination))
        seen.update(group)
    return paired


def _members(operations):
    members = defaultdict(list)
    for key, task in operations.items():
        if task['step'] == 'BAKE':
            members[task['batchId']].append(key)
    return members


def _shift(task, delay, fields):
    return dict(task, **{field: task[field] + delay for field in fields if field in task})


def _groups(batches, members):
    indexed = _index(batches, lambda row: row['id'])
    if indexed.keys() != members.keys():
        raise ValueError('BAKE batch list does not cover the source route memberships')
    for batch, ops in members.items():
        actual = Counter(lot['key'] for lot in indexed[batch]['lots'])
        if actual != Counter(key for key, _ in ops):
            raise ValueError('BAKE batch members differ from the source operation memberships')
    return indexed


def build_prefix_splice(donor, target, classes, cutoff):
    """Return the combined resource template, fixed operation keys and a report.

    Both schedules must already be verified for their own raw-equivalent input.
    A common positive shift preserves the remaining donor order, while all real
    target prefix clocks are retained. The solver must retime and audit the result.
    """
    if not isfinite(cutoff) or donor.get('wip') or target.get('wip'):
        raise ValueError('Prefix splice requires a finite cutoff and schedules without WIP')
    if (donor['start'], donor['monthEnd']) != (target['start'], target['monthEnd']):
        raise ValueError('Splice source and target use different plan or month boundaries')
    donor_lots = _index(donor['lots'], lambda row: row['key'])
    target_lots = _index(target['lots'], lambda row: row['key'])
    if donor_lots.keys() != target_lots.keys():
        raise ValueError('Splice source and target must have the same Lot rows')
    donor_ops, target_ops = _operations(donor_lots), _operations(target_lots)
    original_prefix = _starting_before(donor_ops, cutoff)
    fixed = _starting_before(target_ops, cutoff)
    label = _pair_lots(donor_lots, target_lots, classes, original_prefix, fixed)
    aligned = {(label[lot], op): task for (lot, op), task in donor_ops.items()}
    if aligned.keys() != target_ops.keys() or any((task['step'], task['recipe']) !=
            (target_ops[key]['step'], target_ops[key]['recipe']) for key, task in aligned.items()):
        raise ValueError('Donor relabeling changed a route operation or recipe')
    donor_prefix = {(label[lot], op) for lot, op in original_prefix}

    target_members = _members(target_ops)
    target_batches = _groups(target['batches'], target_members)
    donor_members = _members(aligned)
    _groups(donor['batches'], _members(donor_ops))
    preserved_batches = {batch for batch, members in target_members.items() if any(key in fixed for key in members)}
    if any(key not in fixed for batch in preserved_batches for key in target_members[batch]):
        raise ValueError('Target cutoff would split a BAKE batch')
    frontier = max([cutoff, *(target_ops[key]['end'] for key in fixed if _is_cp(target_ops[key])),
                    *(target_batches[batch]['end'] for batch in preserved_batches)])
    suffix_start = min((_resource_start(task) for key, task in aligned.items() if key not in fixed and _resource(task)),
                       default=frontier)
    delay = max(0, frontier-suffix_start)
    batch_specs = [(dict(batch), target_members[batch['id']]) for batch in target['batches']
                   if batch['id'] in preserved_batches]
    batch_number, omitted_batches, shrunk_batches = 0, 0, 0
    new_bake_ids = {}
    for source in donor['batches']:
        members = donor_members[source['id']]
        remaining = [key for key in members if key not in fixed]
        if not remaining:
            omitted_batches += 1
            continue
        shrunk_batches += len(remaining) < len(members)
        batch_number += 1
        while (batch_id := f'SPLICE-{batch_number:05d}') in preserved_batches:
            batch_number += 1
        scaled = _shift(source, delay, ('ready', 'start', 'processStart', 'processEnd', 'release', 'end'))
        scaled['id'] = batch_id
        batch_specs.append((scaled, remaining))
        new_bake_ids.update((key, batch_id) for key in remaining)

    lots, cp_tasks = {}, []
    for key, original in sorted(target_lots.items()):
        route = []
        for retained in original['routeTasks']:
            op_key = key, retained['opIndex']
            if op_key in fixed or not _resource(retained):
                task = dict(retained)
            elif _is_cp(retained):
                task = _shift(aligned[op_key], delay, ('blockStart', 'start', 'end'))
                task.update(lotKey=key, lotId=original['id'])
            else:
                task = _shift(aligned[op_key], delay, ('start', 'processStart', 'end', 'resourceEnd'))
                task['batchId'] = new_bake_ids[op_key]
            route.append(task)
        lot_cp = [task for task in route if _is_cp(task)]
        lot_bake = [task for task in route if task['step'] == 'BAKE']
        complete = max(task['end'] for task in route)
        lot = dict(original, routeTasks=route, cpTasks=lot_cp, bakeTasks=[task['batchId'] for task in lot_bake],
                   complete=complete, ready=complete)
        if lot_cp:
            lot['cpEnd'] = lot_cp[-1]['end']
        if lot_bake:
            last = lot_bake[-1]
            lot.update(bakeStart=last['start'], bakeEnd=last['end'], bakeChamber=last['chamber'], batchId=last['batchId'])
        cp_tasks.extend(lot_cp)
        lots[key] = lot

    by_chamber, by_machine = defaultdict(list), defaultdict(list)
    batches = []
    for batch, members in batch_specs:
        batch_lots = [lots[key] for key, _ in members]
        batch.update(lots=batch_lots, wafers=sum(lot['wafer'] for lot in batch_lots),
                     week=batch_lots[0]['week'], platform=batch_lots[0]['platform'])
        batches.append(batch)
        by_chamber[batch['chamber']].append(batch)
    for task in sorted(cp_tasks, key=lambda row: row['start']):
        by_machine[task['machine']].append(task)
    machines = [dict(machine, tasks=by_machine[machine['id']]) for machine in target['machines']]
    chambers = [dict(chamber, batches=sorted(by_chamber[chamber['id']], key=lambda row: row['start']))
                for chamber in target['chambers']]
    template = dict(target, lots=list(lots.values()), cpTasks=cp_tasks, batches=batches,
                    machines=machines, chambers=chambers, changeovers=donor['changeovers'])
    fixed_cp = sum(_is_cp(target_ops[key]) for key in fixed)
    report = dict(cutoff=cutoff, donorShiftMs=delay, prefixOccupiedThrough=frontier, lotClasses=len(classes),
                  relabeledLots=sum(source != destination for source, destination in label.items()),
                  targetPrefixOps=len(fixed), donorPrefixOps=len(donor_prefix),
                  rawPrefixSymmetricDifference=len(fixed ^ original_prefix),
                  alignedPrefixSymmetricDifference=len(fixed ^ donor_prefix),
                  targetPrefixOnly=len(fixed - donor_prefix), alignedDonorPrefixOnly=len(donor_prefix - fixed),
                  fixedCpOperations=fixed_cp, fixedBakeOperations=len(fixed)-fixed_cp,
                  fixedBakeBatches=len(preserved_batches), suffixCpOperations=len(cp_tasks)-fixed_cp,
                  suffixBakeBatches=len(batches)-len(preserved_batches), shrunkDonorBatches=shrunk_batches,
                  omittedDonorBatches=omitted_batches,
                  prefixCpCrossingCutoff=sum(_is_cp(target_ops[key]) and target_ops[key]['end'] > cutoff for key in fixed),
                  prefixBakeCrossingCutoff=sum(target_batches[batch]['end'] > cutoff for batch in preserved_batches))
    return template, tuple(sorted(fixed)), report


def check_fixed_splice_prefix(original, candidate, fixed, *, cutoff=None):
    """Verify the frozen CP assignments/clocks and complete BAKE membership."""
    before = _operations(_index(original['lots'], lambda lot: lot['key']))
    after = _operations(_index(candidate['lots'], lambda lot: lot['key']))
    if cutoff is not None and _starting_before(after, cutoff) != set(fixed):
        raise ValueError('Retime changed the set of resource operations before the strict cutoff')
    before_members, after_members = _members(before), _members(after)
    for key in fixed:
        old, new = before[key], after[key]
        if _is_cp(old):
            fields = ('step', 'machine', 'card', 'blockStart', 'start', 'end')
        else:
            fields = ('step', 'chamber', 'start', 'processStart', 'end', 'resourceEnd')
            if set(before_members[old['batchId']]) != set(after_members[new['batchId']]):
                raise ValueError('Retime changed a fixed BAKE batch membership')
        if any(old[field] != new[field] for field in fields):
            raise ValueError('Retime moved a fixed prefix resource or clock')
