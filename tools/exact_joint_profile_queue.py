"""Expand a full exact proof queue to one leaf per replayed joint CP type profile."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from exact_proof_queue import atomic_json, decode, digest, show, source_identity, split
from exact_schedule import _read

from exact_joint_profile_identity import joint_profile_identity
from exact_partition import TYPE_BRANCH
from exact_scheduler import _production_calendar
from exact_type_profile import replay_full_delivery_type_cover
from input_rules import resolve_wip
from platforms import normalize_platforms


def partition_plan(cover):
    """Split on recipe-type presence until each verified leaf owns one profile."""
    if cover.get('jointStatus') != 'COMPLETE' or not cover.get('jointTypeMasks'):
        raise ValueError('The proof queue requires a complete nonempty joint table')
    recipes, kinds = cover['jointRecipeOrder'], cover['typeOrder']
    decisions = [(index, 1 << kind_index, dict(kind=TYPE_BRANCH, recipe=recipe, machineType=kind))
                 for index, recipe in enumerate(recipes) for kind_index, kind in enumerate(kinds)]
    divisions, leaves = {}, {}

    def visit(node, rows):
        if len(rows) == 1:
            leaves[node] = joint_profile_identity(cover, rows[0])
            return
        choices = []
        for column, bit, decision in decisions:
            present = sum(bool(row[column] & bit) for row in rows)
            if 0 < present < len(rows):
                choices.append((abs(len(rows) - 2 * present), column, bit, decision))
        if not choices:
            raise ValueError('The joint table contains duplicate or indistinguishable rows')
        _, column, bit, decision = min(choices, key=lambda choice: choice[:3])
        divisions[node] = decision
        for positive in (False, True):
            visit(f'{node}/{int(positive)}', [row for row in rows if bool(row[column] & bit) == positive])

    visit('root', cover['jointTypeMasks'])
    return divisions, leaves


def _load_verified(path_record):
    path = Path(path_record['path'])
    if digest(path) != path_record['sha256']:
        raise ValueError('A frozen proof input file changed')
    return _read(path)


def load_pinned_input(settings):
    payload = _load_verified(settings['input'])
    data = normalize_platforms(payload.get('input', payload))
    data['wip'] = resolve_wip(data)
    options = _load_verified(settings['options']) if settings['options'] is not None else payload.get('options', {})
    return data, options


def expand(queue):
    database = queue / 'queue.sqlite3'
    with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True, timeout=30)) as db:
        settings = decode(db.execute('SELECT value FROM settings').fetchone()[0])
        code = source_identity()
        if settings['code'] != code or settings.get('modelDomain') != 'full' or not settings.get('monthlyTypeCoverRegions'):
            raise ValueError('Use the full monthly type-cover queue and its pinned worktree')
        data, options = load_pinned_input(settings)
        ctx = _production_calendar(data, dict(options, strategy='attainment', optimizationObjective='overall-mps'))
        cover, _ = replay_full_delivery_type_cover(data, ctx['machines'], settings['monthlyChangeoverCap'],
                                                    settings['monthlyTypeCoverRegions'])
        divisions, leaves = partition_plan(cover)
        for node, decision in divisions.items():
            previous = decode(db.execute('SELECT split FROM nodes WHERE id = ?', (node,)).fetchone()[0])
            if previous is None:
                split(db, node, decision)
            elif previous != decision:
                raise ValueError('An existing split differs from the deterministic joint partition')
        result = show(db)
        if {leaf['node'] for leaf in result['leaves']} != leaves.keys():
            raise ValueError('The saved queue does not cover the verified joint profiles exactly once')

    directory = queue / 'profiles'
    directory.mkdir(exist_ok=True)
    paths = {}
    for node, record in sorted(leaves.items()):
        name = f"{record['profileSha256']}.json"
        atomic_json(directory / name, record)
        paths[node] = f'profiles/{name}'
    report = dict(input=settings['input'], options=settings['options'], code=code,
                  coverInputSha256=cover['inputSha256'], threshold=cover['through'],
                  profileCount=len(leaves), files=paths, status=result)
    atomic_json(queue / 'joint-profile-manifest.json', report)
    atomic_json(queue / 'joint-profile-replay.json', cover)
    return dict(profileCount=len(paths), splitCount=len(divisions), outcome=result['outcome'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(expand(args.queue.resolve(strict=True))))


if __name__ == '__main__':
    main()
