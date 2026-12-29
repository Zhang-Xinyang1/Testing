"""Local Excel-to-schedule entry point for the frozen XMC CP solver."""
import argparse
import csv
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile
from xml.etree import ElementTree

from build_data import read_workbook, clean_rows
from production_cp import DEFAULT_SEARCH_BUDGET, solve_production
from server_core import build_payload, load_config, norm_key
from testing_v3_capacity import check_capacity, format_infeasibility

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))


def choose_workbook():
    picker = """
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = '选择生产排产工作簿'
$dialog.Filter = 'Excel 工作簿 (*.xlsx)|*.xlsx'
if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    [Console]::WriteLine($dialog.FileName)
}
$dialog.Dispose()
"""
    result = subprocess.run(['powershell.exe', '-NoProfile', '-STA', '-Command', picker],
                            check=True, stdout=subprocess.PIPE, encoding='utf-8')
    return result.stdout.removeprefix('\ufeff').strip()


def check_lot_states(workbook, data, header_row):
    """The frozen solver uses fixed WIP reservations and has no HOLD/DONE inventory states."""
    sheet = data['sheetMap'].get('lots')
    info = next((s for s in data['sheetSummary'] if sheet and norm_key(s['name']) == norm_key(sheet)), None)
    if not info:
        return
    state_names = {'state', 'lotstate', 'lotstatus', '批次状态', '生产状态', '状态'}
    state_col = next((name for name in info['fields'] if norm_key(name) in state_names), None)
    if not state_col:
        return
    table = next(rows for name, rows in read_workbook(workbook) if norm_key(name) == norm_key(sheet))
    _, rows = clean_rows(table[header_row-1:], reject_duplicates=False)
    fixed = {r.get('lotKey') for r in data['wip']}
    mapping = data['fieldMap'].get(sheet, {}).get('release', ['Release Time', 'Release', '放行时间'])
    releases = {norm_key(x) for x in ([mapping] if isinstance(mapping, str) else mapping)}
    for index, row in enumerate(rows):
        state = str(row.get(state_col) or '').strip().upper()
        if not state:
            continue
        lot = data['lots'][index][0]
        if state in ('READY', 'FUTURE', '待产', '未来来料'):
            if not any(value for name, value in row.items() if norm_key(name) in releases):
                raise ValueError(f'{sheet} 的 {lot} 标记为 {state}，请补齐真实放行时间。')
        elif state in ('RUNNING', '在制') and f'LOT-{index+1:06d}' in fixed:
            continue
        else:
            raise ValueError(f'{sheet} 的 {lot} 含状态 {state}。请提供本次待排批次清单，另在“在制”表登记固定占用，并核对对应 MPS。')


def read_input(args, workbook, month):
    cfg = load_config()
    cfg['dataSource'].update(path=str(workbook), displayName=workbook.name, month=month)
    production = getattr(args, 'production', False)
    if production or args.case_v3:
        cfg['scheduling'].update(
            temperatureSetupMinutes=240, bakeBatchWaferLimit=50,
            physicalCardCapacity=True, strictMonthlyCompletion=True, borrowTwoWaferGrace=False,
            waferResume=production or getattr(args, 'wafer_cp', False),
        )
    if args.case_v3:
        cfg['dataSource']['deriveLotsFromMps'] = True
        cfg['scheduling']['constraints'] = []
    if args.ovens is not None:
        cfg['scheduling']['bakeResources'] = {'machines': args.ovens, 'chambers': args.chambers}
    try:
        data = build_payload(config=cfg)
    except ValueError as exc:
        if '请选择实际 BAKE 台数' not in str(exc) or args.ovens is not None or not sys.stdin.isatty():
            raise
        print('设备表缺少 OVEN 设备。请输入本次可用的实际烤箱容量。')
        count = int(input('烤箱台数：').strip())
        chambers = int(input('每炉可用腔数（1–4）：').strip())
        cfg['scheduling']['bakeResources'] = {'machines': count, 'chambers': chambers}
        data = build_payload(config=cfg)
    if data['planIssues']:
        raise ValueError('；'.join(data['planIssues']))
    if production and not args.case_v3 and (data['wip'] or data.get('actuals')):
        raise ValueError('Excel 月初排产入口用于未开工的计划。已有在制或实际完工时，请按 JSON 排产接口提供 asOf 和 Lot 进度。')
    check_lot_states(workbook, data, cfg['dataSource']['headerRow'])
    return data


def local_time(ms):
    if ms is None:
        return ''
    return datetime.fromtimestamp(ms / 1000, CST).isoformat(sep=' ', timespec='milliseconds')[:-6]


