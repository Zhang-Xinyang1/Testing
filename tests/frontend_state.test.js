const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function environment() {
  const pending = [], records = [], messages = [];
  const window = { addEventListener() {}, TestingScheduler: {run(input, options) {
    return new Promise((resolve, reject) => pending.push({input, options, resolve, reject}));
  }}};
  const context = vm.createContext({window, document: {addEventListener() {}},
    console: {error() {}}, performance: {now: () => 1}});
  const read = file => fs.readFileSync(path.join(__dirname, '../frontend/assets/js', file), 'utf8');
  vm.runInContext(read('core.js'), context);
  const app = window.TSApp;
  app.state.mode = 'server';
  app.state.data = {meta: {loadedAt: 'before'}, lots: [['L1']], marker: 'first'};
  app.state.options = {algorithm: 'search'};
  app.showLoading = () => { app.loading = true; };
  app.hideLoading = () => { app.loading = false; };
  app.updateRunChip = () => {};
  app.renderView = () => {};
  app.toast = message => messages.push(message);
  app.recordDiagnostics = async (result, error, snapshot) => records.push({result, error, snapshot});
  const result = id => ({id, start: 1, metrics: {completedWafers: 1, totalWafers: 1, completedLots: 1}});
  return {app, context, read, pending, records, result, messages};
}

test('production opens pending import and replaces old browser scheduling options', async () => {
  const env = environment(), app = env.app, elements = new Map();
  app.$ = selector => {
    if (!elements.has(selector)) elements.set(selector, {style: {}, textContent: ''});
    return elements.get(selector);
  };
  app.$$ = () => [];
  app.bindShell = () => {};
  app.syncNav = () => {};
  env.context.location = {hash: '#mps'};
  app.state.options = {algorithm: 'greedy', evaluationBudget: 1};
  const options = {algorithm: 'ga', evaluationBudget: 16, seed: 73129, gaMonthEndPolish: true};
  env.context.window.DataLoader = {load: async () => ({
    mode: 'server', data: {importRequired: true, meta: {}, lots: [], mps: []},
    config: {production: true, schedulerOptions: options}
  })};
  let runs = 0;
  app.runSchedule = () => { runs++; };
  app.boot();
  await Promise.resolve();
  assert.equal(runs, 0);
  assert.equal(app.state.view, 'inputs');
  assert.deepEqual(JSON.parse(JSON.stringify(app.state.options)), options);
  assert.equal(app.$('#btn-settings').style.display, 'none');
  assert.equal(app.$('#btn-run').disabled, true);
  assert.equal(app.$('#run-chip').textContent, '待导入');
});

test('a slower previous request cannot overwrite the current result or hide its loading indicator', async () => {
  const {app, pending, result, records} = environment();
  const first = app.runSchedule();
  app.state.data.marker = 'second';
  const second = app.runSchedule();
  pending[0].resolve(result('old'));
  await first;
  assert.equal(app.state.result, null);
  assert.equal(app.loading, true);
  assert.equal(records.length, 0);
  pending[1].resolve(result('new'));
  await second;
  assert.equal(app.state.result.id, 'new');
  assert.equal(records[0].snapshot.input.marker, 'second');
  assert.equal(pending[0].input.marker, 'first');
});

test('a failed previous request cannot replace a successful new result', async () => {
  const {app, pending, result, records, messages} = environment();
  const first = app.runSchedule();
  const second = app.runSchedule();
  pending[1].resolve(result('new'));
  await second;
  pending[0].reject(new Error('old error'));
  await first;
  assert.equal(app.state.result.id, 'new');
  assert.equal(records.length, 1);
  assert.equal(messages.some(message => message.includes('old error')), false);
});

test('a saved, unchanged preview reuses its result; changed input or options triggers a real run', async () => {
  const {app, pending, result} = environment();
  const cached = {input: JSON.parse(JSON.stringify(app.state.data)), options: {...app.state.options}, result: result('preview')};
  app.state.data.meta.loadedAt = 'after';
  await app.runSchedule(cached);
  assert.equal(pending.length, 0);
  assert.equal(app.state.result.id, 'preview');
  app.state.data.marker = 'changed';
  const changed = app.runSchedule(cached);
  assert.equal(pending.length, 1);
  pending[0].resolve(result('recomputed'));
  await changed;
  assert.equal(app.state.result.id, 'recomputed');
  assert.equal(app.canReuseSchedule(cached, cached.input, {algorithm: 'greedy'}), false);
});

