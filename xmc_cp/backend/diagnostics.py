"""Offline run records and independent checks. No outbound network or export."""
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from server_core import merge_mps
from scheduler import DAY, calendar_snapshot, cp_occupied_spans, is_plan_time, local_day
from platforms import card_type_allows, dedicated_card_types, normalize_platforms, split_platforms
from input_rules import identifier, parse_datetime, resolve_wip, row_key
from changeovers import CHANGE_TYPES, transition
from borrow_rules import HOUR, grace_evidence, observed_cp_task, observed_lots, scheduled_cp_matches_source

VERSION = 'diag-6-pdf-ga'
LOCK = threading.Lock()
CATALOG = {
    'R01': ('机台重叠', '已确认', '查看冲突时段，核对资源占用。'),
    'R02': ('针卡重叠', '已确认', '查看同卡任务，核对安装与释放时间。'),
    'R03': ('工序顺序异常', '已确认', '检查 CP、BAKE 和 QTIME 的衔接。'),
    'R04': ('PM 越窗', '已确认', '检查维护窗口和连续时长。'),
    'R05': ('借机冲突', '已确认', '避开 PM、在制占用和其他借机。'),
    'R06': ('在制被重排', '已确认', '在制 Lot 应整批排除。'),
    'R07': ('BAKE 超容量', '已确认', '每腔每批不超过 4 lot，Recipe 一致。'),
    'R08': ('禁加工或资源资格异常', '已确认', '核对 RUN、机台组、候选针卡和禁加工规则。'),
    'R09': ('BAKE 时间异常', '已确认', '升温 2h、Recipe 加工 24h、降温 2h；加工结束放行 Lot，降温结束释放腔体。'),
    'R10': ('换卡计时异常', '已确认', '核对初始针卡、在制释放后的针卡类型和拆装时长。'),
    'C03': ('输入有排除项', '已确认', '查看原始 MPS、排除片数、订单与 Lot 明细。'),
    'C04': ('借机未安排', '已确认', '查看取消原因和原机台备选时段。'),
    'R11': ('换线计数异常', '已确认', '核对月内加工顺序、完整 Recipe 和针卡。'),
    'C01': ('无可用资源', '待核查', '核对工艺、机台 TYPE 和候选针卡。'),
    'C02': ('RUN 缺快照', '已确认', '补充在制资源占用和预计释放时间。'),
    'P01': ('月度未达成', '已确认', '当前方案存在缺口，不等于已证明无解。'),
    'P02': ('完成量下降', '待核查', '比较输入及策略变化，不能直接认定算法错误。'),
    'S01': ('排产失败', '待核查', '在内网页面查看错误详情。'),
    'S02': ('排产耗时较长', '已确认', '检查输入规模、搜索次数和后端负载。'),
    'S03': ('重复运行结果变化', '待核查', '相同输入与策略产生不同任务，请检查确定性。'),
}


