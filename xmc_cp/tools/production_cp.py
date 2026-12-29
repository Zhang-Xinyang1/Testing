"""Run the full CP-SAT production model with a repeatable search budget."""

import argparse
import gzip
import json
from math import isfinite
from pathlib import Path
import sys

from diagnostics import inspect_run, ms
from exact_scheduler import solve_exact
from input_rules import base_ppn, row_key
from production_input import adapt_input
from production_rules import WEEKLY_RESERVE, historical_wafers
from scheduler import DAY, HOUR, merge_mps

ALGORITHM = 'xmc-cp-rolling-20261212-r3'
LEGACY_ALGORITHM = 'xmc-cp-full-20261212-r3'
DEFAULT_SEARCH_BUDGET = 180


def _open(path, mode):
    opener = gzip.open if path.suffix == '.gz' else open
    return opener(path, mode, encoding='utf-8-sig' if mode == 'rt' else 'utf-8')


def _read(path):
    with _open(path, 'rt') as stream:
        return json.load(stream)


def _audit_rolling(schedule, hard):
    data = schedule['data']
    plan = schedule['rollingPlan']
    as_of = plan['asOf']
    totals = historical_wafers(data, schedule['start'], as_of)
    demands = merge_mps(data.get('mps'))
    lots = {lot['key']: lot for lot in schedule['lots']}
    for index, source in enumerate(data.get('lots') or []):
        lot = lots.get(row_key(index))
        if lot is None or lot['complete'] is None:
            hard.append(dict(code='R12', detail=f'Lot {source[0]} 缺少完整排程或进度'))
            continue
        complete = lot['complete']
        if data.get('strictMonthlyCompletion') and complete >= schedule['monthEnd']:
            hard.append(dict(code='R12', detail=f'Lot {source[0]} 跨月完成'))
        due = source[9] if len(source) > 9 else source[7]
        cutoff = ms(due)
        if (complete >= cutoff + DAY if ':' not in str(due) else complete > cutoff):
            hard.append(dict(code='R12', detail=f'Lot {source[0]} 未按截止时间完成'))
        if schedule['start'] <= complete < schedule['monthEnd']:
            product = base_ppn(lot['prod'])
            totals[product] = totals.get(product, 0) + lot['wafer']
        for task in lot['routeTasks']:
            if task['step'] != 'QTIME1' and task.get('blockStart', task['start']) < as_of:
                hard.append(dict(code='R12', detail=f'Lot {source[0]} 的待排工序早于重排时刻'))
                break
    plan['mps'] = [dict(ppn=row['ppn'], required=row['mps'], completed=totals.get(row['ppn'], 0)) for row in demands]
    for row in plan['mps']:
        if row['completed'] < row['required']:
            hard.append(dict(code='R13', detail=f"产品 {row['ppn']} 未达到 MPS"))
    if not plan['emergency']:
        for row in plan['weeklyCapacity']:
            if row['remainingHours'] < min(row['availableHours'], WEEKLY_RESERVE / HOUR) - 1e-9:
                hard.append(dict(code='R14', detail=f"机台组 {row['type']} 周预留不足"))


def solve_production(data, options=None, *, search_budget=DEFAULT_SEARCH_BUDGET, rolling=True, input_map=None,
                     hint=None, wall_seconds=None, workers=1, progress=None):
    if rolling:
        data = adapt_input(data, input_map)
    settings = {'seed': 0, 'borrowTwoWaferGrace': data.get('borrowTwoWaferGrace', False)}
    settings.update(options or {})
    result = solve_exact(data, settings, deterministic_time=search_budget if wall_seconds is None else None,
                         wall_seconds=wall_seconds, workers=workers, production_rules=rolling, hint=hint,
                         solver_presolve=False if data.get('waferResume') and hint else None, progress=progress)
    result['algorithm'] = ALGORITHM if rolling else LEGACY_ALGORITHM
    result['seed'] = settings['seed']
    schedule = result['schedule']
    if schedule is None:
        result['status'] = result['stages'][-1]['status'] if result['stages'] else 'NOT_RUN'
        return result

    findings, wafers = inspect_run(dict(input=schedule['data'] if rolling else data, result=schedule))
    hard = [row for row in findings if row['code'].startswith('R')]
    completed, monthly, whole, last, occupied = result['rank']
    unscheduled = schedule['metrics']['unscheduledLots']
    result['productionAudit'] = dict(completedWafers=wafers, hardViolations=hard, unscheduledLots=unscheduled)
    if rolling:
        _audit_rolling(schedule, hard)
    if hard or wafers != completed or unscheduled:
        result.update(status='AUDIT_FAILED', schedule=None)
        return result
    result['score'] = dict(completedWafers=completed, monthlyChangeovers=-monthly,
                           wholeChangeovers=-whole, lastLotEndMs=-last, occupiedThroughMs=-occupied)
    if data.get('waferResume'):
        result['score']['splitCpOperations'] = sum(1 for row in schedule['cpTasks'] if row.get('processingSegments'))
    if data.get('strictMonthlyCompletion') and -occupied >= schedule['monthEnd']:
        hard.append(dict(code='R12', detail='生产资源跨月占用'))
        result.update(status='AUDIT_FAILED', schedule=None)
        return result
    result['status'] = 'OPTIMAL' if result['optimal'] else 'FEASIBLE'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--options', type=Path)
    parser.add_argument('--input-map', type=Path, help='外部 JSON 字段映射文件')
    parser.add_argument('--search-budget', type=float, default=DEFAULT_SEARCH_BUDGET)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if not isfinite(args.search_budget) or args.search_budget <= 0:
        parser.error('确定性搜索配额须为正且有限')
    payload = _read(args.input)
    options = _read(args.options) if args.options else payload.get('options', {})
    input_map = _read(args.input_map) if args.input_map else options.get('inputMap', payload.get('inputMap'))
    result = solve_production(payload.get('input', payload), options, search_budget=args.search_budget, input_map=input_map)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with _open(args.out, 'wt') as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False,
                  indent=None if args.out.suffix == '.gz' else 2)
    if result['schedule'] is None:
        print(f'排产未完成：{result["status"]}。{result.get("productionAudit", "")}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError) as exc:
        print(f'排产未完成：{exc}', file=sys.stderr)
        sys.exit(1)
