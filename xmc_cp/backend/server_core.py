#!/usr/bin/env python3
"""Config-driven Excel loader for the Testing scheduling demo (stdlib only)."""
import json, os, re, math, tempfile, urllib.request
from datetime import datetime, timedelta
from data_sources import oracle_settings, read_oracle
from platforms import card_type_allows, clean_type, dedicated_card_types, normalize_platforms, split_platforms
from input_rules import (BAKE_PHYSICAL_CHAMBERS, CST, base_ppn, flow_product, identifier,
                         parse_datetime, resolve_wip, row_key, validate_bake_chamber_count)
from scheduler import calendar_issues
from schedule_ranking import OVERALL_MPS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, os.path.join(ROOT, 'tools'))
from build_data import read_workbook, clean_rows, column_name, num  # noqa: E402

DEFAULT_CONFIG = os.path.join(ROOT, 'config', 'config.json')
PRODUCTION_DEFAULTS = os.path.join(ROOT, 'config', 'production-defaults.json')
PRODUCTION_OPTIONS = {
    'optimizationObjective': OVERALL_MPS,
    'algorithm': 'ga', 'seed': 73129, 'evaluationBudget': 16, 'gaDualReference': True,
    'gaMonthEndRefinement': True, 'gaMonthEndCrossPolicy': True, 'gaMonthEndPolish': True,
    'gaCpReassignment': True, 'gaCpBlocks': True, 'gaCpStartRefinement': True,
    'gaCpCrossPlatformExchange': True, 'gaCpCrossPlatformBudget': 900,
    'gaCpIterativeRefinement': True, 'gaCp1DeadlineRefinement': True,
    'gaLotDeliveryRepair': True, 'gaLotSuffixCardRepair': True, 'gaLotFinalCpRepair': True,
    'gaLotSameStateBackfill': True,
    'gaCriticalFinishCardReuse': True,
    'gaSameProductFinalCpSwap': True,
}


def production_mode():
    return os.path.isfile(PRODUCTION_DEFAULTS)
EMPTY_OPTIONAL_SHEETS = {'pm', 'borrow', 'constraints', 'wip', 'weekly', 'params', 'actuals', 'downtime'}
PROBE_STATION_COLUMN = '探针台号'


def norm_key(value):
    """Normalize a sheet/header name for tolerant matching.

    Case, whitespace, full-width spaces, BOM, underscores, hyphens and dots are
    ignored: ``EQP ID``, ``EQPID``, ``eqp_id`` and ``eqp-id`` are equivalent.
    """
    text = identifier(value)
    text = text.casefold()
    return re.sub(r'[\s_\-.&＆]+', '', text)


def resolve_column(header, wanted):
    """Return the actual header name matching ``wanted``, or None."""
    if not wanted:
        return None
    target = norm_key(wanted)
    positions = [i for i, name in enumerate(header) if norm_key(name) == target]
    matches = [header[i] for i in positions]
    if len(matches) > 1:
        details = '、'.join('%s列（%s）' % (column_name(i), header[i]) for i in positions)
        raise ValueError('字段匹配不唯一：%s → %s；请给实际使用的列设置唯一表头。' % (wanted, details))
    return matches[0] if matches else None


def mapped_column(header, value):
    """Resolve a string or a list of acceptable header names."""
    values = value if isinstance(value, (list, tuple)) else [value]
    for candidate in values:
        resolved = resolve_column(header, candidate)
        if resolved:
            return resolved
    return None


def route_patterns():
    with open(os.path.join(ROOT, 'config', 'route_patterns.json'), encoding='utf-8') as f:
        return json.load(f)


def load_config(path=DEFAULT_CONFIG):
    if production_mode() and not os.path.exists(path) and os.path.abspath(path) == DEFAULT_CONFIG:
        path = PRODUCTION_DEFAULTS
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def remote_source(path):
    return path.lower().startswith(('http://', 'https://', '//')) or path.startswith(chr(92) * 2)


def read_source(path):
    """Read a local path or http(s) Excel URL and return a local filename."""
    if path.startswith('http://') or path.startswith('https://'):
        data = urllib.request.urlopen(path, timeout=60).read()
        fd, tmp = tempfile.mkstemp(suffix='.xlsx')
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        return tmp
    p = path if os.path.isabs(path) else os.path.join(ROOT, path)
    if not os.path.exists(p):
        raise FileNotFoundError('Excel not found: ' + p)
    return p


def rows_for(sheets, sheet_name, header_row=1):
    def trimmed(rows):
        return clean_rows(rows[max(0, int(header_row) - 1):], reject_duplicates=False)

    target = norm_key(sheet_name)
    matches = [(name, rows) for name, rows in sheets if norm_key(name) == target]
    if len(matches) > 1:
        raise ValueError('Sheet 匹配不唯一：%s；请统一 Sheet 名称。' % sheet_name)
    if matches:
        return trimmed(matches[0][1])
    raise KeyError('Sheet not found: ' + sheet_name)


def merge_mps(rows):
    """Merge MPS rows by PPN prefix; multiple orders/vendors are summed.

    Platform groups are unioned in first-seen order and joined with ``;``.
    """
    merged, order = {}, []
    for row in rows or []:
        ppn = base_ppn(row.get('ppn', ''))
        if not ppn:
            continue
        if ppn not in merged:
            merged[ppn] = {'platform': '', 'ppn': ppn, 'mps': 0,
                           '_platforms': []}
            order.append(ppn)
        entry = merged[ppn]
        quantity = row.get('mps')
        if isinstance(quantity, str):
            quantity = num(quantity, 0)
        entry['mps'] += quantity or 0
        for group in split_platforms(row.get('platform')):
            if group and group not in entry['_platforms']:
                entry['_platforms'].append(group)
    result = []
    for ppn in order:
        entry = merged[ppn]
        entry['platform'] = ';'.join(entry.pop('_platforms'))
        result.append(entry)
    return result


def display_path(path):
    """Use a relative label when possible, including Windows cross-drive configs."""
    try:
        return os.path.relpath(path, ROOT)
    except ValueError:
        return os.path.abspath(path)


def public_config(config_path=DEFAULT_CONFIG):
    cfg = load_config(config_path)
    src = cfg.get('dataSource', {})
    path = src.get('path', '')
    exists = None
    if path and not remote_source(path):
        exists = os.path.exists(path if os.path.isabs(path) else os.path.join(ROOT, path))
    return {
        'configPath': display_path(config_path),
        'dataSource': src,
        'fieldMap': cfg.get('fieldMap', {}),
        'scheduling': cfg.get('scheduling', {}),
        'oracle': {} if production_mode() else oracle_settings(cfg.get('oracle', {})),
        'serverMode': True,
        'sourceExists': exists,
        'production': production_mode(),
        'schedulerOptions': dict(PRODUCTION_OPTIONS) if production_mode() else None,
    }


