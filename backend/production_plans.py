"""Local, server-owned production run archives and explicitly fixed plans."""

import gzip
import hashlib
import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from diagnostics import VERSION, _legacy_scores, digest, directory, history, inspect_run, load_run, valid_run_id
from optimizer import _whole_schedule_changeovers
from scheduler import input_fingerprint

LOCK = threading.RLock()
SCHEMA = 'xmc-fixed-plan-v1'


def _canonical(value):
    if type(value) is float and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    return value


def fingerprint(value):
    return hashlib.sha256(json.dumps(_canonical(value), sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(',', ':')).encode('utf-8')).hexdigest()


@lru_cache(maxsize=1)
def engine_version():
    backend = Path(__file__).resolve().parent
    stamp = backend / 'production-build.json'
    if stamp.is_file():
        return json.loads(stamp.read_text(encoding='utf-8'))['commit']
    components = sorted(backend.glob('*.py')) + [backend.parent / 'config' / 'route_patterns.json']
    return 'source-' + fingerprint({path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in components})


def effective_controls(data, options):
    return {**options, 'strategy': 'attainment', 'populationSize': options.get('populationSize', 5),
            'bakeWindowHours': options.get('bakeWindowHours') or [0, 4, 8],
            'gaRefinement': options.get('gaRefinement', True),
            'gaDeliveryProtection': options.get('gaDeliveryProtection', True),
            'searchIterations': options.get('searchIterations', 8),
            'recipeOptimization': options.get('recipeOptimization', True),
            'borrowTwoWaferGrace': data.get('borrowTwoWaferGrace', False)}


def identity(data, options):
    source = {**data, 'meta': {key: value for key, value in data['meta'].items()
                              if key not in ('loadedAt', 'configPath', 'source', 'serverMode')}}
    return {'inputHash': fingerprint(source), 'solverInputHash': input_fingerprint(data),
            'optionsHash': fingerprint(effective_controls(data, options)), 'engineVersion': engine_version()}


def _parameters(data, options, result):
    selected = result['optimization']
    fields = ('selectedTrial', 'selectedPlanStage', 'selectedPolicy', 'selectedPolicyParameters',
              'seed', 'evaluationBudget', 'totalDecodes', 'proposalGuide', 'objective', 'version')
    return {'controls': effective_controls(data, options), 'resultOptions': result['options'],
            'selected': {key: selected[key] for key in fields if key in selected}}


def _scores(result):
    metrics = result['metrics']
    return {'plannedWafers': metrics['totalWafers'], 'completedWafers': metrics['completedWafers'],
            'monthlyChangeovers': metrics['changeovers'], 'wholeScheduleChangeovers': _whole_schedule_changeovers(result)}


def _preference(scores):
    return scores['completedWafers'], -scores['monthlyChangeovers'], -scores['wholeScheduleChangeovers']


