"""Release comparison and fixed-resource replay tests."""

from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

import exact_transfer as transfer
from exact_incumbents import SCHEMA, consider, load_archived_incumbent, run_candidates
from exact_release_transfer import compare_release_inputs
from run_exact_experiment import file_sha256, rank, read_json, sha256_json, write_gzip
from scheduler import input_fingerprint, parse_date
from test_exact_scheduler import START, data_for, ortools


class ReleaseComparisonTest(unittest.TestCase):
    def setUp(self):
        self.donor = dict(lots=[['X', 'P', 'A', 1, '2026-09-01T00:00:00.000001+08:00', 'W1'],
                                ['X', 'P', 'A', 2, START, 'W1'], ['Y', 'P', 'A', 3, START, 'W1']],
                          wip=[], resources={'A': {'flag': True, 'units': 2}})
        self.target = deepcopy(self.donor)
        self.target['lots'][0][4] = '2026-09-01T00:00:00.000002+08:00'
        self.target['lots'][1][4] = '2026-08-31T16:00:00Z'
        self.target['lots'][2][4] = '2026-08-31T15:59:59Z'
        self.options = dict(borrowTwoWaferGrace=True, seed=1)

    def compare(self):
        return compare_release_inputs(self.donor, self.target, self.options, dict(self.options, seed=7)).report()

    def test_compares_all_rows_at_source_time_precision(self):
        report = self.compare()
        self.assertEqual(report['relation'], 'incomparable')
        self.assertEqual([report[key] for key in ('donorEarlierLots', 'equalLots', 'donorLaterLots')], [1, 1, 1])
        self.target['lots'][2][4] = START
        self.assertTrue(self.compare()['donorNoLaterThanTarget'])
        reverse = compare_release_inputs(self.target, self.donor, self.options, self.options).report()
        self.assertTrue(reverse['targetNoLaterThanDonor'])
        self.assertEqual(reverse['relation'], 'donor-later')

    def test_rejects_nonrelease_and_business_option_differences(self):
        initial = deepcopy(self.target)
        for change, reason in ((lambda data: data['wip'].append({}), 'contains WIP'),
                               (lambda data: data['resources']['A'].update(flag=1), 'input field differs'),
                               (lambda data: data['lots'][1].__setitem__(3, 2.0), 'lot row 2 differs'),
                               (lambda data: data['lots'][1].__setitem__(5, 'W2'), 'lot row 2 differs'),
                               (lambda data: data['lots'][1].__setitem__(4, None), 'invalid release')):
            self.target = deepcopy(initial)
            change(self.target)
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.compare()
        with self.assertRaisesRegex(ValueError, 'Frozen options differ'):
            compare_release_inputs(self.donor, initial, self.options, dict(self.options, borrowTwoWaferGrace=False))


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ReleaseReplayTest(unittest.TestCase):
    def test_align_two_interchangeable_routes_to_the_target_release_order(self):
        from exact_scheduler import solve_exact

        late = '2026-09-02 00:00:00'
        donor_data = data_for({'A': [['CP1', 'R', 60]]}, [('A', 1, START), ('A', 1, late)], wip=[])
        donor_data['lots'][1][0] = 'A-2'
        target_data = deepcopy(donor_data)
        target_data['lots'][0][4], target_data['lots'][1][4] = late, START
        donor = solve_exact(donor_data, wall_seconds=5)['schedule']
        target = solve_exact(target_data, wall_seconds=5)['schedule']
        aligned, alignment = transfer._release_aligned_template(target_data, {}, donor)
        self.assertEqual(alignment['before']['lots'], 1)
        self.assertEqual(alignment['after']['lots'], 0)
        candidate = solve_exact(target_data, wall_seconds=5, hint=target, mode='fixed-order-calendar',
                                resource_order_template=aligned)
        self.assertEqual(candidate['rank'][0], 2)
        _, priority = transfer._release_aligned_template(target_data, {}, donor, protect_delivery=True)
        self.assertEqual(priority['policy'], 'donor-delivery')
        self.assertEqual(priority['after']['donorMonthlyLotsAffected'], 0)

    def test_replay_diagnoses_fixed_order_loss_and_neighborhood_recovers_delivery(self):
        from diagnostics import inspect_run
        from exact_scheduler import solve_exact
        from optimizer import overall_objective

        donor_data = data_for({'A': [['CP1', 'R', 600]], 'B': [['CP1', 'R', 720]]},
                              [('A', 1, START), ('B', 1, '2026-09-02 05:00:00')], wip=[])
        target_data = deepcopy(donor_data)
        target_data['lots'][0][4] = '2026-09-02 20:00:00'
        target_data['lots'][1][4] = START
        options = dict(seed=4)
        target_options = dict(seed=7)

        def audit(_, data, digest, schedule):
            self.assertEqual(schedule['changeovers']['inputSha256'], digest)
            self.assertEqual([parse_date(row['release']) for row in schedule['lots']],
                             [parse_date(row[4]) for row in data['lots']])
            findings, wafers = inspect_run({'input': data, 'result': schedule})
            score = rank(overall_objective(schedule))
            self.assertEqual(score[0], wafers)
            return dict(score=score, hardViolations=[row for row in findings if row['code'].startswith('R')],
                        businessSignature=sha256_json(schedule['cpTasks'])), {'verified': True}

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'archive'
            archive.mkdir()
            sources = {}
            incumbents = {}
            with closing(sqlite3.connect(archive / 'incumbents.sqlite3')) as database:
                database.executescript(SCHEMA)
                for case, data, controls in (('single', donor_data, options), ('nine', target_data, target_options)):
                    schedule = solve_exact(data, controls, wall_seconds=5)['schedule']
                    digest = input_fingerprint(data)
                    path = root / (case + '.schedule.json.gz')
                    write_gzip(path, schedule)
                    sources[case] = (data, digest, case + '-frozen', controls,
                                     {'optionsSha256': sha256_json(controls)}, path)
                    record, _ = audit(root, data, digest, schedule)
                    record.update(inputSha256=digest, scheduleSha256=file_sha256(path))
                    incumbents[case] = record
                    self.assertTrue(consider(database, archive, case, path, record))

            args = SimpleNamespace(fixtures=root, archive=archive, donor_case='single', target_case='nine',
                                   out=root / 'trial', seconds=5, core=None, dry_run=False, promote=True,
                                   release_neighborhood_size=None, release_neighborhood_offset=0,
                                   relabel_by_release=False, protect_donor_delivery=False)
            target_reference = dict(incumbents['nine'])
            with (patch.object(transfer, 'work_root', side_effect=lambda _, name: sources[name]),
                  patch.object(transfer, 'verify_schedule', side_effect=audit),
                  patch.object(transfer, '_version', return_value={'revision': 'synthetic'}),
                  patch.object(transfer, 'reference_summary', return_value=target_reference)):
                self.assertEqual(transfer.run(args), 0)
                neighborhood_args = SimpleNamespace(**(vars(args) | {'out': root / 'neighborhood',
                                                                      'release_neighborhood_size': 1}))
                self.assertEqual(transfer.run(neighborhood_args), 0)
            recorded = read_json(args.out / 'transfer.json')
            self.assertEqual(recorded['status'], 'verified')
            self.assertFalse(recorded['promoted'])
            [(artifact, candidate)] = list(run_candidates([args.out], 'nine'))
            metrics = read_json(artifact.with_name('metrics.json'))
            self.assertTrue(metrics['solver']['optimalWithinSearchScope'])
            self.assertFalse(candidate['optimalInEntireModel'])
            self.assertTrue(metrics['transfer']['fixedResourceOrder'])
            self.assertEqual(metrics['transfer']['donor']['scheduleSha256'], incumbents['single']['scheduleSha256'])
            self.assertEqual(metrics['transfer']['releases']['relation'], 'incomparable')
            self.assertEqual(metrics['audit']['score'][0], 0)
            self.assertEqual(incumbents['nine']['score'][0], 1)
            self.assertFalse(metrics['gainsVsTargetArchive'])
            self.assertEqual(load_archived_incumbent(archive, sources['nine'][1], 'nine')[2]['score'][0], 1)
            unlocked = read_json(neighborhood_args.out / 'nine' / 'warm' / 'metrics.json')
            self.assertFalse(unlocked['transfer']['fixedResourceOrder'])
            self.assertEqual(unlocked['transfer']['releaseNeighborhood'], {'size': 1, 'offset': 0})
            self.assertEqual(unlocked['transfer']['templateReleaseImpactLots'], 1)
            self.assertIn('selected-cp-and-bake', unlocked['transfer']['boundScope'])
            self.assertEqual(unlocked['audit']['score'][0], 1)


if __name__ == '__main__':
    unittest.main()
