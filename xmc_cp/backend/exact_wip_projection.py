"""Project a verified WIP plan to a raw-equivalent input without fixed WIP."""

from dataclasses import dataclass

from exact_release_transfer import ReleaseOrder, compare_release_inputs
from input_rules import resolve_wip, row_key
from scheduler import parse_date


@dataclass(frozen=True)
class ProjectionInputs:
    missing_keys: tuple
    common_releases: ReleaseOrder


def compare_projection_inputs(donor, target, donor_options, target_options):
    """Allow WIP removal and earlier target releases, with all other rows unchanged."""
    missing = {row['lotKey'] for row in resolve_wip(donor)}
    target_wip = target.get('wip')
    if not missing or (target_wip is not None and (type(target_wip) is not list or target_wip)):
        raise ValueError('Projection requires a WIP donor and a target without WIP')
    donor_rows, target_rows = donor['lots'], target['lots']
    if len(donor_rows) != len(target_rows):
        raise ValueError('Projection must preserve the original lot rows')
    normalized = []
    for index, (left, right) in enumerate(zip(donor_rows, target_rows)):
        if row_key(index) in missing:
            if type(left) is not list or type(right) is not list or min(len(left), len(right)) < 5:
                raise ValueError('Projection requires release column 4 for every resumed lot')
            left = [*left[:4], right[4], *left[5:]]
        normalized.append(left)
    comparable_donor = {key: normalized if key == 'lots' else value for key, value in donor.items() if key != 'wip'}
    comparable_target = {key: value for key, value in target.items() if key != 'wip'}
    order = compare_release_inputs(comparable_donor, comparable_target, donor_options, target_options)
    common = ReleaseOrder(order.donor_earlier, order.equal - len(missing), order.donor_later)
    if common.donor_earlier:
        raise ValueError('Target releases include a later time on a lot retained from the donor')
    return ProjectionInputs(tuple(sorted(missing)), common)


def _by_key(rows, key):
    indexed = {key(row): row for row in rows}
    if len(rows) != len(indexed):
        raise ValueError('Projection archive contains duplicate lot, operation or batch keys')
    return indexed


def _tail(schedule):
    return max(schedule['start'], *(row['complete'] for row in schedule['lots']),
               *(task['end'] for task in schedule['cpTasks']), *(batch['end'] for batch in schedule['batches']))


def _shift(row, amount, fields):
    return dict(row, **{name: row[name] + amount for name in fields if name in row})


def build_projection_template(donor, target, comparison):
    """Keep donor decisions and append complete routes with target-compatible resources.

    The clock values order resources and guide the solver. Preparation, QTIME and
    calendar feasibility are checked by the target solve and its independent audit.
    """
    if (donor['start'], donor['monthEnd']) != (target['start'], target['monthEnd']):
        raise ValueError('Projection plan and month boundaries differ')
    donor_lots = _by_key(donor['lots'], lambda row: row['key'])
    target_lots = _by_key(target['lots'], lambda row: row['key'])
    missing = set(comparison.missing_keys)
    if target_lots.keys() - donor_lots.keys() != missing or donor_lots.keys() - target_lots.keys():
        raise ValueError('Target archive must add exactly the WIP lot rows to the donor archive')
    if {row['lotKey'] for row in donor['wip']} != missing or target['wip']:
        raise ValueError('Archive WIP membership does not agree with the frozen inputs')
    target_batches = _by_key(target['batches'], lambda row: row['id'])
    used_ids = set(_by_key(donor['batches'], lambda row: row['id']))
    projected_lots, appended_cp, appended_bake = [], [], []
    frontier = cursor = _tail(donor)
    number = 0
    for key in comparison.missing_keys:
        source = target_lots[key]
        lot = dict(source, routeTasks=[], cpTasks=[], bakeTasks=[])
        previous = max(target['start'], parse_date(source['release']))
        for task in source['routeTasks']:
            start = max(cursor, previous)
            if task['step'].startswith('CP'):
                moved = _shift(task, start - task['blockStart'], ('blockStart', 'start', 'end'))
                lot['cpTasks'].append(moved)
                appended_cp.append(moved)
                previous = cursor = moved['end']
            elif task['step'] == 'BAKE':
                original_batch = target_batches[task['batchId']]
                if original_batch['chamber'] != task['chamber'] or original_batch['recipe'] != task['recipe']:
                    raise ValueError('Archived BAKE route task disagrees with its batch')
                number += 1
                while (batch_id := f'PROJECTION-{number:05d}') in used_ids:
                    number += 1
                used_ids.add(batch_id)
                batch = _shift(original_batch, start - original_batch['start'],
                               ('ready', 'start', 'processStart', 'processEnd', 'release', 'end'))
                batch.update(id=batch_id, lots=[lot], wafers=lot['wafer'])
                moved = _shift(task, start - task['start'], ('start', 'processStart', 'end', 'resourceEnd'))
                moved['batchId'] = batch_id
                lot.update(bakeStart=moved['start'], bakeEnd=moved['end'], bakeChamber=moved['chamber'], batchId=batch_id)
                lot['bakeTasks'].append(batch_id)
                appended_bake.append(batch)
                previous, cursor = moved['end'], batch['end']
            else:
                if task['step'] == 'QTIME1':
                    start = previous
                moved = _shift(task, start - task['start'], ('start', 'end'))
                previous, cursor = moved['end'], max(cursor, moved['end'])
            lot['routeTasks'].append(moved)
        lot.update(complete=previous, ready=previous)
        if lot['cpTasks']:
            lot['cpEnd'] = lot['cpTasks'][-1]['end']
        projected_lots.append(lot)

    merged_lots = sorted([*donor['lots'], *projected_lots], key=lambda row: row['key'])
    merged_cp = [*donor['cpTasks'], *appended_cp]
    cp_key = lambda task: (task['lotKey'], task['opIndex'])
    if _by_key(merged_cp, cp_key).keys() != _by_key(target['cpTasks'], cp_key).keys():
        raise ValueError('Projected CP operation keys differ from the target archive')
    template = dict(donor, lots=merged_lots, cpTasks=merged_cp, batches=[*donor['batches'], *appended_bake],
                    wip=[], pmRecords=target['pmRecords'], borrows=target['borrows'],
                    horizonEnd=max(donor['horizonEnd'], cursor))
    report = dict(commonLots=len(donor_lots), appendedLots=len(projected_lots), targetLots=len(merged_lots),
                  retainedCpOperations=len(donor['cpTasks']), retainedBakeBatches=len(donor['batches']),
                  appendedCpOperations=len(appended_cp), appendedSingleLotBakeBatches=len(appended_bake),
                  donorScheduleTail=frontier, templateTail=cursor, commonReleases=comparison.common_releases.report())
    return template, report