def _atomic_json(path, value, *, compressed=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as output:
            content = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
            output.write(gzip.compress(content, compresslevel=3, mtime=0) if compressed else content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _archive(config_path, run_id):
    if not valid_run_id(run_id):
        raise ValueError('排产记录编号无效')
    return Path(directory(config_path)) / (run_id + '.plan.json.gz')


def _fixed(config_path):
    return Path(config_path).parent / 'fixed-plan.json.gz'


def _read_json(path):
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return json.load(stream)


def _validated_archive(item):
    if (item.get('schema') != SCHEMA or not valid_run_id(item.get('id')) or
            item.get('report', {}).get('id') != item['id'] or fingerprint(item.get('report')) != item.get('reportHash') or
            fingerprint(item.get('result')) != item.get('resultHash') or
            fingerprint(item.get('input')) != item.get('storedInputHash') or
            fingerprint(item.get('parameters')) != item.get('parametersHash') or
            item.get('identityHash') != fingerprint(item.get('identity'))):
        raise ValueError('完整排程文件校验失败')
    return item


def _read_archive(path):
    return _validated_archive(_read_json(path))


def record_production_run(config_path, data, options, result, trigger, *, legacy_id=None):
    now = datetime.now(timezone(timedelta(hours=8)))
    run_id = now.strftime('%Y%m%dT%H%M%S%f') + '-' + uuid.uuid4().hex[:8]
    findings, completed = inspect_run({'input': data, 'result': result})
    scores = _scores(result)
    eligible = not any(finding['code'].startswith('R') for finding in findings) and completed == scores['completedWafers']
    signature, parameters = identity(data, options), _parameters(data, options, result)
    report = {'id': run_id, 'version': VERSION, 'time': now.isoformat(), 'runAt': result['runAt'],
              'completed': completed, 'unit': 'wafer', 'failed': False, 'findings': findings,
              'trigger': str(trigger)[:40], 'source': 'production-server', 'canFix': eligible,
              'inputHash': signature['inputHash'], 'optionsHash': signature['optionsHash'],
              'engineVersion': signature['engineVersion'], 'controls': parameters['controls'],
              'scores': scores, 'feedback': '已保存服务器完整排程' if eligible else '排程核验未通过',
              'outputHash': fingerprint(result), 'traceHash': fingerprint(_legacy_trace(result))}
    if legacy_id:
        report['legacyRunId'] = legacy_id
    with LOCK:
        comparable = next((old for old in history(config_path) if old.get('canFix') and isinstance(old.get('scores'), dict) and
                           all(type(old['scores'].get(key)) in (int, float) for key in scores) and
                           all(old.get(key) == report[key] for key in ('inputHash', 'optionsHash', 'engineVersion'))), None)
        if comparable:
            previous = comparable['scores']
            outcome = (_preference(scores) > _preference(previous)) - (_preference(scores) < _preference(previous))
            report['sameBasisComparison'] = {'previous': comparable['id'], 'scores': previous, 'outcome': outcome,
                                             'sameTrace': report['traceHash'] == comparable.get('traceHash')}
        if eligible:
            item = {'schema': SCHEMA, 'id': run_id, 'report': report, 'identity': signature,
                    'identityHash': fingerprint(signature), 'parameters': parameters, 'input': data,
                    'result': result, 'resultHash': report['outputHash'], 'storedInputHash': fingerprint(data),
                    'parametersHash': fingerprint(parameters), 'reportHash': fingerprint(report)}
            _atomic_json(_archive(config_path, run_id), item, compressed=True)
        _atomic_json(Path(directory(config_path)) / (run_id + '.json'), {'report': report})
    return report


def _mismatch(item, current):
    if current is None:
        return 'input-unavailable'
    for field, reason in (('engineVersion', 'engine-changed'), ('optionsHash', 'options-changed'),
                          ('inputHash', 'input-changed')):
        if item['identity'][field] != current[field]:
            return reason
    return None


def fixed_plan(config_path, current):
    """Read a fixed plan and its reuse status from the same atomic snapshot."""
    try:
        envelope = _read_json(_fixed(config_path))
        checksum = envelope.pop('checksum')
        revision = envelope['revision']
        if (not isinstance(revision, str) or len(revision) != 32 or checksum != fingerprint(envelope)):
            raise ValueError('固定方案状态校验失败')
        item = envelope['archive']
        if item is None:
            return None, {'status': 'none', 'revision': revision}
        item = _validated_archive(item)
        fixed_at = envelope['fixedAt']
        if not isinstance(fixed_at, str):
            raise ValueError('固定方案缺少固定时点')
    except FileNotFoundError:
        return None, {'status': 'none'}
    except (OSError, ValueError, AttributeError, KeyError, TypeError, EOFError):
        return None, {'status': 'invalid', 'reason': 'damaged-file'}
    reason = _mismatch(item, current)
    report = item['report']
    status = {'status': 'stale' if reason else 'active', 'reason': reason,
              'runId': item['id'], 'fixedAt': fixed_at, 'revision': revision, 'engineVersion': item['identity']['engineVersion'],
              'inputHash': item['identity']['inputHash'], 'scores': report['scores'],
              'parameters': item['parameters'], 'legacyRunId': report.get('legacyRunId')}
    return (None if reason else item), status


class PlanConflict(ValueError):
    pass


def change_fixed_plan(config_path, run_id, expected, current, expected_time=None, expected_revision=None):
    with LOCK:
        _, status = fixed_plan(config_path, current)
        if (expected != status.get('runId') or expected_time != status.get('fixedAt') or
                expected_revision != status.get('revision')):
            raise PlanConflict('固定方案已变化，请刷新排产历史再操作')
        item, fixed_at = None, None
        if run_id is not None:
            try:
                item = _read_archive(_archive(config_path, run_id))
            except FileNotFoundError as error:
                raise ValueError('该记录缺少完整服务器排程') from error
            if item['id'] != run_id or not item['report'].get('canFix'):
                raise ValueError('该记录不可固定')
            if _mismatch(item, current):
                raise PlanConflict('该记录的排产输入、生产参数或版本与当前配置不同')
            fixed_at = datetime.now(timezone(timedelta(hours=8))).isoformat()
        envelope = {'archive': item, 'fixedAt': fixed_at, 'revision': uuid.uuid4().hex}
        _atomic_json(_fixed(config_path), dict(envelope, checksum=fingerprint(envelope)), compressed=True)
        return fixed_plan(config_path, current)[1]


def _legacy_trace(result):
    task_fields = ('kind', 'lotId', 'lotKey', 'prod', 'step', 'recipe', 'machine', 'card', 'start', 'end',
                   'blockStart', 'opIndex', 'timePerWafer', 'duration', 'wafer', 'setupCategory', 'recipePrepMs', 'cardPrepMs')
    batch_fields = ('id', 'chamber', 'wafers', 'start', 'end', 'processStart', 'processEnd', 'recipe')
    lot_fields = ('id', 'key', 'prod', 'wafer', 'complete', 'routeTasks', 'unscheduledReason')

    def fields(item, keys):
        return {key: item[key] for key in keys if key in item}

    selected = result['optimization']
    return {'cpTasks': [fields(task, task_fields) for task in result['cpTasks']],
            'batches': [dict(fields(batch, batch_fields), lots=[fields(lot, ('id', 'key')) for lot in batch['lots']])
                        for batch in result['batches']],
            'lots': [fields(lot, lot_fields) for lot in result['lots']],
            'borrows': result['borrows'], 'pmRecords': result['pmRecords'], 'options': result['options'],
            'selection': {key: selected[key] for key in ('objective', 'selectedTrial', 'selectedPlanStage',
                                                         'selectedPolicy', 'selectedPolicyParameters', 'totalDecodes')}}


def legacy_replay(config_path, run_id, data, options, solve):
    record = load_run(config_path, run_id)
    snapshot = record.get('snapshot') or {}
    if not isinstance(snapshot, dict):
        raise ValueError('旧记录缺少可验证的排程快照，请按生产参数重新排产')
    old = snapshot.get('result') or {}
    previous = snapshot.get('input')
    if (record['report'].get('failed') or (old.get('optimization') or {}).get('version') != 14 or
            not isinstance(previous, dict) or not isinstance(snapshot.get('options'), dict)):
        raise ValueError('旧记录缺少可验证的排程轨迹或运行参数，请按生产参数重新排产')
    if (record['report'].get('inputHash') != digest({'input': previous, 'options': snapshot['options']}) or
            record['report'].get('outputHash') != digest({key: old.get(key) for key in
                                                        ('cpTasks', 'batches', 'lots', 'borrows', 'pmRecords')})):
        raise ValueError('旧记录内容与原保存校验值不一致，请重新排产')
    current = identity(data, options)
    if (identity(previous, snapshot['options'])['inputHash'] != current['inputHash'] or
            identity(previous, snapshot['options'])['optionsHash'] != current['optionsHash'] or
            (old.get('changeovers') or {}).get('inputSha256') != current['solverInputHash']):
        raise PlanConflict('旧记录的输入或生效参数与当前配置不同，请重新排产')
    try:
        expected = fingerprint(_legacy_trace(old))
        old_scores, conflicts = _legacy_scores(record['report'], snapshot, old)
    except (KeyError, AttributeError, TypeError) as error:
        raise ValueError('旧记录只有摘要或轨迹不完整，请重新排产后固定服务器结果') from error
    names = {'plannedWafers': '计划量', 'completedWafers': '预计出片',
             'monthlyChangeovers': '月内换线', 'wholeScheduleChangeovers': '全程换线'}
    if conflicts:
        raise PlanConflict('旧记录保存的指标互相矛盾或格式无效：' + '、'.join(names[key] for key in conflicts))
    candidate = solve(data, options)
    recomputed = _scores(candidate)
    differences = [f'{names[key]}（旧记录 {value:g}，重算 {recomputed[key]:g}）'
                   for key, value in old_scores.items() if value is not None and value != recomputed[key]]
    if differences:
        raise PlanConflict('重算指标与所选旧记录不同：' + '、'.join(differences) + '。原记录未固定')
    if expected != fingerprint(_legacy_trace(candidate)):
        raise PlanConflict('重算与旧记录的轨迹或获选参数不同，旧结果无法核验。请重新排产后选择新的有效结果')
    return record_production_run(config_path, data, options, candidate, '旧记录逐工序核验重算', legacy_id=run_id)
