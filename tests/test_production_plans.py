import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_scheduler import fixture
import server
from diagnostics import history, record_run
from production_plans import PlanConflict, fixed_plan, identity, legacy_replay
from scheduler import run
from server_core import PRODUCTION_OPTIONS, validate_schedule


def inputs():
    data = fixture(2)
    data['flows']['P'] = [['CP1', 'R', 1], ['BAKE', '210C24H', None], ['CP2', 'R', 1]]
    data['borrowTwoWaferGrace'] = True
    return validate_schedule(data)


class HandlerHarness:
    def __init__(self, path):
        self.server = SimpleNamespace(config_path=str(path))

    def _json(self, value, status=200):
        return value, status

    def live_plan_input(self):
        return server.Handler.live_plan_input(self)


class FixedProductionPlanTests(unittest.TestCase):
    def setUp(self):
        self.data = inputs()

    def test_restart_reuses_exact_result_and_trial_never_overwrites(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'production_mode', return_value=True), \
                patch.object(server, 'configured_payload', side_effect=lambda *a, **k: copy.deepcopy(self.data)), \
                patch.object(server, 'run_schedule', wraps=run) as solve:
            path = str(Path(temp) / 'config.json')
            first = HandlerHarness(path)
            original, code = server.Handler.schedule(first, {'options': {'seed': 99}})
            self.assertEqual(code, 200)
            self.assertEqual(original['runRecord']['controls']['seed'], 73129)
            run_id = original['runRecord']['id']
            status, _ = server.Handler.update_fixed_plan(first, {'runId': run_id})
            fixed = status['planState']
            self.assertEqual(fixed['parameters']['controls']['evaluationBudget'], 16)
            self.assertEqual(fixed['parameters']['selected']['selectedTrial'], original['result']['optimization']['selectedTrial'])

            restarted = HandlerHarness(path)
            reused, _ = server.Handler.schedule(restarted, {})
            self.assertEqual(original['result'], reused['result'])
            self.assertEqual(reused['runRecord']['id'], run_id)
            self.assertTrue(reused['reusedFixed'])
            self.assertEqual(solve.call_count, 1)

            trial, _ = server.Handler.schedule(restarted, {'forceRecompute': True})
            self.assertNotEqual(trial['runRecord']['id'], run_id)
            self.assertFalse(trial['reusedFixed'])
            self.assertEqual(trial['planState']['runId'], run_id)
            self.assertEqual(solve.call_count, 2)
            self.assertEqual(len(history(path)), 2)
            with self.assertRaises(PlanConflict):
                server.Handler.update_fixed_plan(restarted, {'runId': trial['runRecord']['id'], 'expectedRunId': run_id})
            new, _ = server.Handler.update_fixed_plan(restarted, {'runId': trial['runRecord']['id'],
                'expectedRunId': run_id, 'expectedFixedAt': fixed['fixedAt']})
            self.assertEqual(new['planState']['runId'], trial['runRecord']['id'])
            newest = new['planState']
            end, _ = server.Handler.update_fixed_plan(restarted, {'runId': None,
                'expectedRunId': newest['runId'], 'expectedFixedAt': newest['fixedAt']})
            self.assertEqual(end['planState'], {'status': 'none'})

    def test_changed_inputs_options_and_engine_stop_reuse(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'production_mode', return_value=True), \
                patch.object(server, 'configured_payload', side_effect=lambda *a, **k: copy.deepcopy(self.data)):
            path = str(Path(temp) / 'config.json')
            handler = HandlerHarness(path)
            result, _ = server.Handler.schedule(handler, {})
            run_id = result['runRecord']['id']
            server.Handler.update_fixed_plan(handler, {'runId': run_id})
            starting = copy.deepcopy(self.data)
            self.data['meta']['loadedAt'] = 'display-only timestamp'
            same, _ = server.Handler.schedule(handler, {})
            self.assertTrue(same['reusedFixed'])
            self.data['lots'][0][4] = '2026-09-05T08:00+08:00'
            changed, _ = server.Handler.schedule(handler, {'data': starting})
            self.assertFalse(changed['reusedFixed'])
            self.assertEqual(changed['planState']['reason'], 'input-changed')
            self.assertEqual(changed['planState']['runId'], run_id)
            self.data = copy.deepcopy(starting)
            self.data['borrowTwoWaferGrace'] = False
            self.assertEqual(fixed_plan(path, identity(self.data, PRODUCTION_OPTIONS))[1]['reason'], 'options-changed')
            with patch('production_plans.engine_version', return_value='new-build'):
                self.assertEqual(fixed_plan(path, identity(starting, PRODUCTION_OPTIONS))[1]['reason'], 'engine-changed')
            (Path(temp) / 'fixed-plan.json.gz').write_bytes(b'incomplete')
            self.assertEqual(fixed_plan(path, identity(starting, PRODUCTION_OPTIONS))[1]['status'], 'invalid')

    def test_legacy_scores_replay_only_if_every_preserved_field_matches(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'config.json')
            solved = run(self.data, PRODUCTION_OPTIONS)
            snapshot = {'input': self.data, 'result': solved, 'options': PRODUCTION_OPTIONS}
            old = record_run(path, snapshot)
            legacy = history(path)[0]
            self.assertTrue(legacy['legacyReplayAvailable'])
            self.assertEqual(legacy['scores']['monthlyChangeovers'], solved['metrics']['changeovers'])
            self.assertEqual(legacy['scores']['wholeScheduleChangeovers'], solved['optimization']['selected']['wholeScheduleChangeovers'])
            replayed = legacy_replay(path, old['id'], self.data, PRODUCTION_OPTIONS, run)
            self.assertEqual(replayed['legacyRunId'], old['id'])
            self.assertTrue(replayed['canFix'])
            altered = copy.deepcopy(solved)
            altered['options']['bakeWindowHours'] = 13
            old_bad = record_run(path, dict(snapshot, result=altered))
            with self.assertRaises(PlanConflict):
                legacy_replay(path, old_bad['id'], self.data, PRODUCTION_OPTIONS, run)
            self.assertIsNone(fixed_plan(path, identity(self.data, PRODUCTION_OPTIONS))[0])


if __name__ == '__main__':
    unittest.main()
