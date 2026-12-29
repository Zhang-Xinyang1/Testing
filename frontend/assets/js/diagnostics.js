/* Diagnostics stay on the deployment's own server; no external transmission. */
(function () {
  'use strict';
  var A = window.TSApp, esc = A.esc;
  A.TITLES.diagnostics = ['排产诊断', '问题编号 · 内网明细 · 前后对比'];
  var reports = [], failure = '';
  function endpoint() { var base = window.APP_BASE || '/'; return base.replace(/\/?$/, '/') + 'api/runs'; }
  A.loadDiagnostics = async function () {
    try {
      var response = await fetch(endpoint(), {cache: 'no-store'});
      var body = await response.json();
      if (!response.ok) throw new Error(body.error || '读取失败');
      reports = body.runs;
      failure = '';
    } catch (err) {
      failure = '记录读取失败，' + err.message;
    }
    A.renderDiagnostics();
  };
  A.renderDiagnostics = function () {
    var latest = reports[0], html = '<div class="source-hero"><div><div class="source-title">排产诊断</div><div class="source-sub">明细仅在内网查看，不提供导出。</div></div><button class="btn ghost" id="diag-refresh">刷新记录</button></div>';
    if (A.lastError) html += '<div class="note-card">' + esc(A.lastError) + '</div>';
    if (failure) html += '<div class="note-card">' + esc(failure) + '</div>';
    if (!latest) html += '<div class="note-card">暂无记录。完成一次排产后自动检查。</div>';
    else {
      html += '<div class="card production-config"><div class="card-head"><h3>XMC-CP · ' + esc(latest.time.slice(0,19).replace('T',' ')) + '</h3></div>' +
        '<div class="card-body"><p>运行编号 ' + esc(latest.id) + '</p><div class="note-card">' + esc(latest.trigger) + ' · ' +
        (latest.completed == null ? '排产未完成' : '月内完成 ' + A.num(latest.completed) + ' 片') + '</div>';
      if (latest.comparison) { var c=latest.comparison; html += '<p>与上次比较：' + (c.sameInput ? '输入及策略相同' : '输入或策略已变化') + (c.completedDelta === null ? '' : ' · 完成 wafer 量 ' + (c.completedDelta>=0?'+':'') + c.completedDelta + ' wafer') + (c.newCodes.length ? ' · 新增 '+esc(c.newCodes.join('、')) : '') + '</p>'; }
      html += '<p class="config-hint">仅检查列出的规则，不代表全部业务约束通过。“待核查”不是已确定的根因。</p>';
      if (!latest.findings.length) html += '<div class="note-card">未发现已检查项异常。</div>';
      latest.findings.forEach(function (f) {
        html += '<details class="config-details"><summary>' + esc(f.code) + ' · ' + esc(f.title) + ' · ' + f.count + ' 项 · ' + esc(f.certainty) + '</summary><p>' + esc(f.action) + '</p><ul>' + f.details.map(function (detail) {return '<li>'+esc(detail)+'</li>';}).join('')+'</ul>' + (f.count>20?'<p>仅展示前 20 条。</p>':'') + '</details>';
      });
      html += '</div></div>';
    }
    html += '<details class="config-details"><summary>最近运行 · ' + reports.length + '</summary>' + reports.map(function (r) {return '<p>'+esc(r.time.slice(0,19).replace('T',' '))+' · '+esc(r.trigger)+' · '+(r.completed===null?'失败':r.completed+' '+(r.unit||'lot'))+' · '+esc(r.findings.map(function(f){return f.code;}).join('、')||'无异常')+'</p>';}).join('')+'</details>';
    A.$('#view-diagnostics').innerHTML = html;
  };
  document.addEventListener('click', async function (e) {
    if (e.target.id === 'diag-refresh') A.loadDiagnostics();
  });
})();