test('configuration remains accessible after a scheduling failure', () => {
  const env = environment();
  // Re-load to restore the actual renderer, then supply only its input view.
  vm.runInContext(env.read('core.js'), env.context);
  const app = env.context.window.TSApp;
  app.state.mode = 'server'; app.state.data = {}; app.state.view = 'inputs';
  app.state.result = null;
  let rendered = false;
  app.renderInputs = () => { rendered = true; };
  app.renderView();
  assert.equal(rendered, true);
});

test('diagnostics store the run snapshot even if the current UI input has changed', async () => {
  const env = environment();
  let posted;
  env.context.fetch = async (url, request) => {
    posted = JSON.parse(request.body);
    return {ok: true, json: async () => ({report: {id: 'run'}})};
  };
  vm.runInContext(env.read('diagnostics.js'), env.context);
  await env.app.recordDiagnostics(null, new Error('run failed'), {
    input: {meta: {loadedAt: 'remove'}, lots: [], marker: 'snapshot'}, options: {algorithm: 'greedy'}
  });
  assert.equal(posted.input.marker, 'snapshot');
  assert.equal(posted.options.algorithm, 'greedy');
  assert.equal(posted.input.meta.loadedAt, undefined);
});

test('an uploaded workbook survives view rerenders and failed saves until committed', async () => {
  const env = environment(), app = env.app, listeners = {};
  const nodes = {
    '#cfg-path': {value: 'old.xlsx'}, '#cfg-file-status': {textContent: 'old.xlsx'},
    '#cfg-result': {}, '#cfg-source': {value: '{"sheetMap":{},"headerRow":1}'},
    '#cfg-fields': {value:'{}'}, '#cfg-month': {value:'2026-09'},
    '#cfg-bake-machines': {value:'7'}, '#cfg-bake-chambers': {value:'4'},
    '#cfg-kind': {value:'borrow'}, '#cfg-machine': {value:''}
  };
  app.$ = selector => nodes[selector]; app.$$ = () => [];
  app.state.config = {dataSource:{path:'old.xlsx', sheetMap:{}, headerRow:1}, fieldMap:{}};
  app.state.data = {eqp:[], borrow:[], pm:[], wip:[], meta:{month:'2026-09'}};
  env.context.document = {addEventListener(type, callback) { listeners[type] = callback; }};
  let failSave = true, posted;
  env.context.fetch = async (url, request) => {
    if (url.endsWith('/api/uploads')) return {ok:true, json:async()=>({path:'uploads/new.xlsx', name:'new.xlsx'})};
    posted = JSON.parse(request.body);
    if (failSave) return {ok:false, json:async()=>({error:'validation failed'})};
    return {ok:true, json:async()=>({data:app.state.data, config:{...app.state.config, dataSource:posted.dataSource}})};
  };
  app.SCHED.run = async () => env.result('saved');
  app.runSchedule = async () => {};
  app.updateSourceCard = () => {};
  vm.runInContext(env.read('configuration.js'), env.context);
  await listeners.change({target:{id:'cfg-file', files:[{name:'new.xlsx', size:10}]}});
  const html = app.configurationHTML(); // navigating away and back rebuilds this markup
  assert.match(html, /value="uploads\/new.xlsx"/);
  assert.match(html, /新文件已上传，等待保存/);
  assert.equal(app.state.config.dataSource.path, 'old.xlsx');
  nodes['#cfg-path'].value = html.match(/id="cfg-path"[^>]*value="([^"]+)"/)[1];
  const event = {target:{id:'cfg-save', closest:()=>null}};
  await listeners.click(event);
  assert.equal(posted.dataSource.path, 'uploads/new.xlsx');
  assert.match(app.configurationHTML(), /value="uploads\/new.xlsx"/);
  failSave = false;
  await listeners.click(event);
  assert.equal(app.state.config.dataSource.path, 'uploads/new.xlsx');
  assert.doesNotMatch(app.configurationHTML(), /新文件已上传，等待保存/);
});