def ms(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    if not value:
        return None
    return parse_datetime(value).timestamp() * 1000


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def inspect_run(body):
    data, result = body['input'], body.get('result') or {}
    findings = {}
    def add(code, detail):
        entry = findings.setdefault(code, {'code': code, 'title': CATALOG[code][0],
            'certainty': CATALOG[code][1], 'action': CATALOG[code][2], 'count': 0, 'details': []})
        entry['count'] += 1
        if len(entry['details']) < 20:
            entry['details'].append(detail)
    if body.get('error'):
        add('S01', str(body['error'])[:3000])
        return list(findings.values()), None
    data = normalize_platforms(data)
    restrictions = dedicated_card_types(data)
    mps_rows = merge_mps(data.get('mps', []))
    tasks, batches = result.get('cpTasks', []), result.get('batches', [])
    wip = data.get('wip', [])
    if 'lots' in data:
        wip = resolve_wip(data)
    excluded_keys = {w['lotKey'] for w in wip if w.get('lotKey')}
    import_report = result.get('importDiagnostics') or data.get('importDiagnostics') or {}
    excluded_keys.update(row['lotKey'] for row in import_report.get('excludedLots', []))
    progress = {row['lotKey']: row for row in data.get('lotProgress', ())} if result.get('rollingPlan') else {}
    for row in import_report.get('excludedOrders', []) + import_report.get('excludedLots', []):
        add('C03', (row.get('lotId') or row['ppn']) + '：' + '；'.join(row['reasons']))
    for warning in import_report.get('warnings', []):
        add('C03', warning)
    excluded_ids = {w['lotId'] for w in wip
                    if not w.get('lotKey') or sum(r[0] == w['lotId'] for r in data.get('lots', [])) == 1}
    def excluded(lot_id, key=None):
        return key not in progress and (key in excluded_keys or lot_id in excluded_ids)
    calendar = {}
    def reserve(key, start, end, label, kind):
        if start is None or end is None or end <= start:
            return
        calendar.setdefault(key, []).append((start, end, label, kind))
    def overlaps(key, entries):
        active = []
        for item in sorted(entries):
            active = [other for other in active if other[1] > item[0]]
            for other in active:
                # Multiple WIP lots in a BAKE batch share one occupied interval.
                if item[3] == other[3] == 'wip' and key.startswith('chamber:') and item[:2] == other[:2]:
                    continue
                code = 'R02' if key.startswith('card:') else 'R05' if 'borrow' in (item[3], other[3]) else 'R01'
                add(code, '%s：%s / %s' % (key, other[2], item[2]))
            active.append(item)
    eqps = {e['id']: e for e in data.get('eqp', [])}
    for w in wip:
        resource = w.get('chamber') or w.get('eqp')
        if resource:
            prefix = 'chamber:' if w.get('chamber') else 'machine:'
            reserve(prefix + resource, ms(w['start']), ms(w['end']), w['lotId'], 'wip')
        card = w.get('card') or eqps.get(w.get('eqp'), {}).get('card')
        if w.get('card') and not w.get('cardInferred') and not w.get('chamber') and not card_type_allows(
                restrictions, card, eqps.get(w.get('eqp'), {}).get('type')):
            add('R08', w['lotId'] + ' / 在制实装针卡与明确 TYPE 声明冲突')
        if data.get('physicalCardCapacity') and card and resource and not w.get('chamber'):
            reserve('card:' + card, ms(w['start']), ms(w['end']), w['lotId'], 'wip')
    def lot_key(lot):
        return lot.get('key') or lot.get('id')
    lot_products={lot_key(l):l['prod'] for l in result.get('lots', [])}
    id_products={}
    for item in result.get('lots', []):
        id_products.setdefault(item['id'], item['prod'])
    products={m['ppn']:m for m in mps_rows}
    releases={}
    wafer_by_lot={}
    platforms_by_key = {}
    for index, row in enumerate(data.get('lots', [])):
        key=row_key(index)
        releases[key]=row[4]
        wafer_by_lot[key]=row[3]
        platforms_by_key[key] = split_platforms(row[2])
        # Fallback for results produced before unique row keys existed.
        releases.setdefault(row[0], row[4])
        wafer_by_lot.setdefault(row[0], row[3])
    by_lot = {}
    resume_calendar = defaultdict(list)
    for reservation in result.get('borrows', ()):
        if reservation.get('status') != 'cancel':
            resume_calendar[reservation['eqp']].append((reservation['start'], reservation['end']))
    for reservation in result.get('pmRecords', ()):
        for eqp in reservation['resources']:
            resume_calendar[eqp].append((reservation['start'], reservation['end']))
    for t in tasks:
        start, end = t.get('blockStart', t['start']), t['end']
        if excluded(t['lotId'], t.get('lotKey')):
            add('R06', t['lotId'])
        for begin, finish in cp_occupied_spans(t):
            reserve('machine:' + t['machine'], begin, finish, t['lotId'] + '/' + t['step'], 'cp')
        if data.get('physicalCardCapacity') and t.get('card'):
            reserve('card:' + t['card'], start, end, t['lotId'] + '/' + t['step'], 'cp')
        machine=eqps.get(t['machine'], {})
        task_key=t.get('lotKey') or t['lotId']
        product=products.get(t.get('prod') or lot_products.get(task_key) or id_products.get(t['lotId']))
        allowed=platforms_by_key.get(task_key, split_platforms(product.get('platform', '')) if product else [])
        cards=next((r['cards'] for r in data.get('recipes', []) if r['recipe']==t.get('recipe')), [])
        denied=any(c['eqp']==t['machine'] and c['recipe']==t.get('recipe') for c in data.get('constraints', []))
        snapshot = progress.get(task_key, {})
        active = snapshot.get('active') or {}
        resumed = (active.get('status') == 'INTERRUPTED' and active.get('recoverAt')
                   and identifier(active.get('eqp')) == t['machine']
                   and snapshot['completedOperations'] == t.get('opIndex')
                   and start >= ms(active['recoverAt']))
        if ((machine.get('status') != 'RUN' and not resumed) or (allowed and machine.get('type') not in allowed) or
                (cards and t['card'] not in cards) or denied or not card_type_allows(restrictions, t['card'], machine.get('type'))):
            add('R08', t['lotId']+'/'+t['step'])
        by_lot.setdefault(task_key, []).append(t)
    for eqp_id, machine in eqps.items():
        installed, recipe = machine.get('card'), machine.get('recipe')
        empty = machine.get('cardEmpty', False)
        changes = [(ms(w['end']), 0, w) for w in wip if w.get('eqp') == eqp_id
                   and not w.get('chamber') and ms(w['end']) >= ms(data['meta']['start'])]
        changes += [(t['blockStart'], 1, t) for t in tasks
                    if t['machine'] == eqp_id and 'blockStart' in t]
        for _, kind, item in sorted(changes, key=lambda change: change[:2]):
            if kind == 0:
                installed, recipe = (None if item.get('cardInferred') else item.get('card')), item.get('recipe')
            else:
                category, recipe_minutes, card_minutes = transition(
                    recipe, installed, item['recipe'], item['card'], data.get('cardSetupMinutes') or {}, empty,
                    temperature_minutes=data.get('temperatureSetupMinutes'), uniform=data.get('_uniformChangeover', False))
                expected = (recipe_minutes + card_minutes) * 60000
                parts = {'recipePrepMs': recipe_minutes * 60000, 'cardPrepMs': card_minutes * 60000,
                         'setupCategory': category}
                bad_parts = any(item[key] != value for key, value in parts.items() if key in item)
                # Historical snapshots have a different PDF-preparation contract.
                if 'setupCategory' in item and (bad_parts or abs(item['start'] - item['blockStart'] - expected) > 0.01):
                    add('R10', item['lotId'] + '/' + item['step'])
                installed, recipe = item['card'], item['recipe']
            empty = False
    for steps in by_lot.values():
        steps.sort(key=lambda task: task.get('opIndex', task['start']))
        for a, b in zip(steps, steps[1:]):
            if b['start'] < a['end']:
                add('R03', steps[0]['lotId'])
    for b in batches:
        if len(b['lots']) > 4 or b.get('wafers', 0) > data.get('bakeBatchWaferLimit', float('inf')):
            add('R07', b['id'])
        reserve('chamber:' + b['chamber'], b['start'], b['end'], b['id'], 'bake')
        if (b.get('processStart', 0)-b['start'] != 7200000 or b.get('processEnd', 0)-b.get('processStart', 0) != 86400000 or b['end']-b.get('processEnd', 0) != 7200000):
            add('R09', b['id'])
        for item in b['lots']:
            lid = item['id'] if isinstance(item, dict) else item
            if excluded(lid, item.get('key') if isinstance(item, dict) else None):
                add('R06', lid)
            if result.get('rollingPlan') and isinstance(item, dict):
                members = [task for task in item['routeTasks'] if task.get('batchId') == b['id']]
                if (len(members) != 1 or members[0]['recipe'] != b['recipe']
                        or members[0]['chamber'] != b['chamber'] or members[0]['end'] != b['release']):
                    add('R07', b['id'] + '：炉批与 Lot 工序不一致')
    if plan := result.get('rollingPlan'):
        from exact_calendar import production_appointment_windows
        for kind, records, prefix, code in (('pm', result.get('pmRecords', []), 'PM', 'R04'),
                                             ('borrow', result.get('borrows', []), 'BR', 'R05')):
            appointments = {row['id']: row for row in records}
            cancelled = Counter(row['id'] for row in plan.get('cancelledAppointments', []) if row['kind'] == kind)
            expected = set()
            for index, request in enumerate(data.get(kind) or [], 1):
                key = str(request.get('id') or f'{prefix}-{index:02d}')
                if request.get('cancelled'):
                    if cancelled.pop(key, 0) != 1 or key in appointments:
                        add(code, key + '：人工取消记录不一致')
                    continue
                expected.add(key)
                row = appointments.get(key)
                if (row is None or row.get('status') == 'cancel' or row['eqp'] != request['eqp']
                        or abs(row['end'] - row['start'] - request['hours'] * HOUR) > 0.01):
                    add(code, key + '：缺少预约或预约设备、时长不符')
                    continue
                if request.get('executed'):
                    if row['start'] != ms(request.get('actualStart') or request.get('start')):
                        add(code, key + '：已执行预约时段被改变')
                elif not any(first <= row['start'] <= last for first, last in
                             production_appointment_windows(kind, request, plan['asOf'])):
                    add(code, key + '：快照后预约开始时间越窗')
            if expected != appointments.keys() or len(records) != len(appointments) or cancelled:
                add(code, '预约或取消清单与输入不一致')
    for p in result.get('pmRecords', []):
        fixed = p.get('fixed', False)
        if (not plan and (p['start'] < local_day(ms(p['early'])) or p['end'] > local_day(ms(p['over'])) + DAY
                or ('fixed' in p and not fixed and not is_plan_time(p['start'])))):
            add('R04', p['id'])
        for resource in p['resources']:
            reserve(('machine:' if resource in eqps and 'OVEN' not in eqps[resource]['type'].upper() else 'chamber:') + resource,
                    p['start'], p['end'], p['id'], 'pm')
    borrow_inputs = {} if plan else {f'BR-{i:02d}': row for i, row in enumerate(data.get('borrow', ()), 1)}
    cp_by_key = {(task.get('lotKey'), task.get('opIndex')): task for task in tasks}
    source_lots = observed_lots(data)
    wip_by_key = {task['lotKey']: task for task in wip if task.get('lotKey')}
    borrow_rows = result.get('borrows', [])
    observed_ids = Counter(row['id'] for row in borrow_rows)
    for key, source in borrow_inputs.items():
        if source.get('executed') and not observed_ids.get(key):
            add('R05', key + '：缺少已执行借机')
    for key, count in observed_ids.items():
        if count > 1:
            add('R05', key + '：借机编号重复')
    nominal_records = {}
    if any(row.get('grace') is not None for row in borrow_rows):
        try:
            nominal_rows, issues = calendar_snapshot(dict(data, wip=wip))
            if not issues:
                nominal_records = {row['id']: row for row in nominal_rows}
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
    for b in borrow_rows:
        source = borrow_inputs.get(b['id'], {})
        if b['status'] == 'cancel':
            add('C04', b['id'] + '：' + b.get('reason', '未执行'))
            if source.get('executed'):
                add('R05', b['id'] + '：已执行借机未保留')
        else:
            request = b.get('req') or {}
            if b.get('grace') is not None:
                witness = b['grace']
                expected = None
                if isinstance(witness, dict) and source and source == request and source['eqp'] == b['eqp']:
                    key = witness.get('lotKey')
                    if witness.get('evidenceSource') == 'fixed-wip' and key in wip_by_key:
                        task = observed_cp_task(wip_by_key[key], source_lots.get(key), data.get('flows', {}))
                    else:
                        task = cp_by_key.get((key, witness.get('opIndex')))
                        if task and not scheduled_cp_matches_source(task, source_lots.get(key), data.get('flows', {})):
                            task = None
                    nominal, nominal_end = witness.get('nominalStart'), witness.get('nominalEnd')
                    original = nominal_records.get(b['id'], {})
                    original_window = (original.get('start'), original.get('end'))
                    if (original.get('status') == 'cancel' and source.get('start') and
                            witness.get('evidenceSource') == 'fixed-wip'):
                        start = ms(source['start'])
                        original_window = (start, start + source['hours'] * HOUR)
                    if (task and original_window == (nominal, nominal_end) and
                            all(type(value) in (int, float) and math.isfinite(value) for value in (nominal, nominal_end))):
                        expected = grace_evidence(b, task, nominal, nominal_end, task['start'], task['end'])
                if (expected is None or witness != expected or not result.get('options', {}).get('borrowTwoWaferGrace') or
                        b['status'] != 'delayed' or b['start'] != expected['actualStart'] or b['end'] != expected['actualEnd'] or
                        b.get('duration') != request['hours'] * HOUR or b.get('delay') != b['start'] - expected['nominalStart']):
                    add('R05', b['id'] + '：两片例外与原预约或纯加工证据不符')
            elif request and not plan:
                fixed = request.get('start')
                if fixed and b['start'] != ms(fixed):
                    add('R05', b['id'] + '：指定开始时间被移动')
                if not fixed and (not is_plan_time(b['start'])
                                  or local_day(b['start']) != local_day(ms(request['date']))):
                    add('R05', b['id'] + '：开始时间越窗')
            if not plan and source.get('executed') and (source['eqp'] != b['eqp'] or b['start'] != ms(source['start']) or
                                            b['end'] != ms(source['start']) + source['hours'] * HOUR):
                add('R05', b['id'] + '：已执行借机时段被改变')
            reserve('machine:' + b['eqp'], b['start'], b['end'], b['id'], 'borrow')
    for row in data.get('downtime', []):
        resource = 'machine:' + row['eqp']
        start, end = ms(row['start']), ms(row['end'])
        for other_start, other_end, label, kind in calendar.get(resource, []):
            if start < other_end and end > other_start:
                add('R01', '%s 宕机与 %s %s 冲突' % (row['eqp'], kind, label))
    for key, entries in calendar.items():
        overlaps(key, entries)
    completed = {}
    month_end = ms(data['meta']['start']) + data['meta']['days'] * 86400000
    report = result.get('changeovers')
    if report:
        def event_lot_key(item):
            return item.get('lotKey') or item.get('lotId') or item.get('id')

        by_equipment = defaultdict(list)
        start = ms(data['meta']['start'])
        instant_key = 'blockStart' if result.get('rollingPlan') else 'start'
        for task in tasks:
            by_equipment[task['machine']].append(
                (task.get(instant_key, task['start']), task['recipe'], task['card'], event_lot_key(task)))
        for w in wip:
            if not w.get('chamber') and w.get('eqp') and ms(w['end']) >= start:
                card = w.get('card') if not w.get('cardInferred') else None
                by_equipment[w['eqp']].append((ms(w['start']), w.get('recipe'), card, event_lot_key(w)))
        counted_events = defaultdict(list)
        for event in report.get('events', []):
            if event['counted']:
                counted_events[event['machine']].append(
                    (event['start'], event['category'], event_lot_key(event['after'])))
        total = dict.fromkeys(CHANGE_TYPES, 0)
        reported_machines = {machine['id']: machine for machine in result.get('machines', [])}
        for eqp, equipment in eqps.items():
            if 'OVEN' in equipment['type']:
                continue
            expected = []
            previous = (equipment.get('recipe'), equipment.get('card')) if result.get('rollingPlan') else None
            counts = dict.fromkeys(CHANGE_TYPES, 0)
            for instant, recipe, card, key in sorted(by_equipment[eqp], key=lambda op: op[0]):
                if start <= instant < month_end and previous:
                    recipe_diff = recipe and previous[0] and recipe != previous[0]
                    card_diff = card and previous[1] and card != previous[1]
                    if recipe_diff or card_diff:
                        if all((*previous, recipe, card)):
                            category = ('recipe-and-card' if recipe_diff and card_diff else
                                        'recipe-only' if recipe_diff else 'card-only')
                        else:
                            category = 'unclassified'
                        expected.append((instant, category, key))
                        counts[category] += 1
                        total[category] += 1
                previous = recipe, card
            machine = reported_machines.get(eqp, {})
            if (counted_events[eqp] != expected or machine.get('changeoverCounts') != counts
                    or machine.get('changeoverCount') != sum(counts.values())):
                add('R11', eqp)
        reported_total = sum(len(items) for items in counted_events.values())
        if (report['categories'] != total or report['total'] != sum(total.values())
                or report['total'] != reported_total
                or result.get('metrics', {}).get('changeovers', report['total']) != report['total']):
            add('R11', '全厂合计')
    flows = data.get('flows', {})
    for lot in result.get('lots', []):
        key = lot_key(lot)
        if excluded(lot['id'], lot.get('key')):
            add('R06', lot['id'])
        if lot.get('unscheduledReason'):
            add('C01', lot['id'] + '：' + lot['unscheduledReason'])
        complete = lot.get('complete')
        finished = complete is not None and math.isfinite(complete)
        if finished and ms(data['meta']['start']) <= complete < month_end:
            completed[lot['prod']] = completed.get(lot['prod'], 0) + wafer_by_lot.get(key, lot.get('wafer', 0))
        route=lot.get('routeTasks', [])
        expected=flows.get(lot['prod'], [])
        snapshot = progress.get(key, {})
        offset = snapshot.get('completedOperations', 0)
        active = snapshot.get('active') or {}
        previous=ms(snapshot.get('readyAt') or releases.get(key, data['meta']['start']))
        if active.get('status') == 'RUNNING':
            offset += 1
            previous = ms(active['end'])
        expected = expected[offset:]
        if (finished and len(route) != len(expected)) or len(route) > len(expected):
            add('R03', lot['id']+'：路线工序数量不符')
        for index, task in enumerate(route):
            if index>=len(expected):
                break
            op=expected[index]
            if (task['step']!=op[0] or task['recipe']!=op[1] or task.get('blockStart', task['start'])<previous
                    or (snapshot and task.get('opIndex') != offset + index)):
                add('R03', lot['id']+'：工序顺序或就绪时间异常')
            if op[0] == 'QTIME1' and (abs(task['start'] - previous) > 0.01 or
                                      abs(task['end'] - task['start'] - int(op[1]) * 60000) > 0.01):
                add('R03', lot['id']+'：QTIME 须在到达时立即开始并等待指定时长')
            if str(op[0]).startswith('CP'):
                count = wafer_by_lot.get(key, lot.get('wafer', 0))
                if index == 0 and active.get('status') == 'INTERRUPTED':
                    count -= active['completedWafers']
                unit = op[2] * 60000
                segments = task.get('processingSegments') or [
                    dict(start=task['start'], end=task['end'], wafers=int(count))
                ]
                actual_ms = sum(s['end'] - s['start'] for s in segments)
                valid_segments = (
                    segments[0]['start'] == task['start'] and segments[-1]['end'] == task['end']
                    and sum(s['wafers'] for s in segments) == count
                    and all(type(s['wafers']) is int and s['wafers'] > 0
                            and abs(s['end'] - s['start'] - unit * s['wafers']) <= 0.01 for s in segments)
                    and all(a['end'] <= b['start'] for a, b in zip(segments, segments[1:]))
                )
                if (not valid_segments or abs(actual_ms - unit * count) > 0.01
                        or (snapshot and task.get('wafer') != count)):
                    add('R03', lot['id']+'：CP 工时与 wafer 数不符')
                for a, b in zip(segments, segments[1:]):
                    cursor = a['end']
                    for begin, finish in sorted(resume_calendar.get(task.get('machine'), ())):
                        if cursor <= begin < b['start'] and begin - cursor < unit and finish <= b['start']:
                            cursor = finish
                    if cursor != b['start']:
                        add('R03', lot['id']+'：CP 分段未在原机预约结束后续做')
            previous=task['end']
        if (route or snapshot) and finished and complete != previous:
            add('R03', lot['id']+'：末工序与最终完成时间不一致')
    for m in mps_rows:
        done = completed.get(m['ppn'], 0)
        if done < m['mps']:
            add('P01', '%s：%d / %d' % (m['ppn'], done, m['mps']))
    threshold = 30000 if (result.get('optimization') or {}).get('algorithm') == 'search' else 5000
    if result.get('runMs', 0) > threshold:
        add('S02', '%d ms' % result['runMs'])
    return list(findings.values()), sum(completed.values())


def directory(config_path):
    return os.path.join(os.path.dirname(config_path), 'runs')


def history(config_path):
    root = directory(config_path)
    if not os.path.isdir(root):
        return []
    result = []
    for name in sorted(os.listdir(root), reverse=True):
        if re.fullmatch(r'[0-9]{8}T[0-9]{12}-[a-f0-9]{8}\.json', name):
            with open(os.path.join(root, name), encoding='utf-8') as f:
                result.append(json.load(f)['report'])
            if len(result) == 20:
                break
    return result


def record_run(config_path, body):
    if not isinstance(body, dict) or not isinstance(body.get('input'), dict):
        raise ValueError('缺少排产输入快照')
    input_hash = digest({'input': body['input'], 'options': body.get('options', {})})
    schedule = body.get('result') or {}
    output_hash = digest({key: schedule.get(key) for key in ('cpTasks', 'batches', 'lots', 'borrows', 'pmRecords')})
    findings, completed = inspect_run(body)
    with LOCK:
        previous = history(config_path)
        last = next((r for r in previous if r.get('unit') == 'wafer'), None)
        if completed is not None and last and last.get('completed') is not None and completed < last['completed']:
            findings.append({'code': 'P02', 'title': CATALOG['P02'][0], 'certainty': '待核查', 'action': CATALOG['P02'][2], 'count': 1, 'details': ['比上次减少 %d wafer' % (last['completed'] - completed)]})
        same = next((r for r in previous if r['inputHash'] == input_hash and r['version'] == VERSION and not r.get('failed')), None)
        if same and completed is not None and same['outputHash'] != output_hash:
            findings.append({'code': 'S03', 'title': CATALOG['S03'][0], 'certainty': '待核查', 'action': CATALOG['S03'][2], 'count': 1, 'details': ['与运行 ' + same['id'] + ' 比较']})
        now = datetime.now(timezone(timedelta(hours=8)))
        run_id = now.strftime('%Y%m%dT%H%M%S%f') + '-' + uuid.uuid4().hex[:8]
        codes = [f['code'] for f in findings]
        report = {'id': run_id, 'version': VERSION, 'time': now.isoformat(), 'completed': completed, 'unit': 'wafer',
                  'failed': bool(body.get('error')), 'inputHash': input_hash, 'outputHash': output_hash,
                  'findings': findings, 'trigger': body.get('trigger', '手动重排'),
                  'comparison': None if not last else {'previous': last['id'], 'sameInput': last['inputHash'] == input_hash,
                      'completedDelta': None if completed is None or last.get('completed') is None else completed - last['completed'],
                      'newCodes': sorted(set(codes) - {f['code'] for f in last['findings']})},
                  'feedback': VERSION + '｜' + ('、'.join(codes) if codes else '未发现已检查项异常') + '｜' + str(body.get('trigger', '手动重排'))[:40]}
        root = directory(config_path)
        os.makedirs(root, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=root, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({'report': report, 'snapshot': body}, f, ensure_ascii=False, allow_nan=False)
            os.replace(tmp, os.path.join(root, run_id + '.json'))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return report
