#!/usr/bin/env python3
"""Import, diagnose or solve the demo workbook without a browser."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from diagnostics import inspect_run
from scheduler import run
from server_core import DEFAULT_CONFIG, build_payload, load_config


def main():
    parser = argparse.ArgumentParser(description='独立导入、诊断或求解排程数据')
    parser.add_argument('command', choices=('import', 'diagnose', 'solve'))
    parser.add_argument('--config', type=Path, default=Path(DEFAULT_CONFIG))
    parser.add_argument('--workbook', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--strict', action='store_true')
    parser.add_argument('--algorithm', choices=('ga', 'greedy', 'search'), default='ga')
    parser.add_argument('--objective', choices=('overall-mps', 'product-leximin'), default='overall-mps')
    parser.add_argument('--seed', type=int, default=20261201)
    parser.add_argument('--evaluation-budget', type=int)
    parser.add_argument('--population-size', type=int, default=5)
    parser.add_argument('--no-ga-refinement', action='store_true', help='关闭 GA 末次候选微调，复跑原 GA')
    parser.add_argument('--no-ga-delivery-protection', action='store_true',
                        help='关闭交付保护，复跑上一版 GA')
    parser.add_argument('--ga-dual-reference', action='store_true', help='开启分批投料双参考保护，预算至少为 13')
    parser.add_argument('--ga-month-end-refinement', action='store_true',
                        help='开启分批投料的月末交付试排，双参考时预算至少为 14')
    parser.add_argument('--ga-month-end-cross-policy', action='store_true',
                        help='开启月末双策略保护，含双参考，预算至少为 15')
    parser.add_argument('--ga-month-end-polish', action='store_true',
                        help='开启双策略后试排，至少 16 个候选')
    parser.add_argument('--no-ga-cp-reassignment', action='store_true',
                        help='关闭单道 CP 工序的图重排')
    parser.add_argument('--no-ga-cp-blocks', action='store_true',
                        help='关闭最终诊断回放中的同配方同针卡成组重排，用于对照')
    parser.add_argument('--no-ga-cp-start-refinement', action='store_true',
                        help='保留原 GA 和成组重排，跳过额外的 CP 首工序定向试排')
    parser.add_argument('--ga-cp-cross-platform-exchange', action='store_true', help='在选定方案上试排跨机型联合移机')
    parser.add_argument('--ga-cp-cross-platform-budget', type=int, default=900, help='跨机型联合移机的工序图评估上限')
    parser.add_argument('--ga-cp-iterative-refinement', action='store_true',
                        help='在选定方案上增加第二轮跨型和一轮同机跨段合并')
    parser.add_argument('--ga-cp1-deadline-refinement', action='store_true',
                        help='试排按最晚完工时刻提前 CP1')
    parser.add_argument('--ga-lot-delivery-repair', action='store_true',
                        help='在已采用方案上联合试排欠产批和实际下游瓶颈')
    parser.add_argument('--ga-lot-suffix-card-repair', action='store_true',
                        help='用交付修复的剩余工序图预算，试排后缀、受影响批与合法针卡')
    parser.add_argument('--ga-month-end-baseline-budget', type=int,
                        help='先完整运行指定候选数的参考 GA，再用总预算剩余名额试排')
    parser.add_argument('--changeovers-output', type=Path, help='换线诊断 JSON 导出')
    args = parser.parse_args()

    try:
        config = load_config(args.config)
        if args.workbook:
            config['dataSource']['path'] = str(args.workbook.resolve())
            config['dataSource'].pop('displayName', None)
        data = build_payload(args.config, config=config, allow_partial=not args.strict)
        if args.command == 'import':
            output = data
        else:
            output = {'source': data['meta']['source'],
                      'totalMps': sum(row['mps'] for row in data['mps']),
                      'importDiagnostics': data.get('importDiagnostics'),
                      'planIssues': data['planIssues']}
            if args.command == 'solve':
                cross = args.ga_month_end_cross_policy or args.ga_month_end_polish
                options = {'algorithm': args.algorithm, 'seed': args.seed, 'populationSize': args.population_size,
                           'optimizationObjective': args.objective,
                           'gaRefinement': not args.no_ga_refinement,
                           'gaDeliveryProtection': not args.no_ga_delivery_protection,
                           'gaDualReference': args.ga_dual_reference or cross,
                           'gaMonthEndRefinement': args.ga_month_end_refinement or cross,
                           'gaMonthEndCrossPolicy': cross, 'gaMonthEndPolish': args.ga_month_end_polish,
                           'gaCpReassignment': not args.no_ga_cp_reassignment,
                           'gaCpBlocks': not args.no_ga_cp_blocks,
                           'gaCpCrossPlatformExchange': args.ga_cp_cross_platform_exchange,
                           'gaCpCrossPlatformBudget': args.ga_cp_cross_platform_budget,
                           'gaCpIterativeRefinement': args.ga_cp_iterative_refinement,
                           'gaCp1DeadlineRefinement': args.ga_cp1_deadline_refinement,
                           'gaLotDeliveryRepair': args.ga_lot_delivery_repair or args.ga_lot_suffix_card_repair,
                           'gaLotSuffixCardRepair': args.ga_lot_suffix_card_repair,
                           'gaMonthEndBaselineBudget': args.ga_month_end_baseline_budget}
                if args.no_ga_cp_start_refinement:
                    options['gaCpStartRefinement'] = False
                if args.evaluation_budget is not None:
                    options['evaluationBudget'] = args.evaluation_budget
                elif args.ga_month_end_baseline_budget is not None:
                    options['evaluationBudget'] = args.ga_month_end_baseline_budget + (
                        (2 if cross else 1) + int(args.ga_month_end_polish))
                elif args.ga_month_end_polish:
                    options['evaluationBudget'] = 16
                elif cross:
                    options['evaluationBudget'] = 15
                elif args.ga_month_end_refinement:
                    options['evaluationBudget'] = 14 if args.ga_dual_reference else 13
                elif args.ga_dual_reference:
                    options['evaluationBudget'] = 13
                result = run(data, options)
                if args.changeovers_output:
                    from changeovers import diagnostic_export
                    args.changeovers_output.write_text(json.dumps(diagnostic_export(result),
                        ensure_ascii=False, allow_nan=False, indent=2) + '\n', encoding='utf-8')
                body = {'input': data, 'result': result}
                output.update(result=result, findings=inspect_run(body)[0])
        encoded = json.dumps(output, ensure_ascii=False, allow_nan=False, indent=2)
        if args.output:
            args.output.write_text(encoded + '\n', encoding='utf-8')
        else:
            print(encoded)
    except (OSError, ValueError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