def configured_payload(config_path=DEFAULT_CONFIG, *, allow_partial=False):
    cfg = load_config(config_path)
    source = cfg.get('dataSource') or {}
    if production_mode() and not source.get('path'):
        return {'importRequired': True, 'meta': {'month': source.get('month', ''), 'source': ''},
                'mps': [], 'lots': [], 'eqp': [], 'recipes': [], 'flows': {}}
    return build_payload(config_path, config=cfg, allow_partial=allow_partial)


def build_payload(config_path=DEFAULT_CONFIG, config=None, *, allow_partial=False):
    cfg = config if config is not None else load_config(config_path)
    overrides = cfg.get('scheduling', {})
    if 'bakeResources' in overrides:
        bake_override = overrides['bakeResources']
        if not isinstance(bake_override, dict):
            raise ValueError('BAKE 资源配置必须为对象')
        validate_bake_chamber_count(bake_override.get('chambers'))
    src = cfg.get('dataSource', {})
    production = production_mode()
    if production and src.get('type', 'excel') != 'excel':
        raise ValueError('现场模式使用本机 Excel 数据源')
    if src.get('type', 'excel') == 'oracle':
        read_oracle(cfg.get('oracle', {}))
    if src.get('type', 'excel') != 'excel':
        raise ValueError('不支持的数据源类型')
    if not production:
        oracle_settings(cfg.get('oracle', {}))
    smap = dict(src.get('sheetMap', {}))
    fm = dict(cfg.get('fieldMap', {}))
    source_path = src.get('path', '')
    if not source_path:
        raise ValueError('请选择本机 Excel 工作簿' if production else 'dataSource.path is empty in config.json')
    if production and remote_source(source_path):
        raise ValueError('现场模式只读取本机工作簿，请通过页面上传副本')
    month = src.get('month') or ('' if production else '2026-09')
    if not isinstance(month, str) or not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', month):
        raise ValueError('请选择有效的计划月份（YYYY-MM）')
    filename = read_source(source_path)
    try:
        wb = read_workbook(filename)
    finally:
        if source_path.startswith(('http://', 'https://')):
            os.unlink(filename)

    optional_tables = {
        'actuals': (('实际完成', 'Actuals'), {
            'id': ('完工事件ID', 'Event ID', '记录ID', 'Record ID', 'ID'), 'ppn': ('PPN',),
            'lotId': ('LotID', 'Lot ID', '批次号'), 'mesLotKey': ('MES Lot Key', 'Lot Unique Key', '批次唯一键'),
            'completedAt': ('完成时间', 'Completed At'), 'wafers': ('实际完成片数', 'Wafers'),
            'source': ('来源', 'Source'),
        }),
        'downtime': (('CP宕机', 'CP Downtime'), {
            'eqp': ('EQPID', '机台'), 'start': ('开始时间', 'Start'), 'end': ('结束时间', 'End'),
        }),
        'wip': (('在制Lot', '在制', 'WIP'), {
            'lotId': ('LotID', 'Lot ID'), 'lotKey': ('Lot Key', '行键'), 'eqp': ('EQPID', '机台'),
            'chamber': ('Chamber', '腔体'), 'card': ('ProbeCard', 'Card', '针卡'), 'recipe': ('Recipe',),
            'step': ('Step', '工序'), 'start': ('Start', '占用开始'), 'end': ('End', '预计释放'),
            'pureStart': ('Pure Start', '纯加工开始'), 'pureEnd': ('Pure End', '纯加工结束'),
            'timePerWafer': ('Minutes Per Wafer', '实际分钟每片', '实际分钟/片'),
        }),
    }
    if production:
        optional_tables['lots'] = (('Lot明细', '生产Lot', 'Lot', 'Lots'), {
            'lotId': ('LotID', 'Lot ID'), 'ppn': ('PROD', 'PPN'), 'platform': ('Platform', 'TYPE'),
            'wafer': ('Wafer Qty', 'Wafer Quantity', '片数'), 'release': ('Release Time', 'Release', '放行时间'),
            'week': ('Target Week', '周次'), 'weeklyDue': ('Weekly Due', '周交期'),
            'monthlyDue': ('Monthly Due', '月交期'), 'priority': ('Priority', '优先级'),
            'mesLotKey': ('MES Lot Key', 'Lot Unique Key', '批次唯一键'),
        })
        optional_tables.update({
            'borrow': (('借机计划', 'Borrow'), {
                'id': ('预约编号', 'ID'), 'date': 'DATE', 'eqp': 'EQPID', 'hours': ('借机时数', 'Hours'),
                'start': ('Start', '指定开始'), 'plannedStart': ('计划开始', 'Planned Start'),
                'actualStart': ('实际开始', 'Actual Start'), 'cancelled': ('人工取消', 'Cancelled'),
                'executed': ('实际已执行', '已执行', 'Executed')}),
            'pm': (('PM计划', 'PM'), {
                'eqp': ('EQP ID', 'EQPID'), 'probeStation': PROBE_STATION_COLUMN,
                'early': 'Early Due', 'due': 'Due Date', 'over': 'Over Due',
                'id': ('维护编号', 'PM ID', 'ID'),
                'hours': ('Estimated Hours', 'Hours'), 'start': ('Start', '指定开始'),
                'plannedStart': ('计划开始', 'Planned Start'), 'actualStart': ('实际开始', 'Actual Start'),
                'executed': ('已执行', 'Executed'), 'cancelled': ('人工取消', 'Cancelled')}),
            'constraints': (('约束条件', 'Constraints'), {
                'type': 'TYPE', 'eqp': 'EQPID', 'recipe': ('Constraint Recipe', 'Recipe')}),
            'params': (('算例参数', '排程参数'), {
                'category': '类别', 'parameter': '参数', 'object': '对象',
                'value': '值', 'unit': '单位', 'basis': '依据'}),
            'weekly': (('周目标',), {
                'platform': 'Platform', 'ppn': 'PPN', 'week': 'Week',
                'start': 'Week Start', 'end': 'Week End', 'target': 'Target Wafers',
                'targetLots': 'Target Lots'}),
        })
    if src.get('deriveLotsFromMps'):
        optional_tables.pop('lots', None)
        smap.pop('lots', None)
    for key, (names, fields) in optional_tables.items():
        if key not in smap:
            accepted = {norm_key(name) for name in names}
            found = [name for name, _ in wb if norm_key(name) in accepted]
            if len(found) > 1:
                raise ValueError('请明确配置数据表：' + '、'.join(found))
            if found:
                smap[key] = found[0]
        if smap.get(key):
            mapped = next((name for name in fm if norm_key(smap[key]) == norm_key(name)), None)
            if mapped is None:
                fm[smap[key]] = fields
            elif key in ('borrow', 'pm', 'wip', 'actuals'):
                extra_fields = {'borrow': ('id', 'plannedStart', 'actualStart', 'cancelled', 'executed'),
                                'pm': ('id', 'probeStation', 'plannedStart', 'actualStart', 'cancelled', 'executed'),
                                'wip': ('pureStart', 'pureEnd', 'timePerWafer'),
                                'actuals': ('id', 'lotId', 'mesLotKey')}[key]
                evidence_fields = tuple(name for name in extra_fields if name in fields)
                fm[mapped] = {**{name: fields[name] for name in evidence_fields}, **fm[mapped]}

    sheet_headers = {}

    def source_context(sheet):
        label = src.get('displayName') or os.path.basename(source_path.replace('\\', '/'))
        return '文件「%s」（读取：%s），Sheet「%s」，表头第 %s 行：' % (
            label, source_path, sheet, src.get('headerRow', 1))

    def mapped_in_sheet(header, wanted, sheet):
        try:
            return mapped_column(header, wanted)
        except ValueError as error:
            raise ValueError(source_context(sheet) + str(error)) from error

    def mapping_for(sheet):
        if sheet in fm:
            return fm[sheet]
        target = norm_key(sheet)
        for name, mapping in fm.items():
            if norm_key(name) == target:
                return mapping
        return {}

    def rows_of(key):
        name = smap.get(key)
        if not name:
            return [], []
        try:
            header, rows = rows_for(wb, name, src.get('headerRow', 1))
        except KeyError:
            raise ValueError(source_context(name) + '已配置的 Sheet 不存在：%s → %s；请修正映射，'
                             '不使用此表时删除对应 Sheet 设置。' % (key, name))
        except ValueError as error:
            raise ValueError(source_context(name) + str(error)) from error
        sheet_headers[name] = header
        if not any(header) and not rows and key in EMPTY_OPTIONAL_SHEETS:
            return header, rows
        mapping = mapping_for(name)
        if key == 'pm' and not (mapped_in_sheet(header, mapping.get('eqp'), name) or
                                mapped_in_sheet(header, mapping.get('probeStation', PROBE_STATION_COLUMN), name)):
            raise ValueError(source_context(name) + 'PM 表须提供 EQPID 或探针台号列。')
        required = {
            'mps': ('platform', 'ppn', 'mps'), 'eqp': ('type', 'id'),
            'cards': ('recipe', 'cards'), 'flow': ('prod', 'step', 'recipe', 'time'),
            'borrow': ('date', 'eqp', 'hours'), 'pm': ('early', 'due', 'over', 'hours'),
            'lots': ('lotId', 'wafer'), 'wip': ('lotId',),
            'actuals': ('id', 'ppn', 'completedAt', 'wafers'),
            'downtime': ('eqp', 'start', 'end'),
        }
        for logical in required.get(key, ()):
            column = mapping.get(logical)
            if not mapped_in_sheet(header, column, name):
                if isinstance(column, (list, tuple)):
                    display = ' / '.join(map(str, column))
                else:
                    display = column
                raise ValueError(source_context(name) + '字段映射不存在：%s.%s → %s；实际表头：%s'
                                 % (name, logical, display,
                                    '、'.join(map(str, header))))
        return header, rows

    def field(key, name, default=''):
        sheet = smap.get(key, '')
        mapping = mapping_for(sheet)
        wanted = mapping.get(name, default)
        header = sheet_headers.get(sheet)
        if header is None:
            return wanted if isinstance(wanted, str) else default
        resolved = mapped_in_sheet(header, wanted, sheet)
        if resolved is not None:
            return resolved
        return wanted if isinstance(wanted, str) else default

    def get(row, key, name, default=''):
        col = field(key, name, default)
        value = row.get(col, default) if col else default
        return value.strip() if isinstance(value, str) else value

    def getn(row, key, name, default=0):
        return num(get(row, key, name, default), default)

    # ---- MPS ----
    _, mps_rows = rows_of('mps')
    mps = []
    for r in mps_rows:
        ppn = str(get(r, 'mps', 'ppn', '')).strip()
        if not ppn:
            continue
        quantity = getn(r, 'mps', 'mps', float('nan'))
        if not math.isfinite(quantity) or quantity < 0 or quantity != int(quantity):
            raise ValueError('MPS 必须为非负整数 wafer 数：' + ppn)
        mps.append({'platform': str(get(r, 'mps', 'platform', '')).strip(),
                    'ppn': ppn, 'mps': int(quantity)})
    source_ppns = {}
    for row in mps:
        source_ppns.setdefault(base_ppn(row['ppn']), set()).add(row['ppn'])
    mps = merge_mps(mps)
    prod_platform = {m['ppn']: m['platform'] for m in mps}

    # ---- EQP ----
    _, eqp_rows = rows_of('eqp')
    eqp = []
    for r in eqp_rows:
        eqp.append({'type': str(get(r, 'eqp', 'type', '')).strip(),
                    'id': str(get(r, 'eqp', 'id', '')).strip(),
                    'card': str(get(r, 'eqp', 'currentCard', '')).strip(),
                    'recipe': str(get(r, 'eqp', 'currentRecipe', '')).strip(),
                    'status': str(get(r, 'eqp', 'status', '') or r.get('Status', '') or r.get('status', '')).strip().upper()})

    # EQP's Current ProbeCard is the authoritative physical-card -> TYPE mapping.
    card_type = {e['card']: e['type'] for e in eqp if e.get('card')}

    # ---- Probe cards ----
    _, card_rows = rows_of('cards')
    sep = mapping_for(smap.get('cards', '')).get('separator', ';')
    if isinstance(sep, (list, tuple)):
        sep = sep[0] if sep else ';'
    sep = sep or ';'
    cards = []
    for r in card_rows:
        recipe = str(get(r, 'cards', 'recipe', '')).strip()
        raw = str(get(r, 'cards', 'cards', '') or r.get('ProberCard List', '') or r.get('ProbeCard List', ''))
        # Server exports use commas; retain configured separators as well.
        parts = re.split(r'[;,，；、\r\n]+|' + re.escape(sep), raw)
        cards.append({'recipe': recipe, 'cards': list(dict.fromkeys(identifier(x) for x in parts if identifier(x)))})

    # ---- Flow ----
    # CP.TIME is minutes per wafer; BAKE/QTIME override duration from RECIPE.
    _, flow_rows = rows_of('flow')
    flows = {}
    for r in flow_rows:
        prod = identifier(get(r, 'flow', 'prod', ''))
        step = identifier(get(r, 'flow', 'step', ''))
        if not prod:
            continue
        recipe = identifier(get(r, 'flow', 'recipe', ''))
        duration = getn(r, 'flow', 'time', 0)
        if step == 'BAKE' and recipe in ('210C24H', '250C24H'):
            duration = 24
        elif step == 'QTIME1' and recipe in ('7', '14', '28'):
            duration = int(recipe)
        flows.setdefault(prod, []).append([step, recipe, duration])

    # ---- PM / constraints / borrow / weekly ----
    def flag(row, sheet, field):
        value = str(get(row, sheet, field, '') or '').strip().casefold()
        if value in ('', '0', 'false', 'no', '否', '计划', '未执行'):
            return False
        if value in ('1', 'true', 'yes', '是', '已执行'):
            return True
        raise ValueError(f'{sheet} 的 {field} 须填写是或否')

    def appointment_fields(row, sheet):
        result = {}
        for field in ('id', 'plannedStart', 'actualStart'):
            value = get(row, sheet, field, '')
            if value not in ('', None):
                result[field] = value
        for field in ('executed', 'cancelled'):
            result[field] = flag(row, sheet, field)
        return result

    _, pm_rows = rows_of('pm')
    eqp_probe_column = field('eqp', 'probeStation', PROBE_STATION_COLUMN)
    pm_probe_column = field('pm', 'probeStation', PROBE_STATION_COLUMN)
    pm_eqp_column = field('pm', 'eqp')
    probe_to_eqp = {}
    eqp_ids = {identifier(machine['id']) for machine in eqp}
    for row, machine in zip(eqp_rows, eqp):
        station = identifier(row.get(eqp_probe_column))
        if station and machine['id']:
            probe_to_eqp.setdefault(station, set()).add(identifier(machine['id']))

    def pm_eqp(row, index):
        eqp_id = identifier(row.get(pm_eqp_column))
        if eqp_id and pm_eqp_column != pm_probe_column:
            return eqp_id
        station = identifier(row.get(pm_probe_column))
        if not station:
            return ''
        matches = probe_to_eqp.get(station)
        if matches and len(matches) == 1:
            return next(iter(matches))
        if not matches and station in eqp_ids:
            return station
        context = source_context(smap['pm']) + f'第 {index} 条探针台号「{station}」'
        if matches:
            raise ValueError(context + '对应多个 EQPID：' + '、'.join(sorted(matches)))
        raise ValueError(context + '在 EQP 表中找不到对应的 EQPID')

    pm = [{'eqp': pm_eqp(r, index),
           'early': get(r, 'pm', 'early', ''), 'due': get(r, 'pm', 'due', ''),
           'over': get(r, 'pm', 'over', ''), 'hours': getn(r, 'pm', 'hours', 0),
           'start': get(r, 'pm', 'start'), **appointment_fields(r, 'pm')}
          for index, r in enumerate(pm_rows, 1)]

    _, con_rows = rows_of('constraints')
    constraints = [{'type': str(get(r, 'constraints', 'type', '')).strip(),
                    'eqp': str(get(r, 'constraints', 'eqp', '')).strip(),
                    'recipe': str(get(r, 'constraints', 'recipe', '')).strip()} for r in con_rows]

    _, borrow_rows = rows_of('borrow')
    borrow = []
    for row in borrow_rows:
        record = {'date': get(row, 'borrow', 'date', ''), 'eqp': str(get(row, 'borrow', 'eqp', '')).strip(),
                  'hours': getn(row, 'borrow', 'hours', 0), 'start': get(row, 'borrow', 'start'),
                  **appointment_fields(row, 'borrow')}
        borrow.append(record)

    _, weekly_rows = rows_of('weekly')
    weekly = [{'platform': str(get(r, 'weekly', 'platform', '')).strip(),
               'ppn': base_ppn(get(r, 'weekly', 'ppn', '')),
               'week': str(get(r, 'weekly', 'week', '')).strip(),
               'start': get(r, 'weekly', 'start', ''), 'end': get(r, 'weekly', 'end', ''),
               'target': getn(r, 'weekly', 'target', 0),
               'targetLots': getn(r, 'weekly', 'targetLots', None)} for r in weekly_rows]

    # ---- params / mappings / borrow generation times ----
    _, params = rows_of('params')

    def pget(r, key, default=''):
        return r.get(field('params', key, default), default)

    platform_type = {}
    explicit_card_types = {}
    for r in params:
        cat, par = str(pget(r, 'category')), str(pget(r, 'parameter'))
        if cat == '映射' and par == 'Platform对应TYPE':
            platform_type[str(pget(r, 'object'))] = str(pget(r, 'value'))
        if cat == '资源' and par == '物理针卡对应TYPE':
            card = str(pget(r, 'object'))
            card_type[card] = explicit_card_types[card] = str(pget(r, 'value'))
    for machine in eqp:
        if 'OVEN' not in machine['type'].upper():
            platform_type[machine['type']] = machine['type']
    for r in cards:
        for cid in r['cards']:
            if cid not in card_type:
                card_type[cid] = '共享类型'

    for r in params:
        if str(pget(r, 'category')) != '借机产生时刻':
            continue
        m = re.search(r'第(\d+)行', str(pget(r, 'object')))
        if m:
            idx = int(m.group(1)) - 2
            if 0 <= idx < len(borrow):
                borrow[idx]['generatedAt'] = str(pget(r, 'value'))

    rules = [{'category': str(pget(r, 'category')), 'parameter': str(pget(r, 'parameter')),
              'object': str(pget(r, 'object')), 'value': str(pget(r, 'value')),
              'unit': str(pget(r, 'unit')), 'basis': str(pget(r, 'basis'))}
             for r in params
             if str(pget(r, 'category')) != '借机产生时刻'
             and not (str(pget(r, 'category')) == '资源' and str(pget(r, 'parameter')) == '物理针卡对应TYPE')]

    # ---- Lots ----
    _, lot_rows = rows_of('lots')
    if smap.get('lots') and not lot_rows and any(m['mps'] for m in mps):
        raise ValueError('已配置 Lot 明细表，但没有有效记录；请补齐明细或移除 lots 映射后使用默认拆批。')
    y, mo = [int(x) for x in month.split('-')[:2]]
    month_start = '%04d-%02d-01' % (y, mo)
    ny, nm = (y + 1, 1) if mo == 12 else (y, mo + 1)
    next_month = '%04d-%02d-01' % (ny, nm)
    start_dt = datetime.strptime(month_start, '%Y-%m-%d')
    lots = []
    if lot_rows:
        for index, r in enumerate(lot_rows, 1):
            lid = str(get(r, 'lots', 'lotId', '')).strip()
            if not lid:
                raise ValueError('Lot 明细第 %d 条的 LotID 不能为空' % index)
            prod = str(get(r, 'lots', 'ppn', '')).strip()
            # Actual lot files often encode the flow/product before the first
            # hyphen (PPN1-1, PPN1-2, ...). The suffix is a vendor marker and
            # is not part of the product key.
            prod = flow_product(lid, prod, flows)
            lot = [
                lid, prod,
                str(get(r, 'lots', 'platform', '')).strip() or prod_platform.get(base_ppn(prod), ''),
                getn(r, 'lots', 'wafer', 0),
                get(r, 'lots', 'release', '') or month_start,
                str(get(r, 'lots', 'week', '')).strip() or 'W1',
                get(r, 'lots', 'weeklyDue', '') or (start_dt + timedelta(days=6)).strftime('%Y-%m-%d'),
                get(r, 'lots', 'monthlyDue', '') or next_month,
                int(getn(r, 'lots', 'priority', 1)),
            ]
            mes_key = get(r, 'lots', 'mesLotKey', '')
            if mes_key not in ('', None):
                lot.extend([lot[7], mes_key])
            lots.append(lot)
    else:
        for m in mps:
            # This is a fallback assumption, not a restriction on actual Lot sizes.
            for offset in range(0, m['mps'], 25):
                lots.append(['%s-L%04d' % (m['ppn'], offset // 25 + 1), m['ppn'], m['platform'],
                             min(25, m['mps'] - offset),
                             month_start, 'W1', (start_dt + timedelta(days=6)).strftime('%Y-%m-%d'),
                             next_month, 1])

    summary = []
    for name, rows in wb:
        header, cleaned = clean_rows(rows[max(0, int(src.get('headerRow', 1)) - 1):], reject_duplicates=False)
        summary.append({'name': name, 'rows': len(cleaned), 'fields': header})

    meta = {
        'month': month,
        'start': month_start + 'T00:00:00+08:00',
        'days': (datetime.strptime(next_month, '%Y-%m-%d') - start_dt).days,
        'source': src.get('displayName') or source_path,
        'configPath': display_path(config_path),
        'loadedAt': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'serverMode': True,
        'mpsUnit': 'wafer',
        'lotSizing': 'actual' if lot_rows else 'default-25-tail',
        'sourcePpns': {key: sorted(values) for key, values in source_ppns.items()},
    }
    payload = {
        'meta': meta, 'mps': mps, 'eqp': eqp, 'flows': flows, 'recipes': cards,
        'pm': pm, 'borrow': borrow, 'weekly': weekly, 'constraints': constraints,
        'lotFields': ['LotID', 'PROD', 'Platform', 'Wafer Qty', 'Release Time', 'Target Week',
                      'Weekly Due', 'Monthly Due', 'Priority'],
        'lots': lots, 'platformType': platform_type, 'cardType': card_type,
        'rules': rules, 'sheetSummary': summary, 'fieldMap': fm, 'sheetMap': smap,
    }
    if production and any(norm_key(name) == norm_key('算例参数') for name, _ in wb):
        _, case_params = rows_for(wb, '算例参数', src.get('headerRow', 1))
        temperature = [row.get('值', '') for row in case_params
                       if row.get('参数') == 'X1/X2温度切换总工时']
        if len(temperature) > 1:
            raise ValueError('X1/X2 温度切换总工时只能设置一次')
        if temperature:
            payload['temperatureSetupMinutes'] = num(temperature[0], float('nan'))
    meta['eqpSource'] = 'override' if 'eqp' in overrides else 'excel'
    meta['excelCpTypes'] = sorted({clean_type(e['type']) for e in eqp
                                  if 'OVEN' not in clean_type(e['type']).upper()})
    for key in ('eqp', 'pm', 'borrow', 'platformType', 'cardType', 'cardSetupMinutes', 'constraints',
                'temperatureSetupMinutes', 'bakeBatchWaferLimit', 'physicalCardCapacity',
                'strictMonthlyCompletion', 'waferResume'):
        if key in overrides:
            payload[key] = overrides[key]
    if 'cardType' in overrides:
        explicit_card_types.update(overrides['cardType'])
    if 'borrowTwoWaferGrace' in overrides:
        payload['borrowTwoWaferGrace'] = overrides['borrowTwoWaferGrace']
    if explicit_card_types:
        payload['explicitCardTypes'] = explicit_card_types
    _, wip_rows = rows_of('wip')
    wip = [{key: get(r, 'wip', key, '') for key in ('lotId', 'lotKey', 'eqp', 'chamber', 'card', 'recipe', 'step', 'start', 'end')} for r in wip_rows]
    for row, snapshot in zip(wip_rows, wip):
        for key in ('pureStart', 'pureEnd'):
            value = get(row, 'wip', key, '')
            if value:
                snapshot[key] = value
        time_per_wafer = getn(row, 'wip', 'timePerWafer', None)
        if time_per_wafer is not None:
            snapshot['timePerWafer'] = time_per_wafer
    payload['wip'] = overrides.get('wip', wip)
    if smap.get('actuals'):
        _, actual_rows = rows_of('actuals')
        payload['actuals'] = [{'id': get(r, 'actuals', 'id'), 'ppn': get(r, 'actuals', 'ppn'),
                               'lotId': get(r, 'actuals', 'lotId', ''),
                               'mesLotKey': get(r, 'actuals', 'mesLotKey', ''),
                               'completedAt': get(r, 'actuals', 'completedAt'),
                               'wafers': getn(r, 'actuals', 'wafers', None),
                               'source': get(r, 'actuals', 'source') or smap['actuals']} for r in actual_rows]
    if smap.get('downtime'):
        _, downtime_rows = rows_of('downtime')
        payload['downtime'] = [{key: get(r, 'downtime', key) for key in ('eqp', 'start', 'end')}
                               for r in downtime_rows]
    for key in ('actuals', 'downtime', 'utilizationWindow'):
        if key in overrides:
            payload[key] = overrides[key]
    payload = normalize_platforms(payload)
    ovens = [e for e in payload['eqp'] if 'OVEN' in e['type'].upper()]
    if production and not ovens and not overrides.get('bakeResources'):
        raise ValueError('请选择实际 BAKE 台数和每炉可用腔数，或在 EQP 中提供 OVEN 机台')
    payload['bakeResources'] = ({'machines': len(ovens), 'chambers': BAKE_PHYSICAL_CHAMBERS,
                                 'ids': [e['id'] for e in ovens]} if ovens else
                                overrides.get('bakeResources', {'machines': 7, 'chambers': BAKE_PHYSICAL_CHAMBERS}))
    payload['schemaVersion'] = 'confirmed-2026-11-06'
    payload = validate_schedule(payload, allow_partial=allow_partial)
    payload['planIssues'] = [] if payload.get('strictMonthlyCompletion') else calendar_issues(payload)
    return payload


def validate_schedule(data, *, allow_partial=False):
    """Validate business references and occupied resource calendars, without Excel writes."""
    data = normalize_platforms(data)
    card_restrictions = dedicated_card_types(data)
    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def number(value):
        return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)

    def date(value):
        return parse_datetime(value)

    require(type(data['meta'].get('days')) is int and 1 <= data['meta']['days'] <= 366,
            '排产天数必须为 1 至 366 的整数')
    date(data['meta'].get('start'))
    require(type(data.get('borrowTwoWaferGrace', False)) is bool, '借机前两片例外须为布尔值')
    for key in ('eqp', 'pm', 'borrow', 'wip', 'mps', 'lots', 'recipes'):
        require(isinstance(data[key], list), key + ' 必须为记录列表')
    recipe_ids = [r.get('recipe') for r in data['recipes']]
    require(all(isinstance(r, str) and r.strip() for r in recipe_ids)
            and len(set(recipe_ids)) == len(recipe_ids), 'Recipe 名称不能为空或重复')
    for recipe in data['recipes']:
        require(isinstance(recipe['cards'], list) and len(recipe['cards']) >= 1,
                'Recipe 至少需要一种候选针卡类型：' + recipe['recipe'])
        require(all(isinstance(c, str) and c.strip() for c in recipe['cards']),
                'Recipe 候选针卡类型不能为空：' + recipe['recipe'])
        require(len(set(recipe['cards'])) == len(recipe['cards']),
                'Recipe 候选针卡不能重复：' + recipe['recipe'])
    ids = [e['id'] for e in data['eqp']]
    require(all(isinstance(x, str) and x.strip()  for x in ids)
            and len(set(ids)) == len(ids), '设备编号不能为空或重复')
    machines = {e['id']: e for e in data['eqp']}
    for e in data['eqp']:
        require(bool(e.get('type')), '机台 TYPE 不能为空')
        require(len(split_platforms(e['type'])) == 1, '每台设备只能填写一个 TYPE：' + e['id'])
        if 'cardEmpty' in e:
            require(type(e['cardEmpty']) is bool and not (e['cardEmpty'] and e.get('card')),
                    '已知空机标记与初始针卡冲突：' + e['id'])
    cp_types = {e['type'] for e in data['eqp'] if 'OVEN' not in e['type'].upper()}

    def validate_platform(value, label):
        selected = split_platforms(value)
        missing = [name for name in selected if name not in cp_types]
        if selected and not missing:
            return
        meta = data.get('meta') or {}
        source = {'override': '手工机台配置（覆盖 Excel EQP）',
                  'excel': 'Excel EQP 表'}.get(meta.get('eqpSource'), '本次排产输入')
        message = ('Platform 未匹配 EQP.TYPE（%s）：%s；缺少机台组：%s；'
                   '当前 EQP.TYPE：%s；机台来源：%s。TYPE 允许重复，EQPID 必须唯一。'
                   % (label, value or '空', '、'.join(missing) or 'Platform 为空',
                      '、'.join(sorted(cp_types)) or '无 CP 机台组', source))
        if meta.get('eqpSource') == 'override':
            message += (' Excel 原表 TYPE：%s。请核对页面机台配置；'
                        '“恢复参考配置”会清空机台、PM、借机和在制的全部手工覆盖。'
                        % ('、'.join(meta.get('excelCpTypes') or []) or '无'))
        raise ValueError(message)
    bake = data['bakeResources']
    require(type(bake.get('machines')) is int and 1 <= bake['machines'] <= 100, 'BAKE 台数必须为 1 至 100 的整数')
    validate_bake_chamber_count(bake.get('chambers'))
    oven_ids = bake.get('ids', ['BAKE-%02d' % n for n in range(1, bake['machines'] + 1)])
    require(isinstance(oven_ids, list) and len(oven_ids) == bake['machines']
            and all(isinstance(x, str) and x.strip() for x in oven_ids)
            and len(set(oven_ids)) == len(oven_ids), 'BAKE 编号必须非空、唯一且与台数一致')
    bake_ids = set(oven_ids)
    cp_ids = {e['id'] for e in data['eqp'] if e['type'] in cp_types}
    require(not (bake_ids & cp_ids), 'BAKE 编号不能与 CP 机台重复')
    chamber_ids = {e + '-C%d' % c for e in bake_ids for c in range(1, bake['chambers'] + 1)}
    require(bool(data['mps']), 'MPS 表没有有效数据，请检查字段映射')
    for row in data['mps']:
        quantity = num(row.get('mps'), float('nan')) if isinstance(row.get('mps'), str) else row.get('mps')
        require(number(quantity) and quantity >= 0 and quantity == int(quantity),
                'MPS 每行必须为非负整数 wafer 数：' + str(row.get('ppn')))
        row['mps'] = int(quantity)
    mps_rows = merge_mps(data['mps'])
    require(bool(mps_rows), 'MPS 表没有有效数据，请检查字段映射')
    data['mps'] = mps_rows
    wafer_totals, order_issues, lot_issues = {}, {}, {}
    mes_lot_keys = set()
    warnings = []
    product_ids = {m['ppn'] for m in mps_rows}
    platforms = {m['ppn']: set(split_platforms(m['platform'])) for m in mps_rows}
    flows = dict(data.get('flows') or {})
    # MPS aggregates vendor suffixes under the base PPN. Add a route for that
    # key only when all matching source routes describe the same operations.
    base_routes, ambiguous_routes = {}, set()
    for name, route in flows.items():
        base = base_ppn(name)
        if base in product_ids and base not in flows:
            if base in base_routes and base_routes[base] != route:
                ambiguous_routes.add(base)
            base_routes.setdefault(base, route)
    flows.update({base: route for base, route in base_routes.items() if base not in ambiguous_routes})
    data['flows'] = flows
    patterns = route_patterns()

    def record_problem(target, key, error):
        if not allow_partial:
            raise error
        target.setdefault(key, []).append(str(error))

    for m in mps_rows:
        try:
            validate_platform(m['platform'], 'PPN ' + m['ppn'])
        except ValueError as error:
            record_problem(order_issues, m['ppn'], error)

    for index, lot in enumerate(data['lots']):
        require(isinstance(lot, list) and len(lot) >= 9, 'Lot 明细需要完整的 9 个字段')
        require(isinstance(lot[0], str) and lot[0].strip(), 'LotID 不能为空')
        flow_name = flow_product(lot[0], lot[1], flows)
        product = base_ppn(flow_name)
        key = row_key(index)
        quantity = lot[3]
        if number(quantity) and quantity == int(quantity) and quantity >= 0:
            wafer_totals[product] = wafer_totals.get(product, 0) + quantity
        try:
            require(product in product_ids, 'Lot 引用未知 PPN：' + lot[0])
            require(flow_name == product or product not in flows or flows.get(flow_name) == flows[product],
                    'Lot 的完整产品路线与基名路线不一致：' + lot[0] + ' / ' + flow_name)
            lot[1] = product
            if len(lot) > 10:
                mes_key = identifier(lot[10])
                require(bool(mes_key) and mes_key not in mes_lot_keys, 'Lot 的 MES 唯一键不能为空或重复：' + lot[0])
                mes_lot_keys.add(mes_key)
            require(number(quantity) and quantity == int(quantity) and 1 <= quantity <= 25,
                    'Lot 的 wafer 片数必须为 1 至 25 的整数：' + lot[0])
            validate_platform(lot[2], 'Lot ' + lot[0])
            require(set(split_platforms(lot[2])) <= platforms[product],
                    'Lot 的 Platform 超出该 PPN 允许的机台组：' + lot[0])
            for field, label in ((4, 'Release Time'), (6, 'Weekly Due'), (7, 'Monthly Due')):
                try:
                    date(lot[field])
                except (ValueError, TypeError) as error:
                    raise ValueError('Lot %s 的 %s 无效：%s' % (lot[0], label, lot[field])) from error
        except ValueError as error:
            record_problem(lot_issues, key, error)
    for m in mps_rows:
        ppn = m['ppn']
        try:
            actual_wafers = wafer_totals.get(ppn, 0)
            require(actual_wafers == m['mps'],
                    f'产品 {ppn} 的 Lot 明细合计 {actual_wafers:g} 片，MPS 为 {m["mps"]:g} 片，两者须一致')
            require(ppn not in ambiguous_routes, '产品基名匹配到多条不同路线：' + ppn)
            route = flows.get(ppn)
            require(bool(route), '产品缺少路线：' + ppn)
            steps = [op[0] for op in route]
            require(steps in patterns,
                    '产品 STEP 顺序不属于已确认的七种路线：' + ppn + ' / ' + ','.join(steps))
            for op in route:
                require(len(op) == 3, '工序需包含 STEP、Recipe、Time：' + ppn)
                if op[0].startswith('CP'):
                    require(op[1] in recipe_ids, 'CP Recipe 缺少候选针卡：' + op[1])
                    require(number(op[2]) and op[2] > 0, 'CP Time 必须为有限正数：' + ppn)
                elif op[0] == 'BAKE':
                    require(op[1] in ('210C24H', '250C24H'), 'BAKE Recipe 无效：' + ppn)
                elif op[0] == 'QTIME1':
                    require(str(op[1]) in ('7', '14', '28'), 'QTIME1 Recipe 无效：' + ppn)
        except ValueError as error:
            record_problem(order_issues, ppn, error)
    for constraint in data.get('constraints') or []:
        require(constraint.get('eqp') in cp_ids, '禁加工引用未知 CP 机台：' + str(constraint.get('eqp')))
        if constraint.get('recipe') not in recipe_ids:
            message = '禁加工引用未知 Recipe：' + str(constraint.get('recipe')) + ' / ' + constraint['eqp']
            require(allow_partial, message)
            warnings.append(message)
        require(not constraint.get('type') or clean_type(constraint['type']) == machines[constraint['eqp']]['type'],
                '禁加工 TYPE 与机台不一致：' + constraint['eqp'])
    weekly_keys, week_spans = set(), {}
    for weekly in data.get('weekly') or []:
        key = (base_ppn(weekly['ppn']), weekly['week'])
        require(key[0] in product_ids and key not in weekly_keys, '周目标 PPN 无效或 PPN/Week 重复')
        weekly_keys.add(key)
        weekly['ppn'] = key[0]
        require(number(weekly['target']) and weekly['target'] >= 0 and weekly['target'] == int(weekly['target']),
                '周目标必须为非负整数 wafer 数')
        if weekly.get('targetLots') is not None:
            value = weekly['targetLots']
            require(number(value) and value >= 0 and value == int(value), '周目标 Target Lots 须为非负整数')
        span = (date(weekly['start']), date(weekly['end']) + timedelta(days=1))
        require(span[0] < span[1], '周目标日期范围无效')
        require(weekly['week'] not in week_spans or week_spans[weekly['week']] == span,
                '同一 Week 的日期范围必须一致：' + weekly['week'])
        week_spans[weekly['week']] = span
    spans = sorted(week_spans.values())
    require(all(spans[i][0] >= spans[i - 1][1] for i in range(1, len(spans))), '不同 Week 的日期范围不能重叠')
    if 'actuals' in data:
        actuals = data['actuals']
        require(actuals is None or isinstance(actuals, list), '实际完成量必须为记录列表')
        actual_ids = {}
        for row in actuals or []:
            require(isinstance(row, dict), '实际完成量记录必须为对象')
            key, product = identifier(row.get('id')), base_ppn(row.get('ppn'))
            require(key and product, '完工事件 ID、PPN 不能为空')
            quantity = row.get('wafers')
            require(number(quantity) and quantity >= 0 and quantity == int(quantity),
                    '实际完成片数必须为非负整数：' + key)
            completed = date(row.get('completedAt'))
            signature = (product, completed.timestamp(), quantity,
                         identifier(row.get('lotId')), identifier(row.get('mesLotKey')))
            if key in actual_ids:
                require(actual_ids[key] == signature, '相同完工事件 ID 的内容不一致：' + key)
                continue
            actual_ids[key] = signature
            row.update(id=key, ppn=product, wafers=int(quantity))
    if 'downtime' in data:
        require(isinstance(data['downtime'], list), 'CP 宕机必须为记录列表')
        for row in data['downtime']:
            require(isinstance(row, dict), 'CP 宕机记录必须为对象')
            row['eqp'] = identifier(row.get('eqp'))
            require(row['eqp'] in cp_ids, '宕机引用未知 CP 机台：' + row['eqp'])
            require(date(row.get('start')) < date(row.get('end')), 'CP 宕机结束必须晚于开始')
    if 'utilizationWindow' in data:
        window = data['utilizationWindow']
        require(isinstance(window, dict), '利用率统计窗必须为对象')
        month_start = date(data['meta']['start'])
        require(month_start <= date(window.get('start')) <= date(window.get('end'))
                <= month_start + timedelta(days=data['meta']['days']),
                '利用率统计窗须位于排产期间内')
    data['wip'] = resolve_wip(data)
    occupied = {}
    for w in data['wip']:
        lid, eqp = w['lotId'], w.get('eqp', '')
        # Empty resource means the lot is in a waiting stage; it is still excluded.
        if not eqp:
            require(not w.get('card') and not w.get('chamber') and not w.get('recipe'),
                    '等待中的在制 Lot 不应填写针卡、Recipe 或腔体')
            continue
        require(eqp in machines or eqp in bake_ids, '在制机台不存在：' + eqp)
        start, end = date(w['start']), date(w['end'])
        require(end > start, '在制任务结束时间必须晚于开始时间')
        resource = eqp
        if eqp in bake_ids:
            resource = w.get('chamber', '')
            require(resource in chamber_ids and resource.startswith(eqp + '-'), 'BAKE 在制必须选择所属腔体')
            require(not w.get('card') and not w.get('recipe'), 'BAKE 在制不应填写 CP 针卡或 Recipe')
        else:
            require(not w.get('chamber'), 'CP 在制不应填写 BAKE 腔体')
            require(not w.get('step') or w['step'] in ('CP1', 'CP2', 'CP3', 'CP4'),
                    'CP 在制工序仅允许 CP1、CP2、CP3、CP4')
            card = w.get('card') or machines[eqp].get('card')
            require(bool(card), 'CP 在制需要针卡类型')
            if w.get('card') and not w.get('cardInferred'):
                require(card_type_allows(card_restrictions, card, machines[eqp]['type']),
                        'CP 在制实装针卡与明确 TYPE 声明冲突：%s / %s' % (eqp, card))
            if not w.get('card'):
                w['cardInferred'] = True
            w['card'] = card
            require(not any(row['eqp'] == eqp and date(row['start']) < end and date(row['end']) > start
                            for row in data.get('downtime', [])), 'CP 在制与宕机时间冲突：' + eqp)
        for a, b, other in occupied.get(resource, []):
            if start < b and end > a:
                require(eqp in bake_ids and (start, end) == (a, b), '在制资源时间冲突：' + resource)
        occupied.setdefault(resource, []).append((start, end, w['lotKey']))
    for resource, entries in occupied.items():
        if resource in chamber_ids:
            groups = {}
            for a, b, lid in entries:
                groups.setdefault((a, b), []).append(lid)
            for group in groups.values():
                require(len(group) <= 4, 'BAKE 在制组批超过 4 lot')
    for key in ('borrow', 'pm'):
        for p in data[key]:
            require(p['eqp'] in (cp_ids if key == 'borrow' else set(ids) | bake_ids), '计划引用未知或不适用机台：' + p['eqp'])
            require(number(p['hours']) and 0 < p['hours'] <= 744, '计划时长必须大于 0 且不超过 744 小时')
            require(type(p.get('executed', False)) is bool and type(p.get('cancelled', False)) is bool,
                    '预约的执行、人工取消标记须为布尔值')
            require(not (p.get('executed') and p.get('cancelled')), '预约不能同时标记为已执行和人工取消')
            if key == 'borrow':
                require(0.6 <= p['hours'] <= 24, '借机时数必须为 0.6 至 24 小时')
                require(not p.get('executed') or bool(p.get('actualStart') or p.get('start')), '已执行借机必须填写实际开始时间')
                date(p.get('start') or p['date'])
                if p.get('start') and p.get('date'):
                    require(date(p['start']).astimezone(CST).date() == date(p['date']).astimezone(CST).date(), '借机 start 必须在指定 DATE 当天')
                if p.get('actualStart'):
                    actual = date(p['actualStart']).astimezone(CST)
                    require(8 <= actual.hour < 15 or actual.hour == 15 and actual.minute == actual.second == actual.microsecond == 0,
                            '借机实际开始时间须在 08:00 至 15:00 之间')
            else:
                early, due, over = [date(p[k]).astimezone(CST).date() for k in ('early', 'due', 'over')]
                require(early <= due <= over, 'PM 日期必须满足 Early ≤ Due ≤ Over')
                if p.get('start'):
                    s = date(p['start']).astimezone(CST)
                    require(s.date() >= early and (s + timedelta(hours=p['hours']) - timedelta(microseconds=1)).date() <= over, 'PM 指定时间超出维护窗口')
                require(not p.get('executed') or bool(p.get('actualStart') or p.get('start')), '已执行 PM 必须填写实际开始时间')
                if p.get('actualStart'):
                    actual = date(p['actualStart']).astimezone(CST)
                    require(early <= actual.date() and (actual + timedelta(hours=p['hours']) - timedelta(microseconds=1)).date() <= over,
                            'PM 实际开始时间超出维护窗口')
    # Preserve source row numbers (including WIP keys) and the original MPS.
    # Recompute exclusions at every validation boundary.
    data.pop('importDiagnostics', None)
    if order_issues or lot_issues or warnings:
        excluded_lots = []
        excluded_wafers_by_product = {}
        targets = {m['ppn']: m['mps'] for m in mps_rows}
        for index, lot in enumerate(data['lots']):
            key, product = row_key(index), base_ppn(lot[1])
            reasons = order_issues.get(product, []) + lot_issues.get(key, [])
            if not reasons:
                continue
            quantity = lot[3]
            known_quantity = quantity if number(quantity) and quantity >= 0 and quantity == int(quantity) else None
            excluded_lots.append({'lotKey': key, 'lotId': lot[0], 'ppn': product,
                                  'wafers': known_quantity, 'reasons': reasons})
            if product in targets and known_quantity is not None:
                excluded_wafers_by_product[product] = excluded_wafers_by_product.get(product, 0) + known_quantity
        orders = [{'ppn': ppn, 'sourcePpns': data['meta'].get('sourcePpns', {}).get(ppn, [ppn]),
                   'mps': targets[ppn], 'reasons': reasons} for ppn, reasons in order_issues.items()]
        excluded_mps = sum(targets[ppn] if ppn in order_issues else min(targets[ppn], excluded_wafers_by_product.get(ppn, 0))
                           for ppn in targets)
        data['importDiagnostics'] = {
            'originalMps': sum(targets.values()), 'excludedMps': excluded_mps,
            'excludedWafers': sum(row['wafers'] or 0 for row in excluded_lots),
            'excludedOrders': orders, 'excludedLots': excluded_lots, 'warnings': warnings,
        }
    return data
