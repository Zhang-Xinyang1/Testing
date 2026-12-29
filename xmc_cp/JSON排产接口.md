# JSON 全 CP 排产接口

在交付目录执行 `.\run-cp.cmd input.json output.json.gz 180 options.json`。支持 JSON 和 JSON.gz。第三个参数是确定性搜索配额，默认 180。第四个参数是可选配置文件。

## 求解规则

- 每批 1–25 片。每个产品只能使用工艺主数据确认的七类固定 STEP 顺序，排产不得增删、交换工序或 Recipe。主数据须另附 PPN、STEP、Recipe 和工时，Excel 的测试工艺表仅作演示导入。
- CP 工时按分钟/片录入，每道工序的纯加工时长等于该值乘以实际加工片数。同一机台相邻任务只要 Recipe 或针卡任一项变化，该次准备统一占 **2 小时**，配方和针卡同时变化不叠加。针卡编号代表可用数量充足的卡类，跨机时在接收机的准备工时内完成，不另加转机占用。
- BAKE 每批最多 **4 个 Lot**，允许同 Recipe、同温度及相同时长跨产品混批，不设 50 片上限。每炉批升 2 小时、烘烤 24 小时、降温 2 小时，完成烘烤时放行 Lot，降温结束才释放炉腔。
- 每个产品在 `meta.start` 开始的计划期内满足 MPS。各 Lot 的最后一道工序须在整批截止时间内完成。月内实绩使用 `actuals`，已按 Lot 进度跟踪的实绩记录应提供 `lotId` 以避免重复计数。
- 周交期 `Weekly Due` 用于周计划参考，不构成额外硬交期。月度 MPS 和每批整批截止时间是硬约束。
- `strictMonthlyCompletion: true` 启用严格月内交付。全部 Lot 须在计划月截止前走完整条路线，生产资源占用也须在月内结束。周交付只统计。满足硬约束后，依次最小化月内换线次数、全程换线次数和末批完工时间。
- 在严格月内模式下，`waferResume: true` 允许一道 CP 工序在借机或 PM 边界按整片暂停并回原机续做。分段之间保持原机台和针卡，预约释放后续做，Lot 的该道 CP 全批完成后才可进入后续工序。月内换线、全程换线和末批完工相同的情况下，再比较跨越预约的次数。发生续做时，CP 明细的 `processingSegments` 给出各段的时段与片数。
- 常规计划按北京时间周一到周日计算每个 CP `TYPE` 的合计可用机时。扣除在制、PM、借机、宕机后，保留 5 小时。剩余容量不足 5 小时，就全部保留。预计恢复的原机从恢复时刻起计入可用容量，加工和换线都计占用。应急模式可用预留机时。
- 满足硬约束后，最小化本月各机台换线次数之和，再压早末批完工。首道任务与已知装载状态不同也计换线，换线按准备开始时间归属月份。其后按 Lot 优先级加权压早完工，并尽量提前工序开工。优先级数字越大越优先。
- 宕机工序有预计恢复时间时，在满足全部硬约束的前提下优先原机续做，再比较换线。同一机台有多个预计恢复时间时取最晚值。恢复时间未知时，将剩余片数转给当前 RUN 的合规机台。其他待排工序始终只派给当前 RUN 机台。
- `OPTIMAL` 表示证明本次各目标最优。`FEASIBLE` 表示有通过校验的排程。`INFEASIBLE` 表示已证明无解。`UNKNOWN` 表示给定配额内未找到解。

## 滚动重排字段

| 字段 | 内容 |
| --- | --- |
| `meta` | 原计划期 `start` 和 `days`，重排时继续用于核对月度 MPS。 |
| `asOf` | 本次重排起点，缺省为 `meta.start`。使用现场快照对应的时间。 |
| `lots` | 支持九列数组。第十列可填整批截止时间，省略时取第八列 `monthlyDue`。第十一列可填 MES 稳定 `lotKey`，数组格式须同时有明确的第十列截止时间。对象格式推荐填写 `mesLotKey`（兼容 `lotKey`），其值在重排和结果中保持不变。日期按现场时区当天结束，带时分的截止时间允许恰好在该时刻完工。 |
| `lotProgress` | 逐批进度。含 `lotKey` 或唯一 `lotId`、`completedOperations`，已完成至少一道时填 `readyAt`，有正在做的工序时填 `active`。 |
| `active` | 当前开工工序按 `completedOperations` 定位。`RUNNING` 填 `start`、预计工序结束 `end`，以及 CP 的 `eqp` 和 `card`，或 BAKE 的 `chamber` 和 `resourceEnd`。`INTERRUPTED` 填原机台 `eqp`、`start`、`completedWafers` 及可选的 `recoverAt`。 |
| `emergency` | 布尔值，默认 `false`。允许动用周预留时设为 `true`。 |

