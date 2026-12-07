/* Diagnostics stay on the deployment's own server; no external transmission. */
(function () {
  'use strict';
  var A = window.TSApp, esc = A.esc;
  A.TITLES.diagnostics = ['排产诊断', '问题编号 · 内网明细 · 前后对比'];
  var reports = [], failure = '', trigger = '首次加载', planState = {status:'none'}, busy = false;
  function endpoint(name) { var base = window.APP_BASE || '/'; return base.replace(/\/?$/, '/') + 'api/' + (name || 'runs'); }
  A.diagnosticsTrigger = function () { return trigger; };
  function pick(object, keys) {
    var out = {}; keys.forEach(function (key) { out[key] = object[key]; }); return out;
  }
  A.recordDiagnostics = async function (result, error, snapshot) {
    if (A.state.mode !== 'server') { failure = '静态模式不保存诊断，请使用 Python 服务地址。'; return; }
    if (result && result.productionRun) {
      var receipt = result.productionRun;
      planState = receipt.planState;
      if (receipt.report) reports = [receipt.report].concat(reports.filter(function (row) {return row.id !== receipt.report.id;}))
        .sort(function (a, b) {return b.id.localeCompare(a.id);}).slice(0,20);
      failure = receipt.archiveError || '';
      trigger = '手动重排';
      return;
    }
    var input = JSON.parse(JSON.stringify(snapshot ? snapshot.input : A.state.data));
    var options = snapshot ? snapshot.options : A.state.options;
    // Operational timestamps do not alter the scheduling input identity.
    delete input.meta.loadedAt; delete input.meta.configPath;
    var output = result ? {
      cpTasks: result.cpTasks.map(function (t) { return pick(t, ['kind','lotId','lotKey','prod','step','recipe','machine','card','start','end','blockStart','opIndex','timePerWafer','duration','wafer','setupCategory','recipePrepMs','cardPrepMs']); }),
      batches: result.batches.map(function (b) { return {id:b.id, chamber:b.chamber, lots:b.lots.map(function (l) {return {id:l.id, key:l.key};}), wafers:b.wafers, start:b.start,end:b.end,processStart:b.processStart,processEnd:b.processEnd,recipe:b.recipe}; }),
      lots: result.lots.map(function (l) {return pick(l,['id','key','prod','wafer','complete','routeTasks','unscheduledReason']);}),
      machines: (result.machines || []).map(function (m) { return pick(m, ['id','changeoverCounts','changeoverCount']); }),
      metrics: pick(result.metrics, ['changeovers']), changeovers: result.changeovers, importDiagnostics: result.importDiagnostics,
      borrows: result.borrows, pmRecords: result.pmRecords, runMs: result.runMs,
      optimization: result.optimization, trials: result.trials, options: result.options
    } : null;
    try {
      var response = await fetch(endpoint(), {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({input:input, options:options,result:output,error:error ? error.message : null,trigger:trigger})});
      var body = await response.json(); if (!response.ok) throw new Error(body.error || '记录失败');
      reports.unshift(body.report); reports = reports.slice(0,20); failure = '';
    } catch (err) { failure = '诊断未保存：' + err.message; }
    trigger = '手动重排';
  };
  A.refreshScheduleHistory = async function () {
    if (A.state.mode !== 'server') return;
    try {
      var response = await fetch(endpoint(), {cache:'no-store'}), body = await response.json();
      if (!response.ok) throw new Error(body.error || '读取失败');
      reports = body.runs;
      if (body.planState) planState = body.planState;
      failure = '';
    } catch (err) { failure = '记录读取失败：' + err.message; }
    if (A.state.view === 'diagnostics') A.renderDiagnostics();
  };

  function scoresText(scores) {
    function known(value) { return Number.isFinite(value) ? A.num(value) : '未知'; }
    return '预计 ' + known(scores.completedWafers) + ' / ' + known(scores.plannedWafers) + ' 片 · 月内换线 ' +
      known(scores.monthlyChangeovers) + ' 次 · 全程换线 ' + known(scores.wholeScheduleChangeovers) + ' 次';
  }

  function fixedControls() {
    var state = planState, fixed = state.runId, disabled = busy ? ' disabled' : '';
    var reason = {'input-changed':'排产输入已变化', 'options-changed':'实际生效的生产参数已变化',
      'engine-changed':'排产程序版本已变化', 'input-unavailable':'当前配置没有可用数据', 'damaged-file':'固定方案文件校验失败'};
    var receipt = A.state.result && A.state.result.productionRun;
    var displaying = receipt && receipt.reusedFixed && receipt.report && receipt.report.id === fixed;
    var label = state.status === 'active' ? (displaying ? '正在查看固定排程' : '当前输入已有固定方案，可直接切回') : (state.status === 'none' ? '当前没有固定方案' :
      '固定方案暂不可用 · ' + (reason[state.reason] || '请刷新历史'));
    var html = '<div class="card production-config"><div class="card-head"><h3>固定排程方案</h3></div><div class="card-body"><p>' + esc(label) + '</p>';
    if (fixed) html += '<p>' + esc(fixed) + ' · ' + esc(scoresText(state.scores)) + '</p><details class="config-details">' +
      '<summary>固定方案的输入标识、程序版本和实际参数</summary><p>程序 ' + esc(state.engineVersion) + ' · 输入 ' +
      esc(state.inputHash) + '</p><pre class="config-json">' + esc(JSON.stringify(state.parameters,null,2)) + '</pre></details>';
    html += '<p class="config-hint">生产模式固定使用当前生产控制参数，包括 GA 种子 73129、候选预算 16。重新试跑求解当前数据，旧批次偏置和工序调整不会带入。</p>' +
      '<div class="source-actions">' + (state.status === 'active' ? '<button class="btn ghost" id="diag-use-fixed"' + disabled + '>使用已固定排程</button>' : '') +
      '<button class="btn ghost" id="diag-trial"' + disabled + '>按生产参数重新试跑</button>' +
      (fixed || state.status === 'invalid' ? '<button class="btn ghost" id="diag-unfix"' + disabled + '>解除固定</button>' : '') +
      '</div>' + (busy ? '<p role="status">正在核验固定方案，旧记录重算可能需要数分钟。</p>' : '') + '</div></div>';
    return html;
  }
  A.renderDiagnostics = function () {
    var latest = reports[0], html = '<div class="source-hero"><div><div class="source-title">排产诊断</div><div class="source-sub">明细仅在内网查看，不提供导出。</div></div><button class="btn ghost" id="diag-refresh">刷新记录</button></div>';
    var production = A.state.config && A.state.config.production;
    if (failure) html += '<div class="note-card" role="status">' + esc(failure) + '</div>';
    if (production) html += fixedControls();
    if (!latest) html += '<div class="note-card">暂无记录。完成一次排产后自动检查。</div>';
    else {
      html += '<div class="card production-config"><div class="card-head"><h3>' + esc(latest.version) + ' · ' + esc(latest.time.slice(0,19).replace('T',' ')) + '</h3></div><div class="card-body"><p>运行编号：' + esc(latest.id) + '</p><div class="note-card">简短反馈：' + esc(latest.feedback) + '</div>';
      if (latest.comparison && latest.comparison.sameInput) { var c=latest.comparison; html += '<p>同口径比较：' + (c.completedDelta === null ? '' : '完成 wafer 量 ' + (c.completedDelta>=0?'+':'') + c.completedDelta + ' wafer') + (c.newCodes.length ? ' · 新增 '+esc(c.newCodes.join('、')) : '') + '</p>'; }
      html += '<p class="config-hint">仅检查列出的规则，不代表全部业务约束通过。“待核查”不是已确定的根因。</p>';
      if (!latest.findings.length) html += '<div class="note-card">未发现已检查项异常。</div>';
      latest.findings.forEach(function (f) {
        html += '<details class="config-details"><summary>' + esc(f.code) + ' · ' + esc(f.title) + ' · ' + f.count + ' 项 · ' + esc(f.certainty) + '</summary><p>' + esc(f.action) + '</p><ul>' + f.details.map(function (detail) {return '<li>'+esc(detail)+'</li>';}).join('')+'</ul>' + (f.count>20?'<p>仅展示前 20 条。</p>':'') + '</details>';
      });
      html += '</div></div>';
    }
    html += '<details class="config-details"' + (production ? ' open' : '') + '><summary>最近运行 · ' + reports.length + '</summary>' + reports.map(function (r) {
      var info = r.scores ? scoresText(r.scores) : (r.completed == null ? '失败' : r.completed + ' ' + (r.unit || 'lot'));
      var comparison = r.sameBasisComparison;
      var row = '<p>' + esc(r.time.slice(0,19).replace('T',' ')) + ' · ' + esc(r.trigger) + ' · ' + esc(info) +
        ' · ' + esc(r.findings.map(function (f) {return f.code;}).join('、') || '无异常');
      if (comparison) row += ' · 同口径较上次' + (comparison.outcome > 0 ? '更优' : comparison.outcome < 0 ? '较低' : '持平');
      if (production) {
        if (r.source !== 'production-server' && !r.failed) row += ' · 旧记录未重新核验';
        if (r.legacyMetricConflicts && r.legacyMetricConflicts.length) row += ' · 历史指标有矛盾';
        if (r.id === planState.runId) row += ' · 已固定';
        else if (r.canFix || r.legacyReplayAvailable) row += ' <button class="btn ghost small" data-fix-run="' + esc(r.id) +
          '" data-fix-legacy="' + (r.legacyReplayAvailable ? '1' : '0') + '"' + (busy ? ' disabled' : '') + '>' +
          (r.legacyReplayAvailable ? '核验并固定旧记录' : planState.runId ? '替换固定方案' : '固定此方案') + '</button>';
        else if (!r.failed && r.source !== 'production-server') row += ' · 旧记录缺可核验轨迹，可重新排产后固定';
      }
      return row + '</p>';
    }).join('')+'</details>';
    A.$('#view-diagnostics').innerHTML = html;
  };
  document.addEventListener('click', async function (e) {
    var id=e.target.id;
    if (id==='diag-refresh') await A.refreshScheduleHistory();
    if (id==='diag-trial' && !busy) {
      trigger = '按生产参数试跑';
      await A.runSchedule({forceRecompute:true});
    }
    if (id==='diag-use-fixed' && !busy) await A.runSchedule();
    var runId = e.target.dataset && e.target.dataset.fixRun;
    if ((runId || id==='diag-unfix') && !busy) {
      busy = true;
      failure = '';
      A.renderDiagnostics();
      try {
        var selection = {runId:runId || null, expectedRunId:planState.runId || null,
          expectedFixedAt:planState.fixedAt || null, expectedRevision:planState.revision || null,
          legacyReplay:!!(runId && e.target.dataset.fixLegacy === '1')};
        var response = await fetch(endpoint('fixed-plan'), {method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify(selection)}), body = await response.json();
        if (!response.ok) throw new Error(body.error || '固定操作失败');
        planState = body.planState;
        if (runId) await A.runSchedule();
        else if (A.state.result && A.state.result.productionRun) {
          A.state.result.productionRun.planState = planState;
          A.state.result.productionRun.reusedFixed = false;
          A.updateRunChip();
        }
        await A.refreshScheduleHistory();
      } catch (err) { failure = err.message; }
      finally { busy = false; A.renderDiagnostics(); }
    }
    if (['btn-run','cfg-save','cfg-add','cfg-excel','modal-apply'].indexOf(id)>=0) trigger={ 'btn-run':'手动重排','cfg-save':'保存配置','cfg-add':'新增计划','cfg-excel':'恢复参考配置','modal-apply':'切换策略'}[id];
  }, true);
})();
