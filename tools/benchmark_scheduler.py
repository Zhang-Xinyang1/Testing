#!/usr/bin/env python3
"""Compare greedy/search on the current input under bounded production windows."""
import argparse
import copy
import hashlib
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from diagnostics import inspect_run
from optimizer import objective
from scheduler import run
from server_core import DEFAULT_CONFIG, build_payload, load_config


def main():
    parser = argparse.ArgumentParser(description='比较原贪心和多起点局部搜索')
    parser.add_argument('--days', nargs='+', type=int, default=[30, 10, 7])
    parser.add_argument('--config', type=Path, default=Path(DEFAULT_CONFIG))
    parser.add_argument('--workbook', type=Path)
    parser.add_argument('--compare-legacy-search', action='store_true',
                        help='额外重跑禁用 Recipe 连排的旧派工')
    parser.add_argument('--compare-baseline-ga', action='store_true', help='额外对照关闭末次候选微调的原 GA')
    parser.add_argument('--evaluation-budget', type=int, default=12)
    parser.add_argument('--seed', type=int, default=20261201)
    parser.add_argument('--output', type=Path, default=ROOT / 'output/算法搜索对比.json')
    args = parser.parse_args()
    if any(day < 1 for day in args.days):
        parser.error('--days 必须是正整数')
    config = load_config(args.config)
    if args.workbook:
        config['dataSource']['path'] = str(args.workbook.resolve())
        config['dataSource'].pop('displayName', None)
    source = build_payload(args.config, config=config)
    digest_input = copy.deepcopy(source)
    digest_input['meta'].pop('loadedAt', None)
    report = {
        'source': source['meta']['source'], 'python': platform.python_version(),
        'inputSha256': hashlib.sha256(json.dumps(
            digest_input, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest(),
        'note': '缩短统计窗口的压力测试；路线、Lot、资源、PM、借机保留原输入。',
        'scale': {'products': len(source['mps']),
                  'wafers': sum(m['mps'] for m in source['mps']),
                  'cpMachines': sum('OVEN' not in m['type'] for m in source['eqp']),
                  'ovens': source['bakeResources']['machines'],
                  'chambersPerOven': source['bakeResources']['chambers'],
                  'recipes': len(source['recipes']), 'flowPrefixes': len(source['flows']),
                  'pm': len(source['pm']), 'borrow': len(source['borrow']),
                  'constraints': len(source['constraints'])},
        'evaluationBudget': args.evaluation_budget, 'seed': args.seed,
        'cases': [],
    }
    for days in args.days:
        data = copy.deepcopy(source)
        data['meta']['days'] = days
        results = {}
        case = {'days': days}
        policies = [('greedy', 'greedy', False)]
        if args.compare_legacy_search:
            policies.append(('legacySearch', 'search', False))
        if args.compare_baseline_ga:
            policies.append(('baselineGa', 'ga', True))
        policies.extend([('search', 'search', True), ('ga', 'ga', True)])
        for label, algorithm, recipe_optimization in policies:
            result = run(data, {'algorithm': algorithm, 'recipeOptimization': recipe_optimization,
                                'evaluationBudget': args.evaluation_budget, 'seed': args.seed,
                                'gaRefinement': label != 'baselineGa'})
            findings, _ = inspect_run({'input': data, 'result': result})
            violations = [finding for finding in findings if finding['code'].startswith('R')]
            if violations:
                raise AssertionError(violations)
            results[label] = result
            case[label] = dict(result['optimization']['selected'],
                                   cardSetups=result['metrics']['setups'],
                                   canceledBorrow=result['metrics']['borrowCanceled'],
                                   plannedWafers=result['metrics']['totalWafers'],
                                   attainment=result['metrics']['completionRate'],
                                   inputSha256=result['changeovers']['inputSha256'],
                                   categories=result['changeovers']['categories'],
                                   machineChangeovers={m['id']: m['changeoverCount'] for m in result['machines']},
                                   decodes=result['optimization']['decodes'],
                                   budget=result['optimization']['evaluationBudget'],
                                   seed=result['optimization']['seed'],
                                   convergence=result['optimization']['convergence'],
                                   runMs=result['runMs'],
                                   evaluations=result['optimization']['evaluations'],
                                   selectedPolicy=result['optimization']['selectedPolicy'],
                                   ruleViolations=0)
            print('%dd %s: %d wafer, min %.2f%%, %d changeovers, %d ms' % (
                days, label, case[label]['completedWafers'], case[label]['minProductRate'] * 100,
                case[label]['changeovers'], result['runMs']), flush=True)
        assert objective(results['search']) >= objective(results['greedy'])
        case['waferGain'] = case['search']['completedWafers'] - case['greedy']['completedWafers']
        case['searchTrials'] = results['search']['trials']
        case['gaTrials'] = results['ga']['trials']
        if args.compare_baseline_ga:
            case['baselineGaTrials'] = results['baselineGa']['trials']
            assert results['baselineGa']['changeovers']['inputSha256'] == results['ga']['changeovers']['inputSha256']
        assert results['search']['changeovers']['inputSha256'] == results['ga']['changeovers']['inputSha256']
        report['cases'].append(case)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(args.output)


if __name__ == '__main__':
    main()