test('the Gantt machine search shows only the matched monthly changeovers', () => {
  const env = environment(), app = env.app;
  const view = {};
  app.$ = selector => selector === '#view-gantt' ? view : null;
  app.SCHED.parseDate = () => 1788192000000;
  app.SCHED.dayKey = () => '2026-09-01';
  app.SCHED.fmt = () => '12:00';
  app.state.data.platformType = {A: 'A'};
  app.state.result = {
    start: 1788192000000, monthEnd: 1790784000000, chambers: [],
    machines: [
      {id: 'CP-01', type: 'A', utilization: 0.25, changeoverCount: 1,
        utilizationDetails: {productionMs: 7200000, denominatorMs: 28800000, downtimeMs: 0,
          fixedWipProductionMs: 5760000, unverifiedWipCount: 1, unverifiedWipOccupancyMs: 1800000}, changeoverEvents: [
        {start: 1788192000000, category: 'recipe-only', status: 'counted',
          before: {recipe: 'R1', card: 'C1', temperature: 'X1', lotId: 'P0', step: 'CP1'},
          after: {recipe: 'R2', card: 'C1', temperature: 'X2', lotId: '<LOT>', step: 'CP2'},
          prepMinutes: 120, opportunity: {status: 'review-opportunity', blockers: {}}}
      ]},
      {id: 'CP-02', type: 'A', utilization: 0, changeoverCount: 0, changeoverEvents: []}
    ]
  };
  vm.runInContext(env.read('gantt.js'), env.context);
  app.searchGanttMachine('ｃｐ-01');
  assert.equal(app.state.gantt.mode, 'cp');
  assert.match(view.innerHTML, /CP-01 · 月内换线 1 次 · 加工利用率 25.0%/);
  assert.match(view.innerHTML, /含固定在制纯加工 96 分钟/);
  assert.match(view.innerHTML, /1 条固定在制缺有效纯加工区间，占用 30 分钟未计生产工时/);
  assert.match(view.innerHTML, /R1 \/ C1 \/ X1 \/ P0 \/ CP1 → R2 \/ C1 \/ X2 \/ &lt;LOT&gt; \/ CP2/);
  assert.match(view.innerHTML, /可复核机会/);
  assert.doesNotMatch(view.innerHTML, /CP-02 · 月内/);
  app.searchGanttMachine('missing');
  assert.match(view.innerHTML, /未找到匹配的 CP 机台/);
});