def cell(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def save_details(path, schedule):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['批次行键','LotID','产品','片数','工序','配方','机台或炉腔','针卡','炉批',
                         '占用开始（上海时间）','工序开始','工序结束','占用结束'])
        for lot in schedule['lots']:
            for row in lot['routeTasks']:
                values = [lot['key'],lot['id'],lot['prod'],lot['wafer'],row['step'],row.get('recipe'),
                          row.get('machine') or row.get('chamber') or row.get('eqp'),
                          row.get('card'),row.get('batchId'),local_time(row.get('blockStart',row['start'])),
                          local_time(row.get('processStart',row['start'])),local_time(row['end']),
                          local_time(row.get('resourceEnd',row['end']))]
                writer.writerow([cell(value) for value in values])


def save_wafers(path, schedule):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['LotID', 'Lot 内序号', '产品', '工序', '机台', '针卡', '配方', '加工段', '开始', '结束'])
        for lot in schedule['lots']:
            for row in lot['cpTasks']:
                unit = row['timePerWafer'] * 60_000
                segments = row.get('processingSegments') or [
                    dict(start=row['start'], end=row['end'], wafers=row['wafer'])
                ]
                ordinal = lot['wafer'] - row['wafer']
                for index, segment in enumerate(segments, 1):
                    for offset in range(segment['wafers']):
                        ordinal += 1
                        values = [lot['id'], ordinal, lot['prod'], row['step'], row['machine'], row['card'],
                                  row['recipe'], index, local_time(segment['start'] + unit * offset),
                                  local_time(segment['start'] + unit * (offset + 1))]
                        writer.writerow([cell(value) for value in values])