用 `lotProgress` 提供进度后，求解器会为正常加工中的工序生成固定占用。已完工的批次填写完整工序数，`readyAt` 填末工序实际完工时间。使用旧格式 `wip` 的在制批次需转成 `lotProgress` 记录，以便核算最终交期和产量。每批只登记一次。

`lotProgress` 和 `actuals` 引用批次时优先使用 `mesLotKey`，缺省时才用唯一 `lotId`。`actuals` 是 MES 完工事件，必须提供稳定 `eventId` 和 `ppn`、`completedAt`、`wafers`。相同 `eventId` 的完全重复投递只计一次，同一 ID 内容变化或同一 Lot 出现两个不同完工事件会报错。尚未完工且不在待排清单的现场批次必须从 `lots` 移出并另登记在制，不能按表外历史出片计入 MPS。

事件示例，`MES-LOT-001` 为 `lots` 中的稳定键，`EV-001` 为 MES 完工事件键。

```json
{
  "lots": [
    ["L01", "PPN01", "E1", 25, "2026-09-01T00:00:00+08:00", "W1",
     "2026-09-07", "2026-09-30", 1, "2026-09-30T23:59:00+08:00", "MES-LOT-001"]
  ],
  "actuals": [{
    "eventId": "EV-001", "mesLotKey": "MES-LOT-001", "ppn": "PPN01",
    "wafers": 25, "completedAt": "2026-09-30T18:00:00+08:00"
  }]
}
```

### 预约改期与人工取消

`asOf` 快照前已执行的事实保留在 `executed: true` 与 `actualStart` 中。未执行预约不早于快照，按新窗口排程。PM 不得早于 `early` 或晚于 `over` 结束。借机最多从原计划 `plannedStart` 顺延 **4 小时**，且实际开始须在北京时间 **08:00–15:00**。只有 `date` 时原计划开始为当天 08:00。可跨午夜的持续时长仍按完整 `hours` 占用，最晚开始时间限制只约束开始时刻。

程序不会自动取消预约。确认人工取消时在原记录填写 `"cancelled": true`，输出 `schedule.rollingPlan.cancelledAppointments` 会保留人工取消清单。未填写取消且无合规窗口时，该次排产无解，必须由人工调整或取消后重跑。`plannedStart` 用于保存原计划，`actualStart` 用于已执行事实；旧输入中的 `start` 在有 `executed: true` 时也按实际开始读取。PM 和借机均可设置 `id` 作为稳定预约编号，缺省按输入行序编号。

例如，25 片的 L01 在 CP-01 测完 10 片后宕机。在完整输入中把 CP-01 的状态更新为非 RUN，并提供以下快照，当前工序将按剩余 15 片重排，之后的工序仍按 25 片处理。

```json
{
  "asOf": "2026-12-07T08:30:00+08:00",
  "emergency": true,
  "lotProgress": [{
    "lotId": "L01",
    "completedOperations": 0,
    "active": {
      "status": "INTERRUPTED",
      "eqp": "CP-01",
      "start": "2026-12-07T08:00:00+08:00",
      "completedWafers": 10
    }
  }]
}
```

输出 `schedule.rollingPlan.dispatch` 列出从 `asOf` 起 7 天内开工的工序，最晚截到本计划期末。`weeklyCapacity` 列出各 TYPE 的可用、已排和剩余小时。`mps` 按产品列出计划与预计完成量。

## 对接现场字段

在第四个参数 `options.json` 或输入 JSON 外层加入 `inputMap`。映射方向为**模型字段名 → 现场字段名**。`input` 处理顶层字段，其余分节处理记录字段。

```json
{
  "inputMap": {
    "input": {"lots": "batches", "asOf": "snapshotTime", "lotProgress": "progress"},
    "lots": {"lotId": "batchNo", "ppn": "productCode", "platform": "machineType", "waferQty": "qty", "releaseTime": "releasedAt", "dueAt": "deadline", "priority": "rank"},
    "eqp": {"id": "equipmentNo", "status": "equipmentState"},
    "lotProgress": {"lotId": "batchNo", "completedOperations": "stepsDone", "active": "operation"},
    "active": {"completedWafers": "qtyDone", "recoverAt": "estimatedRecovery"}
  }
}
```

Lot 使用对象格式时提供 `lotId`、`ppn`、`platform`、`waferQty`、`releaseTime`、`priority`，以及 `dueAt` 或 `monthlyDue`。`targetWeek` 和 `weeklyDue` 可省略。数组格式继续按既有列序解析。需转换状态值、单位或上游结构时，在 `tools/production_input.py` 扩展。
