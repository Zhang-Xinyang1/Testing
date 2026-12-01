#!/usr/bin/env python3
"""Compare greedy/search on the current input under bounded production windows."""
import argparse
import copy
import hashlib
import json
import platform
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from diagnostics import inspect_run
from input_rules import parse_datetime
from optimizer import _whole_schedule_changeovers, objective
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
    parser.add_argument('--compare-prior-ga', action='store_true', help='额外对照关闭交付保护的上一版 GA')
    parser.add_argument('--ga-dual-reference', action='store_true', help='额外运行 GA 双参考模式，预算至少为 13')
    parser.add_argument('--ga-month-end-refinement', action='store_true',
                        help='配对比较 GA 双参考和月末交付试排，预算至少为 14')
    parser.add_argument('--ga-month-end-cross-policy', action='store_true',
                        help='配对比较双参考和月末双策略保护，预算至少为 15')
    parser.add_argument('--ga-month-end-polish', action='store_true', help='额外运行双策略后试排')
    parser.add_argument('--compare-prior-month-end', action='store_true',
                        help='使用相同预算复跑上一版月末试排')
    parser.add_argument('--ga-month-end-baseline-budget', type=int,
                        help='指定试排前完整复跑的双参考 GA 候选数')
    parser.add_argument('--ga-only', action='store_true', help='只运行 GA 及指定的 GA 对照')
    parser.add_argument('--stagger-release', action='store_true', help='按 Lot ID 哈希分散在首 48 小时的九个放行档')
    parser.add_argument('--stagger-release-step-hours', type=int, default=6,
                        help='合成相邻放行档的小时数，全部档位在首 48 小时内')
    parser.add_argument('--evaluation-budget', type=int, default=12)
    parser.add_argument('--seed', type=int, default=20261201)
    parser.add_argument('--output', type=Path, default=ROOT / 'output/算法搜索对比.json')
    args = parser.parse_args()
    if any(day < 1 for day in args.days):
        parser.error('--days 必须是正整数')
    if args.ga_dual_reference and args.evaluation_budget < 13:
        parser.error('--ga-dual-reference 须分配至少 13 个候选')
    if args.ga_month_end_refinement and args.evaluation_budget < 14:
        parser.error('--ga-month-end-refinement 须分配至少 14 个候选')
    if args.ga_month_end_cross_policy and args.evaluation_budget < 15:
        parser.error('--ga-month-end-cross-policy 须分配至少 15 个候选')
    cross = args.ga_month_end_cross_policy or args.ga_month_end_polish
    month_end = args.ga_month_end_refinement or cross
    if args.ga_month_end_polish and args.evaluation_budget < 16:
        parser.error('--ga-month-end-polish 须分配至少 16 个候选')
    if args.compare_prior_month_end and not month_end:
        parser.error('--compare-prior-month-end 须指定至少一种月末试排模式')
    if args.ga_month_end_baseline_budget is not None and (
            not month_end or not 13 <= args.ga_month_end_baseline_budget <= args.evaluation_budget - (
                (2 if cross else 1) + int(args.ga_month_end_polish))):
        parser.error('--ga-month-end-baseline-budget 须至少为 13，且总预算须留出月末试排名额')
    if not 1 <= args.stagger_release_step_hours <= 48:
        parser.error('--stagger-release-step-hours 须为 1 至 48 的整数')
    config = load_config(args.config)
    if args.workbook:
        config['dataSource']['path'] = str(args.workbook.resolve())
        config['dataSource'].pop('displayName', None)
    source = build_payload(args.config, config=config)
    if args.stagger_release:
        start = parse_datetime(source['meta']['start'])
        offsets = range(0, 49, args.stagger_release_step_hours)
        for lot in source['lots']:
            bucket = int(hashlib.sha256(lot[0].encode('utf-8')).hexdigest()[:8], 16) % len(offsets)
            lot[4] = (start + timedelta(hours=offsets[bucket])).isoformat()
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
        'monthEndBaselineBudget': args.ga_month_end_baseline_budget,
        'staggeredRelease': args.stagger_release,
        'staggeredReleaseStepHours': args.stagger_release_step_hours if args.stagger_release else None,
        'cases': [],
    }
    for days in args.days:
        data = copy.deepcopy(source)
        data['meta']['days'] = days
        results = {}
        case = {'days': days}
        policies = []
        if not args.ga_only:
            policies.append(('greedy', 'greedy', False))
            if args.compare_legacy_search:
                policies.append(('legacySearch', 'search', False))
            policies.append(('search', 'search', True))
        if args.compare_baseline_ga:
            policies.append(('baselineGa', 'ga', True))
        if args.compare_prior_ga:
            policies.append(('priorGa', 'ga', True))
        policies.append(('ga', 'ga', True))
        if args.ga_dual_reference or month_end:
            policies.append(('dualGa', 'ga', True))
        if args.ga_month_end_refinement:
            policies.append(('monthEndGa', 'ga', True))
        if args.ga_month_end_cross_policy:
            policies.append(('monthEndCrossGa', 'ga', True))
        if args.compare_prior_month_end:
            policies.append(('priorMonthEndGa', 'ga', True))
        if args.ga_month_end_polish:
            policies.append(('monthEndPolishGa', 'ga', True))
        for label, algorithm, recipe_optimization in policies:
            uses_month_end = label in ('monthEndGa', 'monthEndCrossGa', 'monthEndPolishGa', 'priorMonthEndGa')
            uses_cross = label in ('monthEndCrossGa', 'monthEndPolishGa') or (label == 'priorMonthEndGa' and cross)
            budget = (args.ga_month_end_baseline_budget if label == 'dualGa'
                      and args.ga_month_end_baseline_budget is not None else args.evaluation_budget)
            result = run(data, {'algorithm': algorithm, 'recipeOptimization': recipe_optimization,
                                'evaluationBudget': budget, 'seed': args.seed,
                                'gaRefinement': label != 'baselineGa',
                                'gaDeliveryProtection': label not in ('baselineGa', 'priorGa'),
                                'gaDualReference': label == 'dualGa' or uses_month_end,
                                'gaMonthEndRefinement': uses_month_end,
                                'gaMonthEndCrossPolicy': uses_cross,
                                'gaMonthEndPolish': label == 'monthEndPolishGa',
                                'gaCpReassignment': label != 'priorMonthEndGa',
                                'gaCpBlocks': label not in ('baselineGa', 'priorGa', 'priorMonthEndGa'),
                                'gaMonthEndBaselineBudget': args.ga_month_end_baseline_budget if uses_month_end else None})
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
                                   wholeScheduleChangeovers=_whole_schedule_changeovers(result),
                                   machineChangeovers={m['id']: m['changeoverCount'] for m in result['machines']},
                                   decodes=result['optimization']['decodes'],
                                   budget=result['optimization']['evaluationBudget'],
                                   seed=result['optimization']['seed'],
                                   convergence=result['optimization']['convergence'],
                                   runMs=result['runMs'],
                                   evaluations=result['optimization']['evaluations'],
                                   selectedPolicy=result['optimization']['selectedPolicy'],
                                   deliveryComparison=result['optimization']['deliveryComparison'],
                                   monthEndComparison=result['optimization']['monthEndComparison'],
                                   monthEndBudget=result['optimization']['monthEndBudget'],
                                   monthEndPolishComparison=result['optimization']['monthEndPolishComparison'],
                                   cpReassignment=result['optimization']['cpReassignment'],
                                   cpGraphEvaluations=result['optimization']['cpGraphEvaluations'],
                                   productPredictions={p['ppn']: p['predicted'] for p in result['productStats']},
                                   ruleViolations=0)
            print('%dd %s: %d wafer, min %.2f%%, %d changeovers, %d ms' % (
                days, label, case[label]['completedWafers'], case[label]['minProductRate'] * 100,
                case[label]['changeovers'], result['runMs']), flush=True)
        if not args.ga_only:
            assert objective(results['search']) >= objective(results['greedy'])
            case['waferGain'] = case['search']['completedWafers'] - case['greedy']['completedWafers']
        for label, result in results.items():
            case[label + 'Trials'] = result['trials']
            assert case[label]['inputSha256'] == case['ga']['inputSha256']
        for label in ('baselineGa', 'priorGa'):
            if label not in case:
                continue
            reference = case[label]['productPredictions']
            for candidate in ('ga', 'dualGa'):
                if candidate not in case:
                    continue
                case[candidate + 'Vs' + label[0].upper() + label[1:]] = {
                    p: qty - reference[p] for p, qty in case[candidate]['productPredictions'].items()}
        for candidate in ('monthEndGa', 'monthEndCrossGa', 'monthEndPolishGa'):
            if candidate not in case:
                continue
            for label in ('dualGa', 'search', 'priorMonthEndGa'):
                if label not in case:
                    continue
                reference = case[label]['productPredictions']
                case[candidate + 'Vs' + label[0].upper() + label[1:]] = {
                    p: qty - reference[p] for p, qty in case[candidate]['productPredictions'].items()}
        report['cases'].append(case)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(args.output)


if __name__ == '__main__':
    main()
