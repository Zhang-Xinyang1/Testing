"""Check the input domain for reuse of a fixed resource order across releases."""

from dataclasses import dataclass

from input_rules import parse_datetime


@dataclass(frozen=True)
class ReleaseOrder:
    donor_earlier: int
    equal: int
    donor_later: int

    def report(self):
        if self.donor_earlier and self.donor_later:
            relation = 'incomparable'
        elif self.donor_earlier:
            relation = 'donor-earlier'
        elif self.donor_later:
            relation = 'donor-later'
        else:
            relation = 'equal'
        return dict(relation=relation, lots=self.donor_earlier + self.equal + self.donor_later,
                    donorEarlierLots=self.donor_earlier, equalLots=self.equal, donorLaterLots=self.donor_later,
                    donorNoLaterThanTarget=self.donor_later == 0,
                    targetNoLaterThanDonor=self.donor_earlier == 0)


def _same_raw(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_raw(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        # Retain source order too, including for maps iterated by the production code.
        return tuple(left) == tuple(right) and all(_same_raw(value, right[key]) for key, value in left.items())
    return left == right


def compare_release_inputs(donor, target, donor_options, target_options):
    """Compare frozen JSON before normalization and order all row-aligned releases.

    The search seed may differ. All business and other run controls must agree.
    The release order alone does not establish feasibility of a transferred template.
    """
    for side, data in (('donor', donor), ('target', target)):
        wip = data.get('wip')
        if wip is not None and (type(wip) is not list or wip):
            raise ValueError(f'{side} input contains WIP')
    if not _same_raw({k: v for k, v in donor_options.items() if k != 'seed'},
                     {k: v for k, v in target_options.items() if k != 'seed'}):
        raise ValueError('Frozen options differ outside the solver seed')
    if tuple(donor) != tuple(target) or 'lots' not in donor:
        raise ValueError('Frozen inputs have different top-level fields or ordering')
    for field in donor:
        if field != 'lots' and not _same_raw(donor[field], target[field]):
            raise ValueError(f'Frozen input field differs outside lot releases: {field}')

    left, right = donor['lots'], target['lots']
    if type(left) is not list or type(right) is not list or not left or len(left) != len(right):
        raise ValueError('Frozen lot counts differ or are empty')
    earlier = equal = later = 0
    for number, (a, b) in enumerate(zip(left, right), 1):
        if (type(a) is not list or type(b) is not list or min(len(a), len(b)) < 5
                or not _same_raw(a[:4], b[:4]) or not _same_raw(a[5:], b[5:])):
            raise ValueError(f'Frozen lot row {number} differs outside release column 4 (zero-based)')
        try:
            if type(a[4]) is not str or type(b[4]) is not str:
                raise ValueError('Release must be a source date string')
            donor_release, target_release = parse_datetime(a[4]), parse_datetime(b[4])
        except ValueError:
            raise ValueError(f'Frozen lot row {number} has an invalid release date') from None
        if donor_release < target_release:
            earlier += 1
        elif donor_release > target_release:
            later += 1
        else:
            equal += 1
    return ReleaseOrder(earlier, equal, later)
