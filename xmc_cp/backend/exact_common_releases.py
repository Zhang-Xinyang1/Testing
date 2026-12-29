"""Form a common feasible release profile for otherwise identical inputs."""

from dataclasses import dataclass

from exact_lot_symmetry import _relabel, first_resource_time, template_release_classes
from exact_release_transfer import compare_release_inputs
from input_rules import parse_datetime, resolve_wip, row_key
from platforms import normalize_platforms


@dataclass(frozen=True)
class CommonReleases:
    data: dict
    classes: tuple
    target_classes: dict
    later_positions: dict
    delay_seconds: dict


def common_releases(inputs, base):
    """Match equivalent route labels by release rank and take the latest at each rank.

    Values in ``inputs`` are raw input and options pairs. A singleton retains
    the original identity, including records referenced by a business field.
    The common profile is a candidate-generation restriction.
    """
    from exact_scheduler import _load_lots, _production_calendar

    data, options = inputs[base]
    dates = {}
    for name, (source, controls) in inputs.items():
        compare_release_inputs(data, source, options, controls)
        dates[name] = {row_key(index): (parse_datetime(row[4]), row[4]) for index, row in enumerate(source['lots'])}
    prepared = normalize_platforms(data)
    prepared['wip'] = resolve_wip(prepared)
    if prepared['wip']:
        raise ValueError('The common release profile requires no resolved fixed WIP')
    ctx = _production_calendar(prepared, options)
    _load_lots(ctx)
    groups = template_release_classes(ctx)
    ordered = {name: tuple(tuple(sorted(group, key=lambda key: (date[key][0], key))) for group in groups)
               for name, date in dates.items()}
    remaining = dates[base].keys() - {key for group in groups for key in group}
    singletons = tuple((key,) for key in sorted(remaining))
    orders = {name: ranking + singletons for name, ranking in ordered.items()}
    common = {}
    later = dict.fromkeys(inputs, 0)
    delays = dict.fromkeys(inputs, 0.0)
    profiles = tuple(inputs)
    base_column = profiles.index(base)
    for ranked_group in zip(*orders.values()):
        for keys in zip(*ranked_group):
            releases = {name: dates[name][key] for name, key in zip(profiles, keys)}
            latest, token = max(releases.values(), key=lambda release: release[0])
            common[keys[base_column]] = token
            for name, (when, _) in releases.items():
                if latest > when:
                    later[name] += 1
                    delays[name] += (latest - when).total_seconds()
    rows = [[*row[:4], common[row_key(index)], *row[5:]] for index, row in enumerate(data['lots'])]
    return CommonReleases(dict(data, lots=rows), orders[base], orders, later, delays)


def release_template(schedule, target, classes, *, donor_classes=None):
    """Relabel a schedule skeleton and update releases for graph replay.

    Use first physical starts to place the source into a common release profile.
    Use explicit release-rank groups to lift a common schedule to a real input.
    This skeleton alone is not a feasible schedule.
    """
    target_lots = {row_key(index): dict(key=row_key(index), id=row[0], release=row[4])
                   for index, row in enumerate(target['lots'])}
    source_lots = {lot['key']: lot for lot in schedule['lots']}
    aliases = {key: target_lots[key] for key in source_lots}
    for index, group in enumerate(classes):
        if donor_classes is not None:
            origins = donor_classes[index]
        elif len(group) > 1:
            origins = sorted(group, key=lambda key: (first_resource_time(source_lots[key]), key))
        else:
            origins = group
        aliases.update({origin: target_lots[destination] for origin, destination in zip(origins, group, strict=True)})
    if len({target['key'] for target in aliases.values()}) != len(aliases):
        raise ValueError('Each source route must map to a different target lot')
    skipped = {'data', 'wip', 'importDiagnostics'}
    memo = {}
    plan = {name: value if name in skipped else _relabel(value, aliases, memo) for name, value in schedule.items()}
    plan['lots'] = sorted(plan['lots'], key=lambda lot: lot['key'])
    return plan
