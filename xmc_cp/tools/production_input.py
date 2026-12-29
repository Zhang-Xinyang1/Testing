"""Map upstream JSON field names to the production solver's input contract."""

LOT_FIELDS = ('lotId', 'ppn', 'platform', 'waferQty', 'releaseTime',
              'targetWeek', 'weeklyDue', 'monthlyDue', 'priority')


def _map_record(record, aliases):
    # Aliases are canonical field name -> source field name.
    result = dict(record)
    for target, source in aliases.items():
        if source in record:
            result[target] = record[source]
    return result


def adapt_input(data, mapping=None):
    """Translate field names at the I/O boundary, preserving row order and values."""
    mapping = {} if mapping is None else mapping
    if not isinstance(mapping, dict):
        raise ValueError('输入映射必须是 JSON 对象')
    permitted = {'input', 'meta', 'mps', 'lots', 'eqp', 'lotProgress', 'active', 'flows',
                 'recipes', 'bakeResources', 'wip', 'pm', 'borrow', 'downtime',
                 'constraints', 'actuals', 'weekly'}
    for section, aliases in mapping.items():
        if (section not in permitted or not isinstance(aliases, dict)
                or any(not isinstance(source, str) or not source for source in aliases.values())):
            raise ValueError(f'无效输入字段映射：{section}')
    data = _map_record(data, mapping.get('input', {}))
    for name in ('meta', 'bakeResources'):
        if name in data:
            data[name] = _map_record(data[name], mapping.get(name, {}))
    for name in ('mps', 'eqp', 'recipes', 'wip', 'pm', 'borrow', 'downtime',
                 'constraints', 'actuals', 'weekly'):
        if name in data and data[name] is not None and name in mapping:
            data[name] = [_map_record(row, mapping[name]) for row in data[name]]
    if 'flows' in mapping:
        flows = {}
        for product, route in data.get('flows', {}).items():
            operations = []
            for op in route:
                if isinstance(op, dict):
                    fields = _map_record(op, mapping['flows'])
                    op = [fields['step'], fields['recipe'], fields['time']]
                operations.append(op)
            flows[product] = operations
        data['flows'] = flows
    lots = []
    for row in data.get('lots') or []:
        if isinstance(row, dict):
            source = _map_record(row, mapping.get('lots', {}))
            source.setdefault('targetWeek', '')
            source.setdefault('weeklyDue', source.get('dueAt') or source.get('monthlyDue'))
            source.setdefault('monthlyDue', source.get('dueAt'))
            try:
                row = [source[field] for field in LOT_FIELDS]
            except KeyError as exc:
                raise ValueError(f"Lot {source.get('lotId', '')} 缺少字段 {exc.args[0]}") from exc
            mes_key = source.get('mesLotKey') or source.get('lotKey')
            if source.get('mesLotKey') and source.get('lotKey') and source['mesLotKey'] != source['lotKey']:
                raise ValueError('同一 Lot 的 mesLotKey 与 lotKey 不一致')
            if 'dueAt' in source or mes_key:
                row.append(source.get('dueAt') or source['monthlyDue'])
            if mes_key:
                row.append(mes_key)
        lots.append(row)
    data['lots'] = lots
    if 'lotProgress' in data and data['lotProgress'] is not None:
        progress = [_map_record(row, mapping.get('lotProgress', {})) for row in data['lotProgress']]
        for row in progress:
            if row.get('active') is not None:
                row['active'] = _map_record(row['active'], mapping.get('active', {}))
        data['lotProgress'] = progress
    return data
