/* MPS result & comparison view. */
(function () {
  'use strict';
  var A = window.TSApp;
  var $ = A.$, esc = A.esc, pct = A.pct, num = A.num, fmtDate = A.fmtDate, bar = A.bar, pfBadge = A.pfBadge;

  function mpsRows() {
    var d = A.state.data, r = A.state.result;
    var byProd = {};
    var lotProducts = {}, wipByProd = {};
    var productsByKey = {};
    var statsByPpn = new Map((r.productStats || []).map(function (item) { return [item.ppn, item]; }));
    d.lots.forEach(function (l, i) { lotProducts[l[0]] = l[1]; productsByKey['LOT-' + String(i + 1).padStart(6, '0')] = l[1]; });
    (r.wip || []).forEach(function (w) { var p = w.lotKey ? productsByKey[w.lotKey] : lotProducts[w.lotId]; wipByProd[p] = (wipByProd[p] || 0) + 1; });
    r.lots.forEach(function (l) { (byProd[l.prod] = byProd[l.prod] || []).push(l); });
    return (d.mps || []).map(function (m) {
      var arr = byProd[m.ppn] || [];
      var done = arr.filter(function (l) { return l.complete != null && l.complete >= r.start && l.complete < r.monthEnd; });
      var stats = statsByPpn.get(m.ppn);
      var completedWafers = stats ? stats.predicted : done.reduce(function (sum, lot) { return sum + lot.wafer; }, 0);
      var completes = arr.map(function (l) { return l.complete; }).filter(function (v) { return Number.isFinite(v); });
      var first = completes.length ? Math.min.apply(null, completes) : NaN;
      var last = completes.length ? Math.max.apply(null, completes) : NaN;
      var inProcess = wipByProd[m.ppn] || 0;
      return {
        platform: m.platform, ppn: m.ppn, mps: m.mps, lots: arr.length,
        completed: completedWafers, completedLots:done.length, delta: completedWafers - m.mps,
        rate: m.mps ? completedWafers / m.mps : 1, first: first, last: last,
        wip: inProcess, actual: stats ? stats.actual : null,
        status: completedWafers >= m.mps ? '达成' : '缺口'
      };
    });
  }

  function renderMps() {
    var d = A.state.data, r = A.state.result, rows = mpsRows();
    var target = rows.reduce(function (a, x) { return a + x.mps; }, 0);
    var completed = rows.reduce(function (a, x) { return a + x.completed; }, 0);
    var gap = completed - target;
    var html = '<div class="hero">' +
      '<div class="hero-main"><div class="hero-title">MPS 对比</div>' +
        '<div class="hero-sub">Excel MPS 与算法月内完成量，单位 wafer。</div>' +
        '<div class="hero-tags"><span class="hero-tag">' + esc(d.meta.month || '') + '</span>' +
          '<span class="hero-tag">' + esc(r.optimization && r.optimization.objective === 'overall-mps' ? '总体 MPS 优先' : A.strategyName(r.options.strategy)) + '</span></div></div>' +
      '<div class="hero-side"><div class="donut-wrap"><div class="donut" style="--deg:' + (target ? Math.min(1, completed / target) * 360 : 0).toFixed(1) + 'deg">' +
        '<div class="donut-center"><div><b>' + (target ? pct(completed / target, 1) : '—') + '</b><span>MPS 达成率</span></div></div></div></div></div></div>';

    html += '<div class="kpi-grid mps-kpis">' +
      mpsKpi('blue', 'Excel MPS', num(target), 'wafer') +
      mpsKpi('teal', '排产预计', num(completed), 'wafer') +
      (r.mpsPeriod ? mpsKpi('blue', '实际完成（有记录 PPN）',
        r.mpsPeriod.actual == null ? '未提供' : num(r.mpsPeriod.actual), r.mpsPeriod.actual == null ? '' : 'wafer') : '') +
      mpsKpi(gap < 0 ? 'red' : 'green', '差额', (gap >= 0 ? '+' : '') + num(gap), 'wafer') +
      mpsKpi('amber', '在制另列', num(r.metrics.wipLots || 0), 'lot') +
      (r.changeovers ? mpsKpi('amber', 'CP 月内换线', num(r.changeovers.total), '次') : '') + '</div>';
    var utilization = r.metrics.cpUtilization;
    if (utilization) {
      var hours = function (v) { return (v / A.HOUR).toFixed(1) + ' h'; };
      html += '<div class="note-card">CP 利用率 ' + pct(utilization.rate) + ' · 纯加工 ' +
        hours(utilization.productionMs) + ' / 统计分母 ' + hours(utilization.denominatorMs) +
        (utilization.fixedWipProductionMs > 0 ? ' · 含固定在制纯加工 ' + num(utilization.fixedWipProductionMs / 60000) + ' 分钟' : '') +
        (utilization.unverifiedWipCount > 0 ? ' · ' + num(utilization.unverifiedWipCount) + ' 条固定在制缺有效纯加工区间，占用 ' +
          num(utilization.unverifiedWipOccupancyMs / 60000) + ' 分钟未计生产工时' : '') +
        ' · 记录宕机 ' + (utilization.downtimeSourceProvided ? hours(utilization.downtimeMs) : '未提供') +
        ' · 非 RUN ' + hours(utilization.unavailableMs) + ' · PM ' + hours(utilization.maintenanceMs) +
        ' · BAKE 加工 ' + pct(r.metrics.bakeUtil) + ' · ' +
        A.fmtDateTime(utilization.start) + ' → ' + A.fmtDateTime(utilization.end) + '</div>';
    }
    if (r.mpsPeriod && r.mpsPeriod.actualSourceProvided) {
      html += '<div class="note-card">实际量覆盖 ' + num(r.mpsPeriod.actualCoverage) +
        ' / ' + num(r.mpsPeriod.plannedProducts) + ' 个计划 PPN。逐条记录见诊断 JSON。</div>';
    }
    if (r.changeovers) html += changeoverReport(r);
    var imported = r.importDiagnostics || d.importDiagnostics;
    if (imported) {
      var issues = imported.excludedOrders.map(function (order) {
        return order.sourcePpns.join('、') + ' · MPS ' + num(order.mps) + ' 片 · ' + order.reasons.join('；');
      }).concat(imported.excludedLots.map(function (lot) {
        return lot.lotId + ' · ' + lot.lotKey + ' · ' + (lot.wafers == null ? '片数无法确认' : num(lot.wafers) + ' 片') +
          ' · ' + lot.reasons.join('；');
      }), imported.warnings);
      html += '<details class="config-details" open><summary>导入诊断 · 原始 MPS ' + num(imported.originalMps) +
        ' 片 · 排除需求 ' + num(imported.excludedMps) + ' 片 · 排除 Lot 片数 ' + num(imported.excludedWafers) +
        '</summary><ul>' + issues.map(function (issue) { return '<li>' + esc(issue) + '</li>'; }).join('') + '</ul></details>';
    }
    if (d.meta.lotSizing === 'default-25-tail') html += '<div class="note-card">未提供实际 Lot 明细，当前按每产品 25 片满批加余数尾批生成 '+num(d.lots.length)+' 个 Lot。每 Lot 最多25片；真实拆分可不同。</div>';
    html += '<div class="note-card">MPS 的 PPN 以第一个 - 前为准，- 后厂家后缀忽略；同一 PPN 多行按 PPN 汇总 wafer，Platform 合并去重。</div>';
    if (r.metrics.unscheduledLots) html += '<div class="note-card">' + num(r.metrics.unscheduledLots) + ' lot 缺少可用资源，请检查机台和针卡。</div>';
    var overall = r.optimization && r.optimization.objective === 'overall-mps';
    html += overall ? '<div class="note-card">先比较当月完整 Lot 的总出片量。总量相同再比较月内换线，然后比较全程换线。逐 PPN 损益供复核。</div>' :
      '<div class="note-card">历史选解目标为产品 MPS 达成率均衡。最低产品达成率 '+pct(r.metrics.minProductRate,1)+'，产品达成率平均 '+pct(r.metrics.meanProductRate,1)+'。</div>';
    if (r.optimization && r.optimization.selected) {
      var opt = r.optimization;
      var cpStart = opt.cpStartRefinement;
      var exchange = opt.cpCrossPlatformExchange;
      var secondRound = opt.cpCrossPlatformSecondRound;
      var merge = opt.cpSameMachineMerge;
      var deadline = opt.cp1DeadlineRefinement;
      var deliveryRepair = opt.lotDeliveryRepair;
      var finalCpRepair = opt.lotFinalCpRepair;
      var finalSwap = opt.lotSameProductFinalSwap;
      var borrowGrace = opt.borrowTwoWaferGrace;
      var originalPlan = (cpStart && cpStart.selected) || [exchange, secondRound, merge, deadline, deliveryRepair, finalCpRepair, finalSwap].some(function (stage) {
        return stage && stage.applied;
      }) ? '基准方案 · ' : '';
      if (overall) {
        html += '<div class="note-card">已比较 ' + num(opt.evaluations) + ' 个 GA 候选 · ' + num(opt.totalDecodes) +
          ' 次完整解码 · 最终月内完成 ' + num(opt.selected.completedWafers) + ' / ' + num(opt.selected.totalMps) +
          ' 片 · 月内换线 ' + num(opt.selected.changeovers) + ' 次 · 全程换线 ' + num(opt.selected.wholeScheduleChangeovers) + ' 次。</div>';
        html += overallTrialTable(r.trials || [], opt.overallComparison);
      } else html += '<div class="note-card">已比较 '+num(opt.evaluations)+' 个候选排程。原方案 → 选中方案：最低产品达成率 '+pct(opt.baseline.minProductRate,1)+' → '+pct(opt.selected.minProductRate,1)+'；月内完成 '+num(opt.baseline.completedWafers)+' → '+num(opt.selected.completedWafers)+' wafer' +
        (Number.isFinite(opt.selected.changeovers) ? ' · 月内换线 '+num(opt.baseline.changeovers)+' → '+num(opt.selected.changeovers)+' 次' : '') +
        '。优先保障 MPS 达成，再比较换线次数。</div>';
      var selectedStage = {
        'charged-trial': '总体排名的已解码候选',
        'cp-block-reassignment': 'CP 同配方同针卡成组重排',
        'diagnostic-replay': 'GA 选解及诊断回放',
        'cp-start-refinement': 'CP 首工序定向试排',
        'cp-cross-platform-exchange': '跨机型联合移机',
        'cp-cross-platform-second-round': '第二轮跨机型联合移机',
        'cp-same-machine-merge': '同机同配方同针卡跨段合并',
        'cp1-deadline-refinement': 'CP1 最晚完工试排',
        'lot-delivery-bottleneck-repair': '欠产批工序瓶颈联合修复',
        'lot-suffix-card-repair': '后缀时段与针卡联合修复',
        'lot-final-cp-tail-repair': '末炉放行后 CP 联合改排',
        'lot-same-state-backfill': '同配方同针卡插入与空档回填',
        'lot-critical-finish-card-reuse': '临界欠产批末测共卡',
        'lot-same-product-final-cp-swap': '同产品末道 CP 对调',
        'borrow-two-wafer-grace': '借机前最后两片例外',
        'borrow-joint-tail-repair': '借机顺延及末端联合修复'
      }[opt.selectedPlanStage];
      if (selectedStage) html += '<div class="note-card">最终采用至 ' + esc(selectedStage) + '。</div>';
      if (!overall && opt.deliveryComparison) html += deliveryComparison(opt.deliveryComparison, opt.selectedTrial);
      if (!overall && opt.monthEndComparison) html += deliveryComparison(opt.monthEndComparison, opt.selectedTrial);
      if (!overall && opt.monthEndPolishComparison) html += deliveryComparison(opt.monthEndPolishComparison, opt.selectedTrial);
      if (!overall && opt.cpReassignment && opt.cpReassignment.applied) {
        var cp = opt.cpReassignment;
        var graph = opt.cpGraphEvaluations;
        html += '<div class="note-card">' + originalPlan + 'CP 局部重排 · 选解时评估 ' + num(graph.candidates) +
          ' 份工序排序 · 诊断回放评估 ' + num(graph.diagnosticReplay) +
          ' 份 · 采用 ' + num(cp.acceptedMoves) + ' 次调整 · 月内少 ' + num(cp.monthlySavings) +
          ' 次换线 · 全排程少 ' + num(cp.wholeScheduleSavings) + ' 次 · 回放局部计算 ' +
          cp.runtimeMs.toFixed(1) + ' ms。</div>';
      }
      if (overall) html += cpGraphStage('CP 同配方同针卡成组重排', opt.cpBlockReassignment);
      if (!overall && opt.cpBlockReassignment) {
        var blocks = opt.cpBlockReassignment;
        var wip = blocks.wipProtection;
        if (blocks.skipReason) {
          var reason = blocks.skipReason === 'unresolved-wip' ? '有在制记录无法关联到已核验的资源和占用时间' : '没有可完整重算的 Lot 路线';
          html += '<div class="note-card">CP 同配方同针卡成组重排保留原方案。' + reason + '。</div>';
        } else {
          html += '<div class="note-card">' + originalPlan + 'CP 同配方同针卡成组重排 · 评估 ' + num(blocks.graphEvaluations) +
            ' 份工序排序 · 采用 ' + num(blocks.acceptedMoves) + ' 次移动 · 月内换线 ' +
            num(blocks.before.changeovers) + ' → ' + num(blocks.after.changeovers) + ' 次 · 全排程换线 ' +
            num(blocks.before.wholeScheduleChangeovers) + ' → ' + num(blocks.after.wholeScheduleChangeovers) +
            ' 次 · 局部计算 ' + blocks.runtimeMs.toFixed(1) + ' ms。' +
            (wip ? ' ' + num(wip.anchoredCpMachines.length) + ' 台 CP 按在制释放时刻继续排产。' +
              (wip.frozenCpMachines.length ? ' 保留 ' + num(wip.frozenCpMachines.length) + ' 台存在后续或边界重叠在制占用的 CP 原安排。' : '') +
              ' 保留 ' + num(wip.bake.length) + ' 个 BAKE 在制 Lot 的腔体占用。' : '') + '</div>';
        }
      }
      if (!overall && cpStart && cpStart.extraDecodes) {
        var check = cpStart.comparison;
        var rejection = {
          'delivery-decreased': '存在产品或总量减产',
          'unscheduled-lots-increased': '未排 Lot 增加',
          'monthly-changeovers-increased': '月内换线增加',
          'whole-schedule-changeovers-increased': '全排程换线增加',
          'schedule-ended-later': '完工或资源占用延后',
          'hard-constraint-violation': '硬约束复核未通过',
          'no-improvement': '月出片和换线持平'
        };
        html += '<div class="note-card">CP 首工序定向试排 · ' + esc(cpStart.machineType) + ' · ' +
          num(cpStart.extraDecodes) + ' 次额外完整排程 · 耗时 ' + (cpStart.runtimeMs / 1000).toFixed(2) + ' 秒 · ' +
          (cpStart.selected ? '已采用，月内换线 ' + num(check.referenceChangeovers) + ' → ' + num(check.candidateChangeovers) +
            ' 次，全排程换线 ' + num(check.referenceWholeScheduleChangeovers) + ' → ' + num(check.candidateWholeScheduleChangeovers) + ' 次。' :
            '保留原方案，' + esc(rejection[cpStart.rejection] || '未达到验收条件') + '。') + '</div>';
      }
      if (exchange && exchange.graphEvaluations) {
        html += '<div class="note-card">跨机型联合移机 · 复算 ' + num(exchange.graphEvaluations) + ' 组 · ' +
          (exchange.runtimeMs / 1000).toFixed(2) + ' 秒 · ' +
          (exchange.applied ? '已采用 ' + num(exchange.movedOperations.length) + ' 道跨机型工序，月内出片 ' +
            num(exchange.before.completedWafers) + ' → ' + num(exchange.after.completedWafers) + ' 片，月内换线 ' +
            num(exchange.before.changeovers) + ' → ' + num(exchange.after.changeovers) + ' 次，全程换线 ' +
            num(exchange.before.wholeScheduleChangeovers) + ' → ' + num(exchange.after.wholeScheduleChangeovers) + ' 次。' :
            '保留基准排程。') + '</div>';
      }
      html += cpGraphStage('第二轮跨机型联合移机', secondRound);
      html += cpGraphStage('同机同配方同针卡跨段合并', merge);
      html += cpGraphStage('CP1 最晚完工试排', deadline);
      html += cpGraphStage(deliveryRepair && deliveryRepair.solutionStage === 'lot-suffix-card-repair' ?
        '后缀时段与针卡联合修复' : '欠产批工序瓶颈联合修复', deliveryRepair);
      var finalRepairLabel = finalCpRepair && {
        'lot-same-state-backfill': '同配方同针卡插入与空档回填',
        'lot-critical-finish-card-reuse': '临界欠产批末测共卡'
      }[finalCpRepair.solutionStage];
      html += cpGraphStage(finalRepairLabel || '末炉放行后 CP 联合改排', finalCpRepair);
      html += cpGraphStage('同产品末道 CP 对调', finalSwap);
      if (borrowGrace) {
        html += cpGraphStage('借机前最后两片例外', borrowGrace);
        var joint = borrowGrace.jointTail;
        if (joint && joint.triggered) {
          var kept = joint.applied && borrowGrace.applied;
          html += '<div class="note-card">借机顺延及末端联合修复' + (kept ? '已采用' : '保留原方案') +
            ' · 交接候选 ' + num(joint.seedEvaluations || 0) + ' 张工序图 · 末端候选 ' + num(joint.tailEvaluations || 0) +
            ' 张 · 校准 ' + num(joint.calibrationEvaluations || 0) + ' 张' +
            (kept ? ' · 新增月内完成 ' + num(joint.after.completedWafers - borrowGrace.before.completedWafers) + ' 片' : '') + '。</div>';
        }
        if (borrowGrace.selected && borrowGrace.applied) {
          var shift = borrowGrace.selected;
          html += '<div class="note-card">' + esc(shift.borrowId) + ' · ' + esc(shift.lotId) + ' ' + esc(shift.step) +
            ' · 原预约时剩 ' + num(shift.remainingWafers) + ' 片 / ' + num(shift.remainingMinutes) + ' 分钟。' +
            (shift.outsideNominalWindow ? ' 由两片例外允许越过原开始窗口。' : '') + '</div>';
        }
        if (borrowGrace.unverifiedFixedWip && borrowGrace.unverifiedFixedWip.length) {
          html += '<div class="note-card">' + num(borrowGrace.unverifiedFixedWip.length) + ' 条固定在制缺少可核验的纯加工证据或不满足两片时限，保留原处理。</div>';
        }
      }
      if (!overall && opt.monthEndBudget && opt.monthEndBudget.skipReason === 'no-guided-product-incumbent') {
        html += '<div class="note-card">月末交付沿用常规 GA 的全部候选。分配预算时的领先方案尚无已验收的定向产品微调。</div>';
      }
    }
    html += '<div class="dash-grid">' +
      '<div class="card"><div class="card-head"><div><h3>平台完成量</h3></div><span class="pill ' + (gap < 0 ? 'red' : 'green') + '">' + (gap < 0 ? '存在缺口' : 'MPS 达成') + '</span></div>' +
        '<div class="card-body">' + platformMpsChart(rows) + '</div></div>' +
      '<div class="card"><div class="card-head"><div><h3>' + (r.weeklyHasTargets ? '周累计完成' : '每周完成量') + '</h3></div></div>' +
        '<div class="card-body">' + weeklyChartSVG(r, 560, 248) + chartLegend(r.weeklyHasTargets) + '</div></div>' +
    '</div>';

    html += mpsTableCard(rows);
    var weeklyNote = r.weeklyHasTargets
      ? '周目标按累计量比较。'
      : '未提供周目标，周图只展示每周完成量，不做目标对比。';
    html += '<details class="config-details"><summary>统计口径</summary><p class="note-card">差额 = 算法完成 − Excel MPS。在制单列，不计入算法完成量。完成时间包含 QTIME；' + weeklyNote + '缺口表示当前方案未达成。</p></details>';
    $('#view-mps').innerHTML = html;
  }

  function overallTrialTable(trials, comparison) {
    var rows = trials.map(function (trial, index) { return {number:index + 1, trial:trial}; });
    rows.sort(function (a, b) { return (a.trial.overallRank || Infinity) - (b.trial.overallRank || Infinity) || a.number - b.number; });
    var html = '<details class="config-details"><summary>完整候选的总体排名</summary><div class="table-scroll"><table class="data-table">' +
      '<thead><tr><th>排名</th><th>候选</th><th>月内片数</th><th>月内换线</th><th>全程换线</th></tr></thead><tbody>' + rows.map(function (row) {
        var t = row.trial;
        return '<tr><td>' + (t.overallRank ? num(t.overallRank) : '硬检未过') + '</td><td>' + num(row.number) +
          '</td><td>' + num(t.completedWafers) + '</td><td>' + num(t.changeovers) + '</td><td>' +
          num(t.wholeScheduleChangeovers) + '</td></tr>';
      }).join('') + '</tbody></table></div>';
    if (comparison && comparison.comparison) {
      var delta = comparison.comparison;
      html += '<p>参考方案 → 总体方案 · 月内出片 ' + num(delta.referenceWafers) + ' → ' + num(delta.candidateWafers) +
        ' · PPN 增 ' + num(delta.improvedProducts) + '、平 ' + num(delta.unchangedProducts) + '、减 ' +
        num(delta.decreasedProducts) + '。逐项差异见诊断 JSON。</p>';
    }
    return html + '</details>';
  }

  function cpGraphStage(label, stage) {
    if (!stage) return '';
    var reasons = {
      'first-round-unchanged': '首轮排程未改变',
      'incomplete-route': '路线未排完整',
      'unresolved-wip': '有在制无法关联到已核验的资源',
      'reference-graph-infeasible': '基准工序图未通过复算',
      'reference-graph-mismatch': '零移动试算与基准不一致',
      'graph-budget-exhausted': '工序图规模超过本阶段预算',
      'shared-graph-budget-exhausted': '交付修复的剩余图预算不足以校准和试排',
      'no-eligible-transfers': '没有合格的转移动作',
      'no-eligible-edit': '没有合格的试排动作',
      'no-late-lots': '所有已排批次均在统计月内完成',
      'no-protected-delivery-gain': '试排未能在保护条件内增加月内出片',
      'no-month-feasible-final-cp-tail': '没有末炉已放行且余下 CP 工时能赶上月界的欠产批',
      'no-protected-final-cp-delivery-gain': '末炉后改排未找到通过保护条件的月内增量',
      'no-predicted-swap-delivery': '未找到按工时可使至少一批在月内完成的同产品对调',
      'no-certified-swap-window': '对调位置的后续工序时段不足',
      'no-protected-swap-delivery-gain': '对调复算未产生通过保护条件的月内增量',
      'no-planned-appointments': '没有待执行借机预约',
      'no-two-wafer-window': '没有满足纯加工、剩片和后续预约的时段',
      'no-protected-borrow-improvement': '试排改进未通过月内交付、换线或末端保护',
      'no-protected-improvement': '试排没有通过保护条件并改善结果',
      'final-audit-failed': '最终硬约束复核未通过'
    };
    var note = label + ' · 复算 ' + num(stage.graphEvaluations) + ' 组 · ' +
      ((stage.stageRuntimeMs || stage.runtimeMs || 0) / 1000).toFixed(2) + ' 秒 · ';
    note += stage.applied ? '已采用。' : '沿用上一方案，' + (reasons[stage.skipReason] || '没有可采用的候选') + '。';
    if (stage.before && stage.after) {
      note += ' 月内出片 ' + num(stage.before.completedWafers) + ' → ' + num(stage.after.completedWafers) +
        ' 片，月内换线 ' + num(stage.before.changeovers) + ' → ' + num(stage.after.changeovers) +
        ' 次，全程换线 ' + num(stage.before.wholeScheduleChangeovers) + ' → ' +
        num(stage.after.wholeScheduleChangeovers) + ' 次。';
    }
    var chosen = stage.move && (stage.move.moved || (stage.move.adjustments || []).map(function (row) {
      if (row.batchId) return {lot: row.batchId, step: row.step + (row.chamber ? ' · ' + row.chamber : '')};
      if (row.action === 'reuse-successor-card') return {lot: row.lotId, step: row.step + ' ' + row.fromCard + ' → ' + row.toCard};
      return {lot: row.lotId, step: row.step};
    }));
    if (chosen && !chosen.length && stage.move.lotId) chosen = [{lot: stage.move.lotId, step: 'CP1'}];
    if (!chosen && stage.movedOperations) {
      chosen = stage.movedOperations.map(function (row) { return {lot: row.lotId, step: row.step}; });
    }
    if (stage.applied && chosen && chosen.length) {
      note += ' 选中 ' + chosen.map(function (row) { return row.lot + ' ' + row.step; }).join('、') + '。';
    }
    return '<div class="note-card">' + esc(note) + '</div>';
  }

  function deliveryComparison(comparison, selectedTrial) {
    var reasons = {'delivery-decreased': '有产品月内出片减少',
      'unscheduled-lots-increased': '未排 Lot 增加',
      'no-monthly-changeover-improvement': '月内换线未减少',
      'whole-schedule-changeovers-increased': '全排程换线增加',
      'joint-regression': '月内出片减少且换线增加', objective: '原方案评分更高'};
    var labels = {'ga-delivery': '分批投料交付保护', 'ga-dual-delivery': '分批投料双参考保护',
      'ga-month-end': '月末交付试排', 'ga-month-end-cross-policy': '月末双策略交付保护',
      'ga-month-end-polish': '双策略后试排'};
    function referenceDetail(comparison) {
      var reason = comparison.rejection || comparison.selectionRejection;
      return '<p>候选 ' +
        num(comparison.referenceTrial) + '（参考）→ ' + num(comparison.candidateTrial) + '（试排） · 月内出片 ' +
        num(comparison.referenceWafers) + ' → ' + num(comparison.candidateWafers) + ' 片 · 月内换线 ' +
        num(comparison.referenceChangeovers) + ' → ' + num(comparison.candidateChangeovers) + ' 次 · 全排程换线 ' +
        num(comparison.referenceWholeScheduleChangeovers) + ' → ' +
        num(comparison.candidateWholeScheduleChangeovers) + ' 次</p><p>PPN 增加 ' +
        num(comparison.improvedProducts) + ' · 持平 ' + num(comparison.unchangedProducts) + ' · 减少 ' +
        num(comparison.decreasedProducts) +
        (reason ? ' · ' + esc(reasons[reason]) : '') + '</p><ul>' +
        comparison.products.filter(function (row) { return row.deltaWafers !== 0; }).map(function (row) {
          return '<li>' + esc(row.ppn) + ' · ' + num(row.referenceWafers) + ' → ' +
            num(row.candidateWafers) + ' 片</li>';
        }).join('') + '</ul>';
    }
    return '<details class="config-details"><summary>' + (labels[comparison.phase] || '末次候选比较') + ' · ' +
      (comparison.selected ? '采用试排' : '保留参考方案') +
      (selectedTrial ? ' · 选中候选 ' + num(selectedTrial) : '') + '</summary>' +
      (comparison.recipeAffinityFrom == null ? '' : '<p>自 ' + esc(A.fmtDateTime(comparison.recipeAffinityFrom)) +
        ' 调整派工优先级 · 参考工序 ' + num(comparison.referenceOperationCount) + ' 道' +
        (comparison.additionalLotCount == null ? '' : ' · 补足需求 ' + num(comparison.additionalLotCount) + ' Lot') +
        '</p>') +
      (comparison.targetLots == null ? '' : '<p>为 ' + num(comparison.targetLots.length) +
        ' 个参考方案中跨月 48 小时内完工的 Lot 提高派工优先级。</p>') +
      referenceDetail(comparison) +
      (comparison.additionalReference ? referenceDetail(comparison.additionalReference) : '') + '</details>';
  }

  function changeoverReport(result) {
    var change = result.changeovers, opt = result.optimization || {};
    var summary = Object.keys(change.categories).map(function (key) {
      return A.changeoverLabels[key] + ' ' + num(change.categories[key]);
    }).join(' · ');
    var hotspots = change.hotspots.filter(function (item) { return item.count > 0; }).slice(0, 12);
    var transitions = change.topTransitions.slice(0, 12);
    var list = function (rows, describe) {
      return rows.length ? '<ol>' + rows.map(function (row) { return '<li>' + esc(describe(row)) + '</li>'; }).join('') +
        '</ol>' : '<p>本期没有匹配记录。</p>';
    };
    return '<div class="card"><div class="card-head"><div><h3>换线诊断</h3><p>' +
      A.fmtDateTime(change.start) + ' → ' + A.fmtDateTime(change.end) + ' · ' +
      (opt.algorithm === 'ga' ? '遗传算法 · 种子 ' + opt.seed : '派工策略搜索') +
      ' · 候选 ' + opt.evaluations + ' / ' + opt.evaluationBudget + ' · 解码 ' + opt.decodes +
      ' · 耗时 ' + (result.runMs / 1000).toFixed(2) + ' 秒</p></div>' +
      '<button class="btn ghost small" data-export="changeovers">导出诊断 JSON</button></div>' +
      '<div class="card-body"><p>' + esc(summary) + '</p><p>月内准备占机 ' +
      (result.metrics.preparationWindowMinutes / 60).toFixed(1) + ' h · 首笔单列 ' + num(change.initialEvents) +
      ' · 变化无法确认 ' + num(change.unknownEvents) + ' · 可复核机会 ' + num(change.opportunities) +
      ' · 已知温度切换 ' + num(change.temperatureChanges) + ' · 温度信息不全 ' + num(change.unknownTemperature) +
      '</p><p>输入摘要 <code>' + esc(change.inputSha256) + '</code></p>' +
      '<details class="config-details" open><summary>机台热区与折返</summary>' + list(hotspots, function (row) {
        return row.machine + ' · 换线 ' + row.count + ' · 单批短连跑 ' + row.shortRuns + ' · A→B→A ' + row.reversals;
      }) + '</details><details class="config-details"><summary>高频 Recipe 与针卡组合</summary>' +
      list(transitions, function (row) {
        return row.fromRecipe + ' / ' + row.fromCard + ' → ' + row.toRecipe + ' / ' + row.toCard + ' · ' + row.count + ' 次';
      }) + '</details><p>按机台查看前后 Lot、工序、温度和派工当时的候选证据。可复核机会仍需重新排程验证。</p></div></div>';
  }

  function mpsKpi(color, label, value, unit) {
    return '<div class="kpi ' + color + '"><div class="kpi-label">' + label + '</div>' +
      '<div class="kpi-value">' + value + (unit ? '<small>' + unit + '</small>' : '') + '</div>' +
      '</div>';
  }

  function mpsTableCard(rows) {
    return '<div class="table-card" style="margin-top:18px">' +
      '<div class="toolbar" style="margin:0;border:0;border-bottom:1px solid var(--line);border-radius:0;box-shadow:none">' +
        '<span class="label">筛选</span>' +
        '<input class="input search" id="mps-q" placeholder="搜索 PPN，如 PPN01" value="' + esc(A.state.mps.q) + '">' +
        '<select class="select" id="mps-platform"><option value="all">全部 Platform</option>' +
          Array.from(new Set(A.state.data.mps.map(function (m) { return m.platform; }))).map(function (p) { return '<option value="' + p + '"' + (A.state.mps.platform === p ? ' selected' : '') + '>' + p + '</option>'; }).join('') +
        '</select>' +
        '<span class="filter-count" id="mps-count">' + filteredMpsRows(rows).length + ' / ' + rows.length + ' 个 PPN</span>' +
      '</div>' +
      '<div id="mps-table-wrap">' + mpsTableHTML(rows) + '</div>' +
    '</div>';
  }

  function filteredMpsRows(rows) {
    var q = A.state.mps.q.trim().toUpperCase();
    return rows.filter(function (x) {
      if (A.state.mps.platform !== 'all' && x.platform !== A.state.mps.platform) return false;
      if (q && x.ppn.toUpperCase().indexOf(q) < 0) return false;
      return true;
    });
  }

  function mpsTableHTML(rows) {
    var f = filteredMpsRows(rows);
    var body = f.map(function (x) {
      var status = x.status === '达成' ? '<span class="pill green">达成</span>' : '<span class="pill red">缺口 ' + (-x.delta) + '</span>';
      return '<tr class="clickable" data-product="' + esc(x.ppn) + '">' +
        '<td>' + pfBadge(x.platform) + '</td>' +
        '<td><span class="id">' + esc(x.ppn) + '</span></td>' +
        '<td class="num">' + num(x.mps) + '</td>' +
        '<td class="num">' + num(x.lots) + '</td><td class="num">' + num(x.wip) + '</td>' +
        '<td class="num">' + num(x.completed) + '</td><td class="num">' +
        (x.actual == null ? '未提供' : num(x.actual)) + '</td>' +
        '<td class="num ' + (x.delta < 0 ? 'neg' : 'pos') + '">' + (x.delta >= 0 ? '+' : '') + num(x.delta) + '</td>' +
        '<td><div class="row" style="gap:7px"><span class="tiny">' + pct(x.rate, 0) + '</span><div style="width:54px">' + bar(x.rate, x.rate >= 1 ? 'teal' : 'red') + '</div></div></td>' +
        '<td class="tiny">' + fmtDate(x.first) + '</td>' +
        '<td class="tiny">' + fmtDate(x.last) + '</td>' +
        '<td>' + status + '</td></tr>';
    }).join('');
    if (!body) body = '<tr><td colspan="' + 12 + '"><div class="empty-state">没有匹配的 PPN</div></td></tr>';
    return '<div class="table-scroll"><table class="data-table"><thead><tr>' +
      '<th>Platform</th><th>PPN</th><th class="right">Excel MPS (wafer)</th><th class="right">待排 Lot</th><th class="right">在制 Lot</th><th class="right">排产预计 (wafer)</th><th class="right">实际完成 (wafer)</th><th class="right">差异 (wafer)</th><th>达成率</th><th>首件完成</th><th>末件完成</th><th>状态</th>' +
      '</tr></thead><tbody>' + body + '</tbody></table></div>';
  }

  function renderMpsTable() {
    var rows = mpsRows();
    var wrap = $('#mps-table-wrap');
    if (wrap) wrap.innerHTML = mpsTableHTML(rows);
    var c = $('#mps-count'); if (c) c.textContent = filteredMpsRows(rows).length + ' / ' + rows.length + ' 个 PPN';
  }

  function platformMpsChart(rows) {
    var groups = Array.from(new Set(rows.map(function (r) { return r.platform; }))).map(function (p) {
      var arr = rows.filter(function (x) { return x.platform === p; });
      return { p: p,
        target: arr.reduce(function (a, x) { return a + x.mps; }, 0),
        done: arr.reduce(function (a, x) { return a + x.completed; }, 0) };
    });
    var w = 620, h = 238, pl = 38, pr = 14, pt = 18, pb = 34;
    var iw = w - pl - pr, ih = h - pt - pb;
    var max = Math.max.apply(null, groups.map(function (g) { return Math.max(g.target, g.done); }).concat([1]));
    var step = iw / groups.length, bw = Math.min(20, step * 0.18);
    var svg = '<svg class="weekly-chart" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">';
    for (var i = 0; i <= 4; i++) {
      var y = pt + ih - ih * i / 4;
      svg += '<line x1="' + pl + '" y1="' + y + '" x2="' + (w - pr) + '" y2="' + y + '" stroke="#edf1f7"/>';
      svg += '<text x="' + (pl - 7) + '" y="' + (y + 3) + '" text-anchor="end" font-size="8" fill="#94a1b4">' + (max * i / 4 / 1000).toFixed(1) + 'k</text>';
    }
    groups.forEach(function (g, i) {
      var cx = pl + step * i + step / 2;
      var vals = [{ v: g.target, c: '#dfe7f5', o: -bw * 1.55 }, { v: g.done, c: '#108c72', o: -bw / 2 }];
      vals.forEach(function (v) {
        var hh = ih * v.v / max;
        svg += '<rect x="' + (cx + v.o) + '" y="' + (pt + ih - hh) + '" width="' + bw + '" height="' + hh + '" rx="2.5" fill="' + v.c + '"/>';
      });
      svg += '<text x="' + cx + '" y="' + (h - 16) + '" text-anchor="middle" font-size="9" font-weight="700" fill="#2c3d58">' + g.p + '</text>';
      svg += '<text x="' + cx + '" y="' + (h - 4) + '" text-anchor="middle" font-size="7.5" fill="#94a1b4">' + num(g.done) + ' / ' + num(g.target) + '</text>';
    });
    svg += '</svg>';
    return svg + '<div class="chart-legend"><span><i style="background:#dfe7f5"></i>Excel MPS</span><span><i style="background:#108c72"></i>算法完成</span>' +
      '</div>';
  }

  function weeklyChartSVG(r, w, h) {
    var weeks = r.weekly || [];
    if (!weeks.length) return '<div class="empty-state">暂无可统计的周完成数据。</div>';
    var hasTargets = !!r.weeklyHasTargets;
    var pl = 38, pr = 14, pt = 16, pb = 30;
    var iw = w - pl - pr, ih = h - pt - pb;
    var max = Math.max.apply(null, weeks.map(function (x) {
      return hasTargets ? Math.max(x.targetCum, x.plannedCum) : x.plannedWeek;
    }).concat([1]));
    var step = iw / weeks.length, bw = Math.min(hasTargets ? 28 : 36, step * (hasTargets ? 0.25 : 0.32));
    var svg = '<svg class="weekly-chart" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">';
    for (var g = 0; g <= 4; g++) {
      var y = pt + ih - ih * g / 4;
      svg += '<line x1="' + pl + '" y1="' + y + '" x2="' + (w - pr) + '" y2="' + y + '" stroke="#edf1f7"/>';
      svg += '<text x="' + (pl - 7) + '" y="' + (y + 3) + '" text-anchor="end" font-size="8" fill="#94a1b4">' + (max * g / 4 / 1000).toFixed(1) + 'k</text>';
    }
    weeks.forEach(function (x, i) {
      var cx = pl + step * i + step / 2;
      if (hasTargets) {
        var h1 = ih * x.targetCum / max, h2 = ih * x.plannedCum / max;
        svg += '<rect x="' + (cx - bw - 2) + '" y="' + (pt + ih - h1) + '" width="' + bw + '" height="' + h1 + '" rx="3" fill="#dfe7f5"/>';
        svg += '<rect x="' + (cx + 2) + '" y="' + (pt + ih - h2) + '" width="' + bw + '" height="' + h2 + '" rx="3" fill="#108c72"/>';
        svg += '<text x="' + (cx + 2 + bw / 2) + '" y="' + (pt + ih - h2 - 5) + '" text-anchor="middle" font-size="8" fill="#108c72" font-weight="700">' + x.plannedCum + '</text>';
      } else {
        var hh = ih * x.plannedWeek / max;
        var yTop = pt + ih - hh;
        svg += '<rect x="' + (cx - bw / 2) + '" y="' + yTop + '" width="' + bw + '" height="' + hh + '" rx="3" fill="#108c72"/>';
        svg += '<text x="' + cx + '" y="' + (yTop - 5) + '" text-anchor="middle" font-size="8" fill="#108c72" font-weight="700">' + x.plannedWeek + '</text>';
      }
      svg += '<text x="' + cx + '" y="' + (h - 9) + '" text-anchor="middle" font-size="8.5" fill="#6b7a91" font-weight="600">' + x.week + '</text>';
      svg += '<text x="' + cx + '" y="' + (h - 1) + '" text-anchor="middle" font-size="7.5" fill="#a6b2c4">' + fmtDate(x.end - 1) + '</text>';
    });
    svg += '</svg>';
    return svg;
  }

  function chartLegend(hasTargets) {
    if (!hasTargets) return '<div class="chart-legend"><span><i style="background:#108c72"></i>每周完成</span></div>';
    return '<div class="chart-legend"><span><i style="background:#dfe7f5"></i>累计目标</span><span><i style="background:#108c72"></i>累计完成</span></div>';
  }

  A.mpsRows = mpsRows;
  A.renderMps = renderMps;
  A.renderMpsTable = renderMpsTable;
  A.openProductDrawer = A.openProductDrawer || function () {};
})();
