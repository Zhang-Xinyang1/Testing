"""Web adapter for the bundled XMC-CP production package."""
import gzip
import json
import sys
import tempfile
import threading
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'xmc_cp'
DEFAULT_CONFIG = ROOT / 'config' / 'xmc-cp' / 'config.json'
# The offline package imports its sibling modules by their top-level names.
sys.path[:0] = [str(PACKAGE / 'backend'), str(PACKAGE / 'tools')]

from data_sources import oracle_settings
from diagnostics import history, inspect_run, record_run
from production_cp import ALGORITHM, solve_production
from production_excel_run import check_lot_states
from production_rules import prepare_production
from scheduler import compact_result, input_fingerprint
from server_core import (PRODUCTION_DEFAULTS, build_payload as read_excel, load_config as read_config,
                         read_workbook, remote_source, validate_schedule)
from testing_v3_capacity import check_capacity

# Same switches as 导入Excel排产.cmd --production. They also apply to API submissions.
PRODUCTION = dict(temperatureSetupMinutes=240, bakeBatchWaferLimit=50,
                  physicalCardCapacity=True, strictMonthlyCompletion=True,
                  borrowTwoWaferGrace=False, waferResume=True)
SOLVER_LOCK = threading.Lock()
DEFAULT_SECONDS = 180


def load_config(path=DEFAULT_CONFIG):
    defaults = read_config(PRODUCTION_DEFAULTS)
    cfg = read_config(path)
    for key in ('dataSource', 'fieldMap', 'scheduling'):
        cfg[key] = {**defaults[key], **cfg.get(key, {})}
    cfg['scheduling'].update(PRODUCTION)
    return cfg


def public_config(path):
    cfg = load_config(path)
    return dict(dataSource=cfg['dataSource'], fieldMap=cfg['fieldMap'], scheduling=cfg['scheduling'],
                serverMode=True, production=True, oracle=oracle_settings(cfg.get('oracle')),
                schedulerOptions={'timeLimitSeconds': DEFAULT_SECONDS}, algorithm=ALGORITHM)


def build_payload(path=DEFAULT_CONFIG, config=None):
    cfg = config if config is not None else load_config(path)
    source = dict(cfg['dataSource'])
    name = source.get('path', '')
    if not name or remote_source(name):
        raise ValueError('请选择本机 Excel 工作簿或上传副本')
    workbook = (ROOT / name).resolve()
    source['path'] = str(workbook)
    source['displayName'] = source.get('displayName') or workbook.name
    source.pop('deriveLotsFromMps', None)
    settings = {**cfg.get('scheduling', {}), **PRODUCTION}
    data = read_excel(str(path), config=dict(cfg, dataSource=source, scheduling=settings))
    if data['wip'] or data.get('actuals'):
        raise ValueError('Excel 用于月初待排计划。含在制或完工实绩时，请用 XMC-CP JSON 接口提供 asOf 和 lotProgress。')
    check_lot_states(workbook, data, source.get('headerRow', 1))
    return data


def saved_result(path, key):
    # The bundled result and subsequent runs are reusable only for identical production inputs.
    for directory in (Path(path).parent / 'cp-results', DEFAULT_CONFIG.parent):
        target = directory / (key + '.json.gz')
        if not target.is_file():
            continue
        try:
            with gzip.open(target, 'rt', encoding='utf-8') as stream:
                record = json.load(stream)
            schedule = record['schedule']
            if (record['algorithm'] != ALGORITHM or record['status'] not in ('OPTIMAL', 'FEASIBLE')
                    or record['inputSha256'] != key or input_fingerprint(schedule['data']) != key
                    or record['productionAudit']['hardViolations'] or record['productionAudit']['unscheduledLots']):
                continue
            findings, completed = inspect_run({'input': schedule['data'], 'result': schedule})
            if completed != record['score']['completedWafers'] or any(f['code'].startswith('R') for f in findings):
                continue
            return record
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            continue
    return None


def save_result(path, record):
    directory = Path(path).parent / 'cp-results'
    directory.mkdir(exist_ok=True)
    target = directory / (record['inputSha256'] + '.json.gz')
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
        pending = Path(temp.name)
    try:
        with gzip.open(pending, 'wt', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, allow_nan=False)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)


def schedule(path, data, options, refresh=False):
    seconds = options.get('timeLimitSeconds', DEFAULT_SECONDS)
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0:
        raise ValueError('求解时限须为有限正数')
    data = validate_schedule(dict(data, **PRODUCTION))
    prepared, _ = prepare_production(data)
    key = input_fingerprint(prepared)
    previous = saved_result(path, key)
    if previous and not refresh:
        return previous, True
    overload = [row for row in check_capacity(data) if row['overloadHours'] > 1e-9]
    if overload:
        reason = '、'.join(f"{row['type']} 超出 {row['overloadHours']:.1f} 小时" for row in overload)
        return dict(status='INFEASIBLE', schedule=None, error='月度产能不足，' + reason), False
    if not SOLVER_LOCK.acquire(blocking=False):
        raise ValueError('XMC-CP 正在求解另一份计划，请稍后重试。')
    try:
        # XMC-CP's large-model hint validation needs a wall-clock deadline.
        record = solve_production(data, wall_seconds=seconds, hint=previous['schedule'] if previous else None)
        if record['schedule'] is not None:
            record['runAt'] = datetime.now(timezone.utc).isoformat()
            save_result(path, record)
        return record, False
    finally:
        SOLVER_LOCK.release()


def browser_result(record, cached):
    result = compact_result(record['schedule'])
    for field in ('algorithm', 'engine', 'status', 'optimal', 'score', 'productionAudit', 'inputSha256'):
        result[field] = record[field]
    result['cached'] = cached
    # A weekly reference in Lots cannot be plotted against a wafer count.
    result['weeklyHasTargets'] = any(row.get('target', 0) > 0 for row in record['schedule']['data']['weekly'])
    result['runAt'] = record.get('runAt')
    return result


def status_message(record):
    reason = record.get('error')
    if not reason:
        issues = record.get('appointmentIssues') or record.get('productionAudit', {}).get('hardViolations') or []
        reason = '、'.join(str(item.get('id', '')) + str(item.get('reason') or item.get('detail', ''))
                           for item in issues[:5])
    return reason or {
        'UNKNOWN': '时限内尚未找到可行方案，可在排产设置中增加求解时间。',
        'NOT_RUN': '建模已用尽时限，请在排产设置中增加求解时间。',
        'INFEASIBLE': '当前计划已确认无解，请核对产能、预约和交期。',
        'AUDIT_FAILED': '排程未通过生产硬约束校验。',
    }.get(record['status'], '求解未完成，请检查输入和排产诊断。')
