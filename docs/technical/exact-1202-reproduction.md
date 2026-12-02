# 离线 CP-SAT 排产

生产服务继续按既有调度配置运行。离线程序使用 Python 3.11 或以上版本，接受标准排产输入 JSON 或压缩后的 JSON，工序、资源、借机与评分沿用生产格式。

```powershell
python -m venv .exact-venv
& .\.exact-venv\Scripts\python.exe -m pip install -r requirements-exact.txt
& .\.exact-venv\Scripts\python.exe tools/exact_schedule.py examples/exact-small.json --wall-seconds 20 --out exact-small-result.json
& .\.exact-venv\Scripts\python.exe -m unittest discover -s tests -p 'test_exact*.py' -v
```

`--options` 可读入独立的选项 JSON。`--hint` 可读入同一输入指纹的生产排程或以前的离线结果。`--generate-hint` 从输入在线生成一次生产解码，`--generate-ga-hint` 从输入运行生产搜索。两者的初解用时均计入墙钟。结果保存完整排程、生产复算、五项评分、逐阶段状态和界。没有求解器排程时命令退出码为 2，有硬违规时为 1。输出可能包含原始输入及派工，应写入本地结果目录。

| 模式 | 可变决策与界范围 |
| --- | --- |
| `full` | 放开工序时刻、CP 机台与针卡、机台序列、BAKE 炉批与腔位，以及生产允许移动的 PM 和借机。保留生产预排的取消状态，允许满足固定在制纯加工证据的预约恢复。 |
| `nominal-calendar` | 放开工序时刻、CP 和 BAKE 决策。日历锁定在生产预排结果。 |
| `fixed-order` | 沿用初解的 CP 机台、针卡与顺序，以及 BAKE 成员、腔位与顺序。CP-SAT 调整工序时刻。已有的借机余两片例外必须保持有效。 |
| `fixed-assignments` | 固定 CP 机台与针卡和 BAKE 成员与腔位，放开序列和时刻。借机规则同 `fixed-order`。 |
| `neighborhood` | 从已核验排程选择月界附近的 Lot 和相邻工序，放开选中 CP 工序的机台、针卡和顺序，以及选中 BAKE 批次的成员、炉腔和顺序。其余工序保留原分配和相对顺序。可选的 `--neighborhood-window-hours` 还固定未选中资源工序时刻，并限制选中工序的时间窗。 |

排序依次最大化月内完成的 wafer 数、最小化月内换线、最小化全程换线、最早结束最后一个 Lot、最早结束生产资源占用。月末是严格的右开边界。CP 换线按相邻生产事件的纯加工开始时刻计算，针卡号表示库存充足的型号。QTIME 到达即开始。BAKE 按同完整 Recipe 最多 4 个 Lot 组批，启动后第 26 小时放行 Lot，第 28 小时释放炉腔。固定 WIP 保留占用及适用的 CP 前驱状态，排除其 Lot 的重新排程和完工计分。整数时基从输入和工时求公约数，结果使用生产 epoch 毫秒；输入工时须能表示为整微秒。

求解范围会记录实际时间刻度。带借机严格顺延条件时，粗刻度可能遗漏格点间的可行时刻。`--time-quantum-us 1` 可将离线模型细化到整微秒。容量上界的放松允许恰在月末完工，以覆盖不同离散刻度与格点之间的时刻。

CP-SAT 对大规模完整热启动先尝试在完整约束内验证固定提示值，记录为 `incumbentValidation`，该阶段只证明该排程可行。之后的目标阶段不固定提示。每层界适用于该行 `boundScope` 及此前固定的目标值。只有 `previousObjectivesProven` 为真时，前层才已在相应范围内证明最优。没有原生目标界时，主目标另记一条忽略资源冲突和准备时间的路线最早完工上界。

`--strict-improve` 可检验一个目标层能否严格改善。更高优先级的目标固定为所给排程的值。可重复指定 `--require-monthly-lot`，按源行键要求目标 Lot 在月内完成。返回不可行时，证明限于所声明的模式、时间窗、指定 Lot 和固定的前置目标。

## 冻结场景复验

实验命令需要本地冻结证据根目录，包含 `frozen_baseline` 和 `independent_acceptance`。仓库只版本化合成小例、对照清单及去敏汇总。

```powershell
$fixtures = 'E:\xmc\output\experiments\20261202_lot_delivery'
$results = Join-Path $fixtures 'exact-scheduling'
$py = '.\.exact-venv\Scripts\python.exe'
& $py tools/run_exact_experiment.py --fixtures $fixtures --out (Join-Path $results 'repeat-historical') --calibrate --strict
& $py tools/run_exact_experiment.py --fixtures $fixtures --out (Join-Path $results 'repeat-cold') --mode full --temperature cold
& $py tools/run_exact_experiment.py --fixtures $fixtures --out (Join-Path $results 'repeat-fixed-order') --mode fixed-order --temperature warm --strict
& $py tools/run_exact_experiment.py --fixtures $fixtures --out (Join-Path $results 'repeat-hybrid') --mode fixed-order --temperature hybrid --budget extended --extended-seconds 300
```

默认匹配各场景的原始单逻辑核墙钟预算。`--hint-dir` 可从先前实验读取已经单独复算的排程作为新热启动提示。`--audit-schedule` 可独立复验同一场景的导出排程。原启发式的搜索限制是完整解码和 GA 评估预算，CP-SAT 使用墙钟。原始单核匹配与扩时分开归档。

本地 `tools/exact_incumbents.py` 按输入指纹登记独立复算通过的排程，只在五项字典序严格改善时更换当前最佳值。相同输入的不同种子仍分别与各自基准比较，交换的提示记录实际来源。可用 `tools/run_exact_experiment.py --incumbent-archive` 读取后作为新邻域的起点。
