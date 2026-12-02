"""Persistent rotation tests with a fake graph child and real archive storage."""

from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

import exact_rotation as rotation
from exact_incumbents import SCHEMA, consider, load_archived_incumbent
from run_exact_experiment import file_sha256, read_json, write_gzip


class ExactRotationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.archive, self.fixtures, self.out = [home / name for name in ('archive', 'fixtures', 'out')]
        for directory in (self.archive, self.fixtures, self.out):
            directory.mkdir()
        self.base_score = [3, 4, 6, 100, 110]
        self.better_score = [4, 4, 6, 100, 110]
        self.cases = ['nine', 'thirteen']
        self.sources = {}
        code = dict(commit='revision', sha256='code-hash', sources={'tools/exact_graph_beam.py': 'beam-hash'})
        self.patch = ExitStack()
        self.addCleanup(self.patch.close)
        self.patch.enter_context(patch.object(rotation, '_code', return_value=code))
        self.patch.enter_context(patch.object(rotation, '_orphan_running', return_value=False))
        self.patch.enter_context(patch.object(rotation, 'work_root', side_effect=lambda _, case: self.sources[case]))
        self.patch.enter_context(patch.object(rotation, 'reference_summary', return_value={'score': self.base_score}))
        self.audit = self.patch.enter_context(patch.object(rotation, 'audit_candidate', side_effect=self._audit))

        with closing(sqlite3.connect(self.archive / 'incumbents.sqlite3')) as database:
            database.executescript(SCHEMA)
            for case in self.cases:
                historical = self.fixtures / f'{case}.schedule.json.gz'
                write_gzip(historical, {'case': case, 'score': self.base_score})
                digest = case + '-input-fingerprint'
                self.sources[case] = ({'case': case}, digest, case+'-frozen-file', {}, {}, historical)
                self.assertTrue(consider(database, self.archive, case, historical,
                                         dict(inputSha256=digest, scheduleSha256=file_sha256(historical),
                                              score=self.base_score, hardViolations=[])))

    def _plan(self, cases=None, cycles=1):
        args = SimpleNamespace(case=cases or self.cases, cycles=cycles, fixtures=self.fixtures,
                               archive=self.archive, seconds=2, wall_seconds=4, rounds=1, width=2,
                               placements=2, core=3, spread_late=True, prefer_upstream=True,
                               reduce_changeovers=False, protect_closing_slack=False,
                               minimum_replay_mib=0, memory_wait_seconds=0)
        return rotation._plan(args)

    def _audit(self, _, data, digest, reference, schedule, source):
        actual = read_json(schedule)
        self.assertEqual(actual['case'], data['case'])
        self.assertEqual(source.pop('expectedSha256'), file_sha256(schedule))
        self.assertEqual(source.pop('claimedScore'), actual['score'])
        self.assertEqual(source['inputSha256'], digest)
        self.assertEqual(reference['score'], self.base_score)
        return source | dict(score=actual['score'], hardViolations=[], businessSignature=file_sha256(schedule),
                             scheduleSha256=file_sha256(schedule))

    def _complete_child(self, path, record, score):
        pinned = read_json(path)
        self.assertEqual(pinned['status'], 'planned')
        self.assertEqual(pinned['code']['sha256'], 'code-hash')
        self.assertIn('--spread-late', pinned['argv'])
        self.assertIn('--prefer-upstream', pinned['argv'])
        self.assertEqual(file_sha256(Path(pinned['hint']['snapshot'])), pinned['hint']['sha256'])
        case = pinned['trial']['case']
        run = Path(record['runOut']) / case
        (run / 'warm').mkdir(parents=True)
        schedule = run / 'warm' / 'schedule.json.gz'
        write_gzip(schedule, {'case': case, 'score': score})
        identity = dict(inputSha256=pinned['input']['inputSha256'],
                        sourceScheduleSha256=pinned['hint']['sha256'], probeSha256='beam-hash')
        metrics = identity | dict(case=case, solverReturnedFeasible=True, reference=dict(inputSha256=identity['inputSha256']),
                                  mode='fixed-order-calendar', version={}, budgetSeconds=2, wallSeconds=1,
                                  withinBudget=True, audit=dict(score=score), scheduleSha256=file_sha256(schedule))
        rotation._write_record(run / 'graph-summary.json', identity)
        rotation._write_record(run / 'warm' / 'metrics.json', metrics)

    def test_serial_order_no_improvement_and_fresh_retry_without_overwrite(self):
        plan = self._plan()
        calls = []

        def child(path, record):
            case = record['trial']['case']
            calls.append(case)
            if case == 'nine' and record['attempt'] == 1:
                path.with_name('preserved-child-evidence.txt').write_text('first run', encoding='utf-8')
                return 19, 1
            self._complete_child(path, record, self.better_score if case == 'nine' else self.base_score)
            return 0, 1

        with patch.object(rotation, '_run_child', side_effect=child):
            self.assertEqual(rotation._execute(plan, self.out), 1)
            self.assertEqual(calls, ['nine', 'thirteen'])
            self.assertEqual(rotation._execute(plan, self.out), 0)
        self.assertEqual(calls, ['nine', 'thirteen', 'nine'])
        self.assertEqual(self.audit.call_count, 2)
        first = self.out / '001-01-nine' / 'attempt-0001'
        self.assertEqual(read_json(first / 'attempt.json')['status'], 'failed')
        self.assertEqual((first / 'preserved-child-evidence.txt').read_text(encoding='utf-8'), 'first run')
        promoted = read_json(self.out / '001-01-nine' / 'attempt-0002' / 'attempt.json')
        self.assertEqual(promoted['status'], 'promoted')
        _, _, incumbent = load_archived_incumbent(self.archive, 'nine-input-fingerprint', 'nine')
        self.assertEqual(incumbent['score'], self.better_score)

    def test_recovery_uses_complete_child_without_rerunning_it(self):
        plan = self._plan(['nine'])

        def crash_after_worker(path, record):
            self._complete_child(path, record, self.better_score)
            raise KeyboardInterrupt

        with patch.object(rotation, '_run_child', side_effect=crash_after_worker):
            with self.assertRaises(KeyboardInterrupt):
                rotation._execute(plan, self.out)
        record_path = self.out / '001-01-nine' / 'attempt-0001' / 'attempt.json'
        self.assertEqual(read_json(record_path)['status'], 'interrupted')
        with patch.object(rotation, '_run_child') as worker:
            self.assertEqual(rotation._execute(plan, self.out), 0)
            worker.assert_not_called()
        self.assertEqual(read_json(record_path)['status'], 'promoted')
        self.assertFalse(record_path.parent.parent.joinpath('attempt-0002').exists())

    def test_rotation_ids_include_cycle_and_order(self):
        plan = self._plan(['thirteen', 'nine'], cycles=2)
        self.assertEqual([trial['id'] for trial in rotation._logical_trials(plan)],
                         ['001-01-thirteen', '001-02-nine', '002-01-thirteen', '002-02-nine'])
        with self.assertRaises(ValueError):
            self._plan(['nine', 'nine'])

    def test_repository_paths_are_refused_for_trial_output(self):
        (self.out / '.git').mkdir()
        with self.assertRaisesRegex(ValueError, 'outside every Git worktree'):
            rotation._outside_git(self.out / 'rotation')


if __name__ == '__main__':
    unittest.main()