def save_production_checks(directory, schedule):
    plan = schedule['rollingPlan']
    with (directory/'MPS按产品.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['PPN', '月需求片数', '月内完工片数', '缺口片数'])
        for row in plan['mps']:
            writer.writerow([cell(row['ppn']), row['required'], row['completed'],
                             max(0, row['required'] - row['completed'])])
    targets = {}
    for row in schedule['data'].get('weekly', ()):
        if row.get('targetLots') is not None:
            targets[row['week']] = targets.get(row['week'], 0) + row['targetLots']
    with (directory/'周交付.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['周次', '周开始', '周结束（不含）', '参考目标Lot', '完工Lot', '完工片数', '累计完工片数'])
        for row in schedule['weekly']:
            writer.writerow([cell(row['week']), local_time(row['start']), local_time(row['end']),
                             targets.get(row['week']), row['lots'], row['plannedWeek'], row['plannedCum']])
    with (directory/'周预留机时.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['机台组', '周开始', '周结束（不含）', '可用小时', '生产占用小时', '剩余小时'])
        for row in plan['weeklyCapacity']:
            writer.writerow([cell(row['type']), local_time(row['start']), local_time(row['end']),
                             *[round(row[key], 3) for key in ('availableHours', 'scheduledHours', 'remainingHours')]])
    with (directory/'借机与PM.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['编号', '类型', '设备', '开始', '结束', '借机顺延分钟'])
        for kind, rows in (('借机', schedule['borrows']), ('PM', schedule['pmRecords'])):
            for row in rows:
                writer.writerow([cell(row['id']), kind, cell(row['eqp']), local_time(row['start']),
                                 local_time(row['end']), row.get('delay', 0) / 60_000 if kind == '借机' else None])


def main():
    ap = argparse.ArgumentParser(description='导入本机生产 Excel 并执行 CP 排产')
    ap.add_argument('workbook', nargs='?', type=Path)
    ap.add_argument('month', nargs='?', help='计划月份 YYYY-MM')
    ap.add_argument('--search-budget', '--seconds', type=int, default=DEFAULT_SEARCH_BUDGET,
                    help='确定性搜索配额，默认 %(default)s')
    ap.add_argument('--output-dir', type=Path, default=ROOT/'排产结果')
    ap.add_argument('--ovens', type=int)
    ap.add_argument('--chambers', type=int)
    ap.add_argument('--production', action='store_true',
                    help='直接读取实际 Excel 批次，按严格月内生产规则和 CP 逐片模式排程')
    ap.add_argument('--case-v3', action='store_true',
                    help='使用已确认的 Testing v3 口径，按 MPS 生成 Lot 并启用月度硬约束')
    ap.add_argument('--wafer-cp', action='store_true',
                    help='在 Testing v3 口径下允许 CP 在借机和 PM 前后按片同机续做')
    ap.add_argument('--hint', type=Path, help='同一工时和资源口径的完整排程 JSON 或 JSON.gz，仅作求解提示')
    args = ap.parse_args()
    if args.search_budget < 1:
        ap.error('确定性搜索配额必须是正整数')
    rolling = args.production or args.case_v3
    if (args.wafer_cp or args.hint) and not rolling:
        ap.error('--wafer-cp 和 --hint 可用于生产或 Testing v3 模式')
    if (args.ovens is None) != (args.chambers is None):
        ap.error('--ovens 和 --chambers 需同时填写')
    if args.ovens is not None and (args.ovens < 1 or not 1 <= args.chambers <= 4):
        ap.error('烤箱台数必须为正，每炉腔数应为 1 至 4')
    workbook = args.workbook
    if workbook is None:
        picked = choose_workbook()
        if not picked:
            print('已取消选择。')
            return 0
        workbook = Path(picked)
    workbook = workbook.resolve()
    if workbook.suffix.lower() != '.xlsx' or not workbook.is_file():
        raise ValueError('请选择本机存在的 .xlsx 工作簿。旧版 .xls 请在 Excel 中另存为 .xlsx。')
    month = args.month or input('请输入计划月份（YYYY-MM）：').strip()
    print(f'正在导入 {workbook.name}，计划月份 {month}。', flush=True)
    data = read_input(args, workbook, month)
    lots = len(data['lots'])
    wafers = sum(row[3] for row in data['lots'])
    print(f'导入完成：{len(data["mps"])} 个产品，{lots} 个 Lot，共 {wafers:g} 片，在制记录 {len(data["wip"])} 条。', flush=True)
    if data['meta']['lotSizing'] != 'actual':
        print('已按 MPS 生成每批最多 25 片的计划 Lot。', flush=True)
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    if rolling:
        capacity = check_capacity(data)
        if any(row['overloadHours'] > 1e-9 for row in capacity):
            report = dest / f'{month}-{workbook.stem}-产能核对.md'
            report.write_text(format_infeasibility(workbook, month, lots, wafers, capacity,
                                                   actual_lots=data['meta']['lotSizing'] == 'actual'), encoding='utf-8')
            print(f'排产状态 INFEASIBLE。月度产能核对：{report}', flush=True)
            return 2
    hint = None
    if args.hint is not None:
        opener = gzip.open if args.hint.suffix == '.gz' else open
        with opener(args.hint, 'rt', encoding='utf-8-sig') as stream:
            document = json.load(stream)
        hint = document.get('schedule', document)
        if not isinstance(hint, dict):
            raise ValueError('求解提示须包含完整排程对象')
    with tempfile.TemporaryDirectory(dir=dest, prefix='正在排产-') as directory:
        pending = Path(directory)
        print(f'正在使用完整 CP-SAT 模型排产，确定性搜索配额 {args.search_budget}。', flush=True)
        record = solve_production(data, search_budget=args.search_budget, rolling=rolling, hint=hint)
        audit=record.get('productionAudit', {})
        if record['schedule'] is None:
            raise ValueError(f'未获得通过生产校验的排程。求解状态 {record.get("status")}；'
                             f'校验信息 {str(audit)[:500]}。若状态为 UNKNOWN，可增大 --search-budget。')
        with gzip.open(pending/'完整排程.json.gz', 'wt', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, allow_nan=False)
        score=record['score']
        save_details(pending/'排程明细.csv', record['schedule'])
        if rolling:
            save_production_checks(pending, record['schedule'])
        if data.get('waferResume'):
            save_wafers(pending/'CP逐片明细.csv', record['schedule'])
        summary=(f'算法版本　{record["algorithm"]}\n'
                 f'求解状态　{record["status"]}，确定性搜索配额 {args.search_budget}\n'
                 f'{"完整模型已证明各目标按优先级最优。" if record["optimal"] else "已获得可行排程，尚未证明各目标最优。"}\n'
                 f'工作簿　{workbook.name}\n计划月份　{month}\n导入 Lot 数　{lots}\n导入片数　{wafers:g}\n'
                 f'在制记录　{len(data["wip"])}\n月内出片　{score["completedWafers"]}\n'
                 f'月内换线　{score["monthlyChangeovers"]}\n全程换线　{score["wholeChangeovers"]}\n'
                 f'末批完工　{local_time(score["lastLotEndMs"])}\n资源占用结束　{local_time(score["occupiedThroughMs"])}\n'
                 '生产硬约束违规　0\n')
        (pending/'排产摘要.txt').write_text(summary,encoding='utf-8-sig')
        label=f'{month}-{datetime.now().strftime("%Y%m%d-%H%M%S")}-{pending.name.split("-")[-1]}'
        finished=dest/label
        pending.rename(finished)
    print(summary, f'输出目录　{finished}',sep='\n')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError, EOFError,
            subprocess.CalledProcessError) as exc:
        print('排产未完成：',exc,file=sys.stderr)
        sys.exit(1)