test('the MPS view names the protected reference and explains a rejected trial', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const baseline = {minProductRate: 0.7, completedWafers: 200, changeovers: 6};
  app.state.result = {
    options: {strategy: 'attainment'}, lots: [], metrics: {minProductRate: 0.7, meanProductRate: 0.8},
    optimization: {evaluations: 12, baseline, selected: baseline, deliveryComparison: {
      phase: 'ga-delivery', selected: false, rejection: 'delivery-decreased', referenceTrial: 11, candidateTrial: 12,
      referenceWafers: 200, candidateWafers: 204, referenceChangeovers: 6, candidateChangeovers: 4,
      referenceWholeScheduleChangeovers: 10, candidateWholeScheduleChangeovers: 8,
      improvedProducts: 1, unchangedProducts: 0, decreasedProducts: 1,
      products: [{ppn: '<PPN>', referenceWafers: 70, candidateWafers: 69, deltaWafers: -1}]
    }}
  };
  vm.runInContext(env.read('mps.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /分批投料交付保护 · 保留参考方案/);
  assert.match(view.innerHTML, /候选 11（参考）→ 12（试排）/);
  assert.match(view.innerHTML, /有产品月内出片减少/);
  assert.match(view.innerHTML, /&lt;PPN&gt; · 70 → 69 片/);

  app.fmtDateTime = () => '2026-09-17 00:00';
  const opt = app.state.result.optimization;
  opt.selectedTrial = 15;
  opt.monthEndComparison = {
    ...opt.deliveryComparison, phase: 'ga-month-end-cross-policy', selected: true, rejection: null,
    referenceTrial: 13, candidateTrial: 15, recipeAffinityFrom: 1789574400000,
    referenceOperationCount: 20, additionalLotCount: 4,
    additionalReference: {...opt.deliveryComparison, referenceTrial: 14, candidateTrial: 15}
  };
  app.renderMps();
  assert.match(view.innerHTML, /月末双策略交付保护 · 采用试排 · 选中候选 15/);
  assert.match(view.innerHTML, /候选 13（参考）→ 15（试排）/);
  assert.match(view.innerHTML, /候选 14（参考）→ 15（试排）/);
  assert.match(view.innerHTML, /参考工序 20 道 · 补足需求 4 Lot/);
});

test('the diagnostic export preserves every counted event and MPS actual source', () => {
  const env = environment();
  env.context.window.addEventListener = () => {};
  vm.runInContext(env.read('ui.js'), env.context);
  const events = [{counted: false}, {counted: true, category: 'recipe-and-card'}];
  const payload = env.app.changeoverExportPayload({
    changeovers: {total: 1, categories: {'recipe-and-card': 1}, events},
    metrics: {cpUtilization: {fixedWipProductionMs: 5760000,
      machines: [{machine: 'CP-01', fixedWipProductionMs: 5760000, unverifiedWipCount: 1}]}},
    productStats: [{actual: 0, actualRecords: [{id: 'source-row'}]}]
  });
  const parsed = JSON.parse(JSON.stringify(payload));
  assert.equal(parsed.changeovers.total, parsed.changeovers.events.filter(row => row.counted).length);
  assert.equal(parsed.productStats[0].actualRecords[0].id, 'source-row');
  assert.equal(parsed.productStats[0].actual, 0);
  assert.equal(parsed.metrics.cpUtilization.machines[0].fixedWipProductionMs, 5760000);
});

test('the production MPS view ranks total delivery before product balance', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const best = {completedWafers: 9985, totalMps: 11000, changeovers: 365, wholeScheduleChangeovers: 442};
  app.state.result = {options: {strategy: 'attainment'}, lots: [], metrics: {},
    trials: [{overallRank: 2, completedWafers: 9910, changeovers: 591, wholeScheduleChangeovers: 687},
      {overallRank: 1, ...best}],
    optimization: {objective: 'overall-mps', evaluations: 2, totalDecodes: 3,
      selected: best, selectedPlanStage: 'charged-trial'}};
  vm.runInContext(env.read('mps.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /总体 MPS 优先/);
  assert.match(view.innerHTML, /全程换线 442 次/);
  assert.doesNotMatch(view.innerHTML, /产品 MPS 达成率均衡/);
  assert.match(view.innerHTML, /排名.*>9,985<.*>9,910</s);
});

test('production history identifies twice-recorded 127 and distinguishes a trial from the fixed result', async () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-diagnostics' ? view : null;
  app.state.mode = 'server';
  app.state.view = 'diagnostics';
  app.state.config = {production: true};
  const legacy = {id:'old-a', time:'2026-12-07T11:10:00+08:00', trigger:'手动重排', findings:[],
    version:'diag-6-pdf-ga', feedback:'历史', legacyReplayAvailable:true,
    scores:{completedWafers:100, plannedWafers:150, monthlyChangeovers:127, wholeScheduleChangeovers:155}};
  const another = {...legacy, id:'old-b', scores:{...legacy.scores, completedWafers:103, wholeScheduleChangeovers:null}};
  const report = {id:'saved-r', source:'production-server', ...{time:legacy.time, findings:[], trigger:'排产',
    scores:{completedWafers:107, plannedWafers:150, monthlyChangeovers:120, wholeScheduleChangeovers:140}}};
  const planState = {status:'active', runId:report.id, parameters:{controls:{seed:73129}}, scores:report.scores};
  env.context.fetch = async () => ({ok:true, json:async () => ({runs:[legacy, another], planState})});
  vm.runInContext(env.read('diagnostics.js'), env.context);
  await app.refreshScheduleHistory();
  assert.match(view.innerHTML, /预计 100 \/ 150 片 · 月内换线 127 次 · 全程换线 155 次/);
  assert.match(view.innerHTML, /预计 103 \/ 150 片 · 月内换线 127 次 · 全程换线 未知/);
  assert.match(view.innerHTML, /旧记录未重新核验/);
  assert.match(view.innerHTML, /按生产参数重新试跑/);
  assert.match(view.innerHTML, /当前输入已有固定方案，可直接切回/);
  app.state.result = {productionRun:{reusedFixed:true, report}};
  app.renderDiagnostics();
  assert.match(view.innerHTML, /正在查看固定排程/);
});

test('the MPS view shows the extra CP trial and the changeovers of the returned plan', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const baseline = {minProductRate: 0.7, completedWafers: 200, changeovers: 6};
  const trial = {extraDecodes: 1, selected: true, machineType: '<T>', runtimeMs: 4500,
    comparison: {referenceChangeovers: 5, candidateChangeovers: 4,
      referenceWholeScheduleChangeovers: 9, candidateWholeScheduleChangeovers: 8}};
  app.state.result = {
    options: {strategy: 'attainment'}, lots: [], metrics: {minProductRate: 0.7, meanProductRate: 0.8},
    optimization: {evaluations: 16, baseline, selected: {...baseline, changeovers: 4}, cpStartRefinement: trial}
  };
  vm.runInContext(env.read('mps.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /CP 首工序定向试排 · &lt;T&gt; · 1 次额外完整排程 · 耗时 4.50 秒/);
  assert.match(view.innerHTML, /已采用，月内换线 5 → 4 次，全排程换线 9 → 8 次/);
  trial.selected = false;
  trial.rejection = 'schedule-ended-later';
  app.renderMps();
  assert.match(view.innerHTML, /保留原方案，完工或资源占用延后/);
});

test('the MPS view reports joint transfers separately from complete GA decodes', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const baseline = {minProductRate: 1, completedWafers: 200, changeovers: 6};
  app.state.result = {
    options: {strategy: 'attainment'}, lots: [], metrics: {minProductRate: 1, meanProductRate: 1},
    optimization: {evaluations: 16, baseline, selected: {...baseline, changeovers: 4}, cpCrossPlatformExchange: {
      graphEvaluations: 900, runtimeMs: 6070, applied: true, movedOperations: [{}, {}],
      before: {completedWafers: 200, changeovers: 6, wholeScheduleChangeovers: 9},
      after: {completedWafers: 200, changeovers: 4, wholeScheduleChangeovers: 7}
    }}
  };
  vm.runInContext(env.read('mps.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /已比较 16 个候选排程/);
  assert.match(view.innerHTML, /跨机型联合移机 · 复算 900 组 · 6.07 秒/);
  assert.match(view.innerHTML, /已采用 2 道跨机型工序/);
});

test('the final local stage and its fallback history survive the diagnostic export', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const baseline = {minProductRate: 1, completedWafers: 200, changeovers: 6};
  const before = {completedWafers: 200, changeovers: 6, wholeScheduleChangeovers: 9};
  const optimization = {evaluations: 16, baseline, selected: {...baseline, changeovers: 5},
    selectedPlanStage: 'cp-same-machine-merge', cpCrossPlatformSecondRound: {
      graphEvaluations: 450, runtimeMs: 1000, applied: false, skipReason: 'no-protected-improvement', before, after: before
    }, cpSameMachineMerge: {graphEvaluations: 200, runtimeMs: 700, applied: true, before,
      after: {...before, changeovers: 5, wholeScheduleChangeovers: 8},
      move: {moved: [{lot: '<lot>', step: 'CP1'}]}}};
  app.state.result = {options: {strategy: 'attainment'}, lots: [],
    metrics: {minProductRate: 1, meanProductRate: 1}, optimization};
  vm.runInContext(env.read('mps.js'), env.context);
  vm.runInContext(env.read('ui.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 同机同配方同针卡跨段合并/);
  assert.match(view.innerHTML, /第二轮跨机型联合移机 · 复算 450 组/);
  assert.match(view.innerHTML, /选中 &lt;lot&gt; CP1/);
  const exported = JSON.parse(JSON.stringify(app.changeoverExportPayload(app.state.result)));
  assert.equal(exported.optimization.selectedPlanStage, 'cp-same-machine-merge');
  assert.equal(exported.optimization.cpCrossPlatformSecondRound.skipReason, 'no-protected-improvement');
  assert.equal(exported.optimization.cpSameMachineMerge.move.moved[0].lot, '<lot>');
});

test('the MPS view and download identify exact bottleneck repair operations', () => {
  const env = environment(), app = env.app, view = {};
  app.$ = selector => selector === '#view-mps' ? view : null;
  app.state.data = {meta: {}, lots: [], mps: []};
  const baseline = {minProductRate: 0.8, completedWafers: 175, changeovers: 6, wholeScheduleChangeovers: 9};
  const after = {...baseline, completedWafers: 200, changeovers: 5, wholeScheduleChangeovers: 8};
  const repair = {applied: true, graphEvaluations: 40, calibrationEvaluations: 1, runtimeMs: 1000,
    before: baseline, after, move: {lotId: 'LOT-1', adjustments: [{lotId: 'LOT-1', step: 'CP2'},
      {lotId: 'LOT-2', step: 'CP4'}, {lotId: 'LOT-1', lotKey: 'source-1', batchId: 'B-1', chamber: 'OVEN-1',
        step: 'BAKE', opIndex: 2}]}, deliveryGainsByPpn: {P1: 25}};
  app.state.result = {options: {strategy: 'attainment'}, lots: [],
    metrics: {minProductRate: 0.8, meanProductRate: 0.9}, optimization: {
      evaluations: 16, baseline, selected: after, selectedPlanStage: 'lot-delivery-bottleneck-repair',
      lotDeliveryRepair: repair
    }};
  vm.runInContext(env.read('mps.js'), env.context);
  vm.runInContext(env.read('ui.js'), env.context);
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 欠产批工序瓶颈联合修复/);
  assert.match(view.innerHTML, /选中 LOT-1 CP2、LOT-2 CP4、B-1 BAKE · OVEN-1/);
  assert.match(view.innerHTML, /月内出片 175 → 200 片，月内换线 6 → 5 次，全程换线 9 → 8 次/);
  const exported = JSON.parse(JSON.stringify(app.changeoverExportPayload(app.state.result)));
  assert.equal(exported.optimization.lotDeliveryRepair.calibrationEvaluations, 1);
  assert.equal(exported.optimization.lotDeliveryRepair.deliveryGainsByPpn.P1, 25);
  const oven = exported.optimization.lotDeliveryRepair.move.adjustments[2];
  assert.deepEqual([oven.batchId, oven.chamber, oven.lotId, oven.lotKey, oven.opIndex],
    ['B-1', 'OVEN-1', 'LOT-1', 'source-1', 2]);
  repair.move.adjustments.push({action: 'reuse-successor-card', lotId: 'LOT-2', step: 'CP3', fromCard: 'T17', toCard: 'T19'});
  repair.solutionStage = 'lot-suffix-card-repair';
  app.state.result.optimization.selectedPlanStage = repair.solutionStage;
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 后缀时段与针卡联合修复/);
  assert.match(view.innerHTML, /LOT-2 CP3 T17 → T19/);
  const tail = {...repair, graphEvaluations: 1, sharedGraphCalls: 286, solutionStage: 'lot-final-cp-tail-repair',
    move: {lotId: 'LOT-3', adjustments: [{lotId: 'LOT-3', step: 'CP3'}, {lotId: 'LOT-3', step: 'CP4'}]}};
  app.state.result.optimization.lotFinalCpRepair = tail;
  app.state.result.optimization.selectedPlanStage = tail.solutionStage;
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 末炉放行后 CP 联合改排/);
  assert.match(view.innerHTML, /选中 LOT-3 CP3、LOT-3 CP4/);
  assert.equal(app.changeoverExportPayload(app.state.result).optimization.lotFinalCpRepair.sharedGraphCalls, 286);
  tail.solutionStage = 'lot-same-state-backfill';
  tail.move.backfillLatestEnd = 20;
  tail.sameStateBackfill = {positionsChecked: 205, graphEvaluations: 1};
  app.state.result.optimization.selectedPlanStage = tail.solutionStage;
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 同配方同针卡插入与空档回填/);
  assert.equal(app.changeoverExportPayload(app.state.result).optimization.lotFinalCpRepair.move.backfillLatestEnd, 20);
  tail.solutionStage = 'lot-critical-finish-card-reuse';
  tail.move.adjustments = [{action: 'reuse-successor-card', lotId: 'LOT-3', step: 'CP3', fromCard: 'C1', toCard: 'C2'}];
  tail.criticalFinishCardReuse = {proposedPairs: 1, graphEvaluations: 1};
  app.state.result.optimization.selectedPlanStage = tail.solutionStage;
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 临界欠产批末测共卡/);
  assert.match(view.innerHTML, /LOT-3 CP3 C1 → C2/);
  assert.equal(app.changeoverExportPayload(app.state.result).optimization.lotFinalCpRepair.criticalFinishCardReuse.graphEvaluations, 1);
  const swap = {...tail, solutionStage: 'lot-same-product-final-cp-swap', sharedGraphCalls: 287,
    move: {adjustments: [{action: 'same-product-final-cp-swap', lotId: 'LOT-4', step: 'CP4'},
      {action: 'same-product-final-cp-swap', lotId: 'LOT-5', step: 'CP4'}]},
    monthlyChangeoverBoundaryChanges: [{oldInMonth: true, newInMonth: false}]};
  app.state.result.optimization.lotSameProductFinalSwap = swap;
  app.state.result.optimization.selectedPlanStage = swap.solutionStage;
  app.renderMps();
  assert.match(view.innerHTML, /最终采用至 同产品末道 CP 对调/);
  assert.match(view.innerHTML, /选中 LOT-4 CP4、LOT-5 CP4/);
  assert.equal(app.changeoverExportPayload(app.state.result).optimization.lotSameProductFinalSwap.sharedGraphCalls, 287);
});
