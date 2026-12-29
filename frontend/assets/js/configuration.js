/* Configuration is persisted separately from the read-only reference workbook. */
(function () {
  'use strict';
  var A = window.TSApp, esc = A.esc, busy = false;
  var schemas = {
    eqp: [['id', 'EQPID'], ['type', 'TYPE'], ['card', 'Current ProbeCard'], ['recipe', 'Current Recipe'], ['status', 'status', 'status']],
    borrow: [['eqp', '机台', 'machine'], ['date', '借机日期', 'date'], ['hours', '连续小时', 'number']],
    pm: [['eqp', '固定机台', 'resource'], ['early', '最早日期', 'date'], ['due', '期望日期', 'date'], ['over', '最迟完成日期', 'date'], ['hours', '连续小时', 'number'], ['start', '指定开始（可留空）', 'datetime-local']],
  };
  function localTime(value) {
    if (!value) return '';
    var ms = A.SCHED.parseDate(value);
    return isFinite(ms) ? new Date(ms + 8 * A.HOUR).toISOString().slice(0, 16) : '';
  }
  function iso(value) { return value ? value + ':00+08:00' : ''; }
  function input(id, label, value, type) {
    return '<label class="config-field">' + label + '<input class="input" id="cfg-' + id + '" type="' + (type || 'text') + '" value="' + esc(value == null ? '' : value) + '"></label>';
  }
  function jsonBox(key, label, value) {
    return '<details class="config-details"><summary>' + label + '</summary><textarea class="input config-json" id="cfg-' + key + '">' + esc(JSON.stringify(value, null, 2)) + '</textarea></details>';
  }
  function resources(bake) {
    var d = A.state.data, values = d.eqp.filter(function(m){return bake || !/OVEN/i.test(m.type);}).map(function(m){return m.id;});
    return values;
  }
  function rowHTML(key, row, index) {
    return '<tr data-index="' + (index == null ? -1 : index) + '">' + schemas[key].map(function (col) {
      var field = col[0], type = col[2] || 'text', value = row[field] == null ? '' : row[field];
      if (type === 'datetime-local') value = localTime(value);
      if (type === 'date') value = String(value).slice(0, 10);
      var attrs = ' data-field="' + field + '" aria-label="' + esc(col[1]) + '"';
      if (['status', 'machine', 'resource'].indexOf(type) >= 0) {
        var values = type === 'status' ? ['', 'RUN', 'LOST'] : [''].concat(resources(type === 'resource'));
        if (values.indexOf(value) < 0) values.push(value);
        return '<td><select class="select"' + attrs + '>' + values.map(function (v) { return '<option value="' + esc(v) + '"' + (v === value ? ' selected' : '') + '>' + esc(v || '—') + '</option>'; }).join('') + '</select></td>';
      }
      return '<td><input class="input"' + attrs + ' type="' + type + '"' + (type === 'number' ? ' min="0.01" step="any"' : '') + ' value="' + esc(value) + '"></td>';
    }).join('') + '<td><button class="btn ghost small" data-cfg-delete="' + key + '">删除</button></td></tr>';
  }
  function table(key, label, rows) {
    return '<details class="config-details"><summary>' + label + ' · ' + rows.length + ' 条</summary><div class="table-scroll config-editor"><table class="data-table" id="cfg-table-' + key + '"><thead><tr>' + schemas[key].map(function (col) { return '<th>' + col[1] + '</th>'; }).join('') + '<th>操作</th></tr></thead><tbody>' + rows.map(function (row, index) { return rowHTML(key, row, index); }).join('') + '</tbody></table></div><button class="btn ghost small" data-cfg-new="' + key + '">增加一行</button></details>';
  }
  A.configurationHTML = function () {
    var c = A.state.config, d = A.state.data, bake = d.bakeResources;
    return '<div class="card production-config"><div class="card-head"><div><h3>生产配置</h3><p>保存后自动重排，不修改 Excel。</p></div></div><div class="card-body">' +
      '<div class="config-grid">' + '<label class="config-field">Excel 导入（.xlsx）<input class="input" id="cfg-file" type="file" accept=".xlsx"><span id="cfg-file-status">' + esc(c.dataSource.displayName || c.dataSource.path.split(/[\\/]/).pop()) + '</span><span class="config-hint">上传后核对月份并点击“保存并排产”。新文件使用表内机台与计划。</span><input id="cfg-path" type="hidden" value="' + esc(c.dataSource.path) + '"></label>' + input('month', '计划月份', c.dataSource.month, 'month') + input('bake-machines', 'BAKE 台数', bake.machines, 'number') + input('bake-chambers', '每台 BAKE 腔体数', bake.chambers, 'number') + '</div>' +
      '<details class="config-details"><summary>Oracle 数据源 · 预留</summary><p>仅保存连接配置，当前不连接数据库。</p><div class="config-grid">' + input('oracle-host', '主机', (c.oracle || {}).host) + input('oracle-port', '端口', (c.oracle || {}).port || 1521, 'number') + input('oracle-service', 'Service Name', (c.oracle || {}).service) + input('oracle-user', '只读用户名', (c.oracle || {}).user) + input('oracle-env', '密码环境变量名', (c.oracle || {}).passwordEnv || 'ORACLE_PASSWORD') + '</div>' + jsonBox('oracle-views', '业务视图映射', (c.oracle || {}).views || {}) + '<button class="btn ghost" id="cfg-oracle-save">保存 Oracle 配置</button><div id="cfg-oracle-status" role="status"></div></details>' +
      jsonBox('source', 'Sheet 设置', {sheetMap:c.dataSource.sheetMap, headerRow:c.dataSource.headerRow}) + jsonBox('fields', '字段映射', c.fieldMap) +
      '<p class="config-hint">按工作簿映射匹配机台组，物理针卡独占。EQP 含 OVEN 时按表内炉台数和每台 4 腔排产。</p>' +
      table('eqp', '设备', d.eqp) + table('pm', 'PM 计划', d.pm) + table('borrow', '借机计划', d.borrow) +
      '<p class="config-hint">Excel 导入适用于月初待排计划。月中在制、已完成批次和故障续做请使用 XMC-CP 的 JSON 排产接口。</p>' +
      '<div class="source-actions config-actions"><button class="btn primary" id="cfg-save">保存并排产</button><button class="btn ghost" id="cfg-excel">恢复参考配置</button></div>' +
      ((d.planIssues || []).length ? '<div class="note-card">当前计划冲突：' + d.planIssues.map(esc).join('<br>') + '</div>' : '') +
      '<div class="section-title"><h2>添加计划与推荐</h2><p>借机固定原机台推荐时间；PM 在维护窗口内推荐时间。</p></div>' +
      '<div class="config-grid"><label class="config-field">计划类别<select class="select" id="cfg-kind"><option value="borrow">借机</option><option value="pm">PM</option></select></label>' +
      '<label class="config-field">所选机台<select class="select" id="cfg-machine">' + resources(true).map(function (id) { return '<option>' + esc(id) + '</option>'; }).join('') + '</select></label>' +
      input('time', '借机日期', d.meta.month + '-01', 'date') + input('hours', '时长（小时）', 8, 'number') +
      input('early', 'PM 最早日期', d.meta.month + '-01', 'date') + input('due', 'PM 期望日期', d.meta.month + '-03', 'date') + input('over', 'PM 最迟完成日期', d.meta.month + '-05', 'date') + '</div>' +
      '<div class="source-actions config-actions"><button class="btn ghost" id="cfg-recommend">试排并推荐</button><button class="btn primary" id="cfg-add">添加计划并保存</button></div><div id="cfg-result" class="note-card" role="status">推荐后点击添加保存。</div></div></div>';
  };
  function draft() {
    var src = Object.assign({}, A.state.config.dataSource, JSON.parse(A.$('#cfg-source').value)), scheduling = {};
    src.path = A.$('#cfg-path').value.trim();
    src.displayName = A.$('#cfg-file-status').textContent;
    src.type = 'excel';
    src.month = A.$('#cfg-month').value;
    var sameFile = src.path === A.state.config.dataSource.path;
    if (!sameFile) {
      if (A.$('#cfg-bake-machines').value || A.$('#cfg-bake-chambers').value) {
        scheduling.bakeResources = bakeSettings();
      }
      return {dataSource: src, fieldMap: JSON.parse(A.$('#cfg-fields').value), scheduling: scheduling};
    }
    Object.keys(schemas).forEach(function (key) {
      var edited = A.$$('#cfg-table-' + key + ' tbody tr').map(function (tr) {
        var row = Object.assign({}, A.state.data[key][Number(tr.dataset.index)]);
        A.$$('[data-field]', tr).forEach(function (el) {
          var field = el.dataset.field, value = el.value.trim();
          if (el.type === 'datetime-local' && value === localTime(row[field])) return;
          if (el.type === 'date' && value === String(row[field] || '').slice(0, 10)) return;
          if (el.type === 'number') row[field] = Number(value);
          else if (el.type === 'datetime-local') row[field] = iso(value);
          else row[field] = value;
        });
        return row;
      });
      if (A.state.config.scheduling[key] || JSON.stringify(edited) !== JSON.stringify(A.state.data[key])) {
        scheduling[key] = edited;
      }
    });
    if (!A.state.data.eqp.some(function (e) { return /OVEN/i.test(e.type); })) scheduling.bakeResources = bakeSettings();

    return { dataSource: src, fieldMap: JSON.parse(A.$('#cfg-fields').value), scheduling: scheduling };
  }
  function bakeSettings() {
    return {machines: Number(A.$('#cfg-bake-machines').value), chambers: Number(A.$('#cfg-bake-chambers').value)};
  }
  async function request(path, update) {
    var base = window.APP_BASE || '/';
    if (!base.endsWith('/')) base += '/';
    var res = await fetch(base + path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(update)});
    var body = await res.json();
    if (!res.ok) throw new Error(body.error || '配置请求失败');
    return body;
  }
  async function save(update) {
    A.showLoading('正在核对配置并排产', 'XMC-CP');
    var preview = await request('api/preview', update);
    var result = await A.SCHED.run(preview.data, A.state.options, false, '保存配置');
    var body = await request('api/config', update);
    A.state.data = body.data;
    A.state.config = body.config;
    A.updateSourceCard();
    A.applyResult(result);
    A.toast('已保存并排产 · ' + result.status);
  }
  function plan(eqp) {
    var kind = A.$('#cfg-kind').value, time = A.$('#cfg-time').value, hours = Number(A.$('#cfg-hours').value);
    if (!Number.isFinite(hours) || hours <= 0) throw new Error('请输入正数时长');
    if (kind === 'borrow') {
      if (!time || !A.state.data.eqp.some(function(m){return m.id===eqp && !/OVEN/i.test(m.type);})) throw new Error('借机请选择 CP 机台并填写开始时间');
      if (hours<0.6 || hours>24) throw new Error('借机时数需为 0.6–24 小时');
      return {eqp:eqp, date:time.slice(0,10), hours:hours};
    }
    return {eqp:eqp, early:A.$('#cfg-early').value, due:A.$('#cfg-due').value, over:A.$('#cfg-over').value, hours:hours};
  }
  function setBusy(value) {
    busy = value;
    A.$$('.production-config button, .production-config input, .production-config select, .production-config textarea').forEach(function (el) { el.disabled = value; });
  }
  document.addEventListener('change', async function (event) {
    if (event.target.id !== 'cfg-file' || busy) return;
    var file = event.target.files[0]; if (!file) return;
    var status = A.$('#cfg-file-status');
    if (!file.name.toLowerCase().endsWith('.xlsx') || file.size > 20 * 1024 * 1024) { A.toast('请选择不超过 20 MB 的 .xlsx 文件'); event.target.value = ''; return; }
    setBusy(true);
    try {
      var base = window.APP_BASE || '/'; if (!base.endsWith('/')) base += '/';
      var res = await fetch(base + 'api/uploads', {method:'POST', headers:{'Content-Type':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'X-Filename':encodeURIComponent(file.name)}, body:file});
      var result = await res.json(); if (!res.ok) throw new Error(result.error || '上传失败');
      A.$('#cfg-path').value = result.path;
      ['#cfg-bake-machines', '#cfg-bake-chambers'].forEach(function (selector) {
        var field = A.$(selector);
        field.readOnly = false;
        field.value = '';
        field.placeholder = '按 EQP 自动读取，缺少 OVEN 时填写';
      });
      status.textContent = result.name;
      A.$('#cfg-result').textContent = '已上传 ' + result.name + '。请核对计划月份，保存后使用新工作簿内的机台与计划。';
    } catch (err) { A.toast(err.message); event.target.value = ''; }
    finally { setBusy(false); }
  });
  document.addEventListener('click', async function (event) {
    var add = event.target.closest('[data-cfg-new]'), del = event.target.closest('[data-cfg-delete]');
    if (busy) return;
    if (add) { var key = add.dataset.cfgNew; A.$('#cfg-table-' + key + ' tbody').insertAdjacentHTML('beforeend', rowHTML(key, {})); return; }
    if (del) { del.closest('tr').remove(); return; }
    var id = event.target.id;
    if (['cfg-save', 'cfg-add', 'cfg-excel', 'cfg-recommend', 'cfg-oracle-save'].indexOf(id) < 0) return;
    try {
      var cfg = draft(), kind = A.$('#cfg-kind').value, eqp = A.$('#cfg-machine').value;
      var proposal = (id === 'cfg-add' || id === 'cfg-recommend') ? plan(eqp) : null;
      if (proposal) {
        if (cfg.dataSource.path !== A.state.config.dataSource.path) throw new Error('请先保存新工作簿，再添加预约。');
        cfg.scheduling[kind] = (cfg.scheduling[kind] || A.state.data[kind]).concat(proposal);
      }
      setBusy(true);
      if (id === 'cfg-oracle-save') {
        var oracle = {host:A.$('#cfg-oracle-host').value.trim(), port:Number(A.$('#cfg-oracle-port').value), service:A.$('#cfg-oracle-service').value.trim(), user:A.$('#cfg-oracle-user').value.trim(), passwordEnv:A.$('#cfg-oracle-env').value.trim(), views:JSON.parse(A.$('#cfg-oracle-views').value)};
        var saved = await request('api/oracle/config', oracle);
        A.state.config.oracle = saved.oracle;
        A.$('#cfg-oracle-status').textContent = '配置已保存；接口预留，尚未连接数据库。';
      }
      else if (id === 'cfg-recommend') {
        A.showLoading('XMC-CP 正在试排', eqp);
        var preview = await request('api/preview', cfg);
        var trial = await A.SCHED.run(preview.data, A.state.options, false, '预约试排');
        var records = kind === 'pm' ? trial.pmRecords : trial.borrows;
        var appointment = records[records.length - 1];
        A.$('#cfg-result').textContent = appointment.eqp + ' · ' + A.fmtDateTime(appointment.start) + ' → ' +
          A.fmtDateTime(appointment.end) + '。点击“添加计划并保存”后生效。';
      } else {
        if (id === 'cfg-excel') cfg.scheduling = {};
        await save(cfg);
      }
    } catch (err) {
      A.toast(err.message);
      var status = A.$('#cfg-result'); if (status) status.textContent = '未保存：' + err.message;
    } finally { A.hideLoading(); setBusy(false); }
  });
})();
