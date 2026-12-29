/* Core: state, helpers, data loading, scheduling run, navigation. */
(function () {
  'use strict';

  var A = window.TSApp = window.TSApp || {};
  var SCHED = window.TestingScheduler;
  var DAY = 86400000, HOUR = 3600000;

  A.DAY = DAY; A.HOUR = HOUR;
  A.$ = function (s, root) { return (root || document).querySelector(s); };
  A.$$ = function (s, root) { return Array.prototype.slice.call((root || document).querySelectorAll(s)); };
  A.SCHED = SCHED;
  A.PLATFORM_COLORS = { E1: '#3b74ff', E2: '#0fa8a0', E3: '#7966d8', E4: '#d48224', E5: '#3685ac' };
  A.RECIPE_COLORS = { '210C24H': '#d28b35', '250C24H': '#c35b58' };
  A.ICONS = {
    target: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/></svg>',
    gantt: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 5h10M4 12h16M4 19h7"/><rect x="3" y="3" width="4" height="4" rx="1"/><rect x="15" y="10" width="5" height="4" rx="1"/><rect x="11" y="17" width="6" height="4" rx="1"/></svg>',
    database: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v7c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12v7c0 1.7 3.6 3 8 3s8-1.3 8-3v-7"/></svg>'
  };
  A.TITLES = {
    mps: ['MPS 达成', 'Excel MPS 与算法完成量'],
    gantt: ['排产甘特', '机台与腔体时间轴'],
    inputs: ['输入与配置', '数据、机台与计划']
  };
  A.SHEET_ORDER = ['MPS', 'EQP', '针卡', '测试flow&工时', '借机计划', 'PM计划', '约束条件'];

  A.state = {
    data: null, config: null, mode: 'loading', result: null,
    options: {},
    view: 'mps',
    mps: { q: '', platform: 'all' },
    gantt: { mode: 'all', range: '1d', anchor: 0, platform: 'all', q: '', ppn: '' },
    inputs: { sheet: 'MPS', q: '' },
    ganttRegions: [], ganttRows: [], ganttGeom: null
  };
  A.stateRef = A.state;

  A.esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]; }); };
  A.pct = function (v, d) { return (v * 100).toFixed(d == null ? 1 : d) + '%'; };
  A.num = function (v) { return Math.round(v).toLocaleString('en-US'); };
  A.fmtDate = function (ms) { if (ms == null || !isFinite(ms)) return '—'; var d = new Date(ms + 8 * HOUR); return (d.getUTCMonth() + 1) + '/' + d.getUTCDate(); };
  A.fmtDateTime = function (ms) { return ms != null && isFinite(ms) ? A.fmtDate(ms) + ' ' + SCHED.fmt(ms, false) : '—'; };
  A.pad2 = function (n) { return n < 10 ? '0' + n : '' + n; };
  A.bar = function (v, cls) { return '<div class="bar ' + (cls || '') + '"><span style="width:' + (Math.max(0, Math.min(1, v)) * 100).toFixed(1) + '%"></span></div>'; };
  A.pfBadge = function (p) { return '<span class="platform-badge pf-' + A.esc(p) + '">' + A.esc(p) + '</span>'; };
  A.boot = function () {
    A.$$('[data-icon]').forEach(function (el) {
      el.outerHTML = '<span class="nav-ico">' + (A.ICONS[el.getAttribute('data-icon')] || '') + '</span>';
    });
    A.bindShell();
    var h = (location.hash || '').replace('#', '');
    if (A.TITLES[h]) A.state.view = h;
    window.DataLoader.load().then(function (res) {
      A.state.data = res.data;
      A.state.config = res.config;
      A.state.mode = res.mode;
      A.state.options = res.config.schedulerOptions;
      A.updateSourceCard();
      A.syncNav();
      A.runSchedule(false);
    }).catch(function (err) {
      console.error(err);
      A.hideLoading();
      A.$('#run-chip').textContent = '数据读取失败';
      A.$('#source-status').textContent = 'XMC-CP 数据读取失败';
      A.$('#content').innerHTML = '<div class="error-box"><b>数据加载失败</b>\n' + A.esc(err.message) + '</div>';
    });
  };

  A.updateSourceCard = function () {
    var d = A.state.data, meta = d.meta || {};
    var name = A.$('#source-name'), sub = A.$('#source-meta'), status = A.$('#source-status'), note = A.$('#source-note');
    if (name) name.textContent = (meta.source || 'XMC-CP').split(/[\\/]/).pop();
    if (sub) sub.textContent = (meta.month || '') + ' · ' + A.num(d.mps.reduce(function(s,m){return s+m.mps;},0)) + ' wafer / ' + A.num(d.lots.length) + ' lots';
    if (status) status.textContent = 'XMC-CP 数据已载入';
    if (note) note.textContent = 'Excel 只读';
  };

  A.bindShell = function () {
    A.$('#nav').addEventListener('click', function (e) {
      var b = e.target.closest('[data-view]');
      if (b) A.navigate(b.getAttribute('data-view'));
    });
    A.$('#btn-run').addEventListener('click', function () { A.runSchedule(true); });
    A.$('#btn-import').addEventListener('click', A.openExcelImport);
    A.$('#btn-settings').addEventListener('click', function () { A.openSettings(); });
    A.$('#drawer-close').addEventListener('click', function () { A.closeDrawer(); });
    A.$('#drawer-scrim').addEventListener('click', function () { A.closeDrawer(); });
    A.$('#modal-close').addEventListener('click', function () { A.closeModal(); });
    A.$('#modal-cancel').addEventListener('click', function () { A.closeModal(); });
    A.$('#modal-apply').addEventListener('click', function () { A.applySettings(); });
    A.$('#modal').addEventListener('click', function (e) { if (e.target.id === 'modal') A.closeModal(); });
    window.addEventListener('hashchange', function () {
      var v = (location.hash || '').replace('#', '');
      if (A.TITLES[v] && v !== A.state.view) { A.state.view = v; A.syncNav(); A.renderView(); }
    });
  };

  A.syncNav = function () {
    A.$$('.nav-item').forEach(function (b) { b.classList.toggle('active', b.getAttribute('data-view') === A.state.view); });
    A.$$('.view').forEach(function (v) { v.classList.toggle('active', v.id === 'view-' + A.state.view); });
    A.$('#page-title').textContent = A.TITLES[A.state.view][0];
    A.$('#page-sub').textContent = A.TITLES[A.state.view][1];
  };

  A.navigate = function (view) {
    if (!A.TITLES[view]) return;
    A.state.view = view;
    history.replaceState(null, '', '#' + view);
    A.syncNav();
    A.renderView();
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  A.openExcelImport = function () {
    if (A.state.mode !== 'server') {
      A.toast('Excel 导入需要启动后端服务：运行 python3 run.py 后访问 http://127.0.0.1:8080');
      return;
    }
    A.navigate('inputs');
    var input = A.$('#cfg-file');
    if (input) input.click();
  };

  A.applyResult = function (result) {
    var previous = A.state.result;
    if (!previous || previous.inputSha256 !== result.inputSha256) {
      Object.assign(A.state.gantt, {anchor: result.start, platform: 'all', ppn: '', q: ''});
      A.state.mps = {q: '', platform: 'all'};
    }
    A.lastError = '';
    A.state.result = result;
    A.$('#run-chip').textContent = (result.cached ? '已载入' : '求解完成') + ' · ' + result.status;
    A.renderView();
    if (result.diagnosticError) A.toast('诊断保存失败，' + result.diagnosticError);
  };

  A.runSchedule = async function (refresh) {
    if (!A.state.data) return;
    A.showLoading(refresh ? 'XMC-CP 正在重新排产' : '正在载入 XMC-CP 排程', A.num(A.state.data.lots.length) + ' Lot');
    try {
      var result = await SCHED.run(A.state.data, A.state.options, refresh, refresh ? '手动重排' : '首次加载');
      A.applyResult(result);
    } catch (err) {
      A.$('#run-chip').textContent = A.state.result ? '重排失败 · 显示上次结果' : '排产未完成';
      A.lastError = err.message;
      A.navigate('diagnostics');
    } finally {
      A.hideLoading();
    }
  };

  var loadingTimer;
  A.showLoading = function (title, sub) {
    var start = Date.now();
    A.$('#loading-title').textContent = title;
    A.$('#loading-sub').textContent = sub;
    A.$('#loading').classList.add('show');
    A.$('#btn-run').disabled = true;
    clearInterval(loadingTimer);
    loadingTimer = setInterval(function () {
      A.$('#loading-sub').textContent = sub + ' · 已等待 ' + Math.floor((Date.now() - start) / 1000) + ' 秒';
    }, 1000);
  };
  A.hideLoading = function () {
    clearInterval(loadingTimer);
    A.$('#loading').classList.remove('show');
    A.$('#btn-run').disabled = false;
  };
  A.toast = function (msg) {
    var el = A.$('#toast'); el.textContent = msg; el.classList.add('show');
    clearTimeout(el._t); el._t = setTimeout(function () { el.classList.remove('show'); }, 3200);
  };
  A.renderView = function () {
    if (A.state.view === 'diagnostics') { A.loadDiagnostics(); return; }
    if (!A.state.data) return;
    if (A.state.view === 'inputs') { A.renderInputs(); return; }
    if (!A.state.result) {
      A.$('#view-' + A.state.view).innerHTML = '<div class="note-card">' + A.esc(A.lastError || '正在载入排程') + '</div>';
      return;
    }
    if (A.state.view === 'mps') A.renderMps();
    else if (A.state.view === 'gantt') A.renderGantt();
  };

  window.addEventListener('DOMContentLoaded', A.boot);
})();
