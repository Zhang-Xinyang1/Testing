# 离线 CP-SAT 排产

生产服务继续按既有调度配置运行。离线程序使用 Python 3.11 或以上版本，接受标准排产输入 JSON 或压缩后的 JSON，工序、资源、借机与评分沿用生产格式。

```powershell
python -m venv .exact-venv
& .\.exact-venv\Scripts\python.exe -m pip install -r requirements-exact.txt
& .\.exact-venv\Scripts\python.exe tools/exact_schedule.py examples/exact-small.json --wall-seconds 20 --out exact-small-result.json
& .\.exact-venv\Scripts\python.exe -m unittest discover -s tests -p 'test_exact*.py' -v
```

`--options` 可读入独立的选项 JSON。`--hint` 可读入同一输入指纹的生产排程或以前的离线结果。`--generate-hint` 从输入在线生成一次生产解码，`--generate-ga-hint` 从输入运行生产搜索，`--generate-campaign-hint` 用同 Recipe 连续生产策略生成新的候选起点。初解生成时间均计入墙钟。结果保存完整排程、生产复算、五项评分、逐阶段状态和界。没有求解器排程时命令退出码为 2，有硬违规时为 1。输出可能包含原始输入及派工，应写入本地结果目录。

| 模式 | 可变决策与界范围 |
| --- | --- |
| `full` | 放开工序时刻、CP 机台与针卡、机台序列、BAKE 炉批与腔位，以及生产允许移动的 PM 和借机。保留生产预排的取消状态，允许满足固定在制纯加工证据的预约恢复。 |
| `nominal-calendar` | 放开工序时刻、CP 和 BAKE 决策。日历锁定在生产预排结果。 |
| `fixed-order` | 沿用初解的 CP 机台、针卡与顺序，以及 BAKE 成员、腔位与顺序。CP-SAT 调整工序时刻。已有的借机余两片例外必须保持有效。 |
| `fixed-order-calendar` | 保留 CP、BAKE 的资源顺序和分配。CP-SAT 调整工序时刻及可移动 PM、借机和适用的余两片例外。 |
| `fixed-assignments` | 固定 CP 机台与针卡和 BAKE 成员与腔位，放开序列和时刻。借机规则同 `fixed-order`。 |
| `neighborhood` | 从已核验排程选择月界附近的 Lot 和相邻工序，放开选中 CP 工序的机台、针卡和顺序，以及选中 BAKE 批次的成员、炉腔和顺序。其余工序保留原分配和相对顺序。可选的 `--neighborhood-window-hours` 还固定未选中资源工序时刻，并限制选中工序的时间窗。 |

排序依次最大化月内完成的 wafer 数、最小化月内换线、最小化全程换线、最早结束最后一个 Lot、最早结束生产资源占用。月末是严格的右开边界。CP 换线按相邻生产事件的纯加工开始时刻计算，针卡号表示库存充足的型号。QTIME 到达即开始。BAKE 按同完整 Recipe 最多 4 个 Lot 组批，启动后第 26 小时放行 Lot，第 28 小时释放炉腔。固定 WIP 保留占用及适用的 CP 前驱状态，排除其 Lot 的重新排程和完工计分。整数时基从输入和工时求公约数，结果使用生产 epoch 毫秒；输入工时须能表示为整微秒。

求解范围会记录实际时间刻度。热启动还把提示的加工、批次、PM 和借机时刻纳入公约数。带借机严格顺延条件时，粗刻度可能遗漏格点间的可行时刻。`--time-quantum-us 1` 可将离线模型细化到整微秒。容量上界的放松允许恰在月末完工，以覆盖不同离散刻度与格点之间的时刻。

CP-SAT 对大规模完整热启动先尝试在完整约束内验证固定提示值，记录为 `incumbentValidation`，该阶段只证明该排程可行。之后的目标阶段不固定提示。每层界适用于该行 `boundScope` 及此前固定的目标值。只有 `previousObjectivesProven` 为真时，前层才已在相应范围内证明最优。没有原生目标界时，主目标另记一条忽略资源冲突和准备时间的路线最早完工上界。

`--strict-improve` 可检验一个目标层能否严格改善。更高优先级的目标固定为所给排程的值。可重复指定 `--require-monthly-lot`，按源行键要求目标 Lot 在月内完成。返回不可行时，证明限于所声明的模式、时间窗、指定 Lot 和固定的前置目标。

`--strict-reference` 可单独指定确定严格改善门槛的已核验排程，与 `--hint` 可以使用不同文件。省略提示时按同一门槛进行纯冷启动。证明队列分别保存门槛排程与提示的摘要。

`--resource-order-template` 接受来自另一份相同批次和工艺输入的 CP 顺序、针卡指派、炉批和腔序。参数 `--hint` 仍须提供目标输入的已核验排程。`fixed-order-calendar` 在目标释放和生产日历下重新计时。`neighborhood --neighborhood-flexible-calendar` 按供体时刻与目标路线最早开工的冲突开放部分 CP 和 BAKE。模板试验记录目标输入指纹，也可导出劣于目标档案的诊断排程。冻结入口还逐字段核对源输入、业务选项并由目标验收器复算。

冻结转移工具 `tools/exact_transfer.py --relabel-by-release` 可以按目标释放升序与供体路线实际首次占用升序配对，仅重新标记业务同类且无身份约束的工序轨迹。记录配对前后有释放冲突的批数及冲突小时数，再由目标模型及独立验收器计算实际排程。

拼接资源模板时，可用 `--fixed-template-operations` 指定必须保留目标初解真实时刻的工序。开炉时刻固定后仍保留整炉实际放行及冷却，CP 保留准备与纯加工的实际时刻。模板中的其余占用按传入相对顺序重新计时。

`--neighborhood-selection` 用 JSON 指定可动的 `cp`、`bake` 工序以及 `pmIds`、`borrowIds`。工序用 `lotKey` 和 `opIndex` 标识；空数组锁定该类资源。`allowBorrowGrace` 为 `false` 时，开放的借机只可在原普通预约窗口内移动。仍要提供同一输入的已核验提示及 `--mode neighborhood --neighborhood-flexible-calendar`。`--primary-only` 可在主目标结束后立即输出完整排程，五项评分随排程回算。

证明队列 `tools/exact_proof_queue.py` 将同一完整模型拆为互补子问题。可按 Lot 是否月内完成、CP 工序是否在某毫秒前开始、CP 工序是否选择指定机台或机台集合划分。机台集合使用 `cp-machine-in` 和 `machines` JSON 数组。队列在 Git 工作树外保存分支、结果、输入与代码摘要、运行日志及峰值内存。超时、资源保护中止和 `UNKNOWN` 的叶节点保持开放。所有叶节点不可行以后，仍需独立复跑并审查模型范围和时基，才能录入全局证明台账。

```powershell
python tools/exact_proof_queue.py --queue $proofDir init --input examples/exact-small.json --all-monthly --time-quantum-us 1000
@{ kind = 'cp-machine'; lotKey = 'LOT-000001'; opIndex = 0; machine = 'DEMO-CP-01' } | ConvertTo-Json | Set-Content -Encoding utf8 $decisionFile
python tools/exact_proof_queue.py --queue $proofDir split root --decision $decisionFile
python tools/exact_proof_queue.py --queue $proofDir run root/0 --wall-seconds 30 --max-private-gib 2
python tools/exact_proof_queue.py --queue $proofDir run root/1 --wall-seconds 30 --max-private-gib 2
python tools/exact_proof_queue.py --queue $proofDir status
```

`--capacity-cuts` 可选 `processing` 或 `setup`，在完整全月模型中追加工作量约束。按需 CP 编码启用此选项时，还会复用占用区间的机台选择，限制各机月内首次出现的已知配方。默认省略这些冗余行，以降低内存占用。

`--cp-encoding lazy` 可用于完整全月或严格改进检验。它保留机台、卡、真实占用区间、所有日历和 BAKE，并按各轮候选所选的 CP 前驱补充约束。只有全部选中前驱已按原规则链接的解才可导出排程。中间主模型是松弛域，松弛域不可行可以排除同范围内的原问题。逐轮状态和模型摘要在阶段记录中保留，`--progress-jsonl` 可以在结果文件产生前持续写出事件。`--cp-refinements` 保存各轮累计前驱边，下次可读取后继续求解。证明队列会为同一组互补条件共享这些条件约束，并随每次尝试固定保存前后快照。

完整模型可用 `--bake-encoding pooled` 表示同质炉腔。固定占用、可动预约和可用状态完全相同的炉腔合用等容量约束，解出后按真实腔位还原。结果阶段保留池大小及折算前后的选择数。`--solver-presolve light` 使用单轮预处理，关闭变量探测、对称检测和本轮提示修复。该选项改变搜索顺序及资源占用，保持模型约束。

`--bake-encoding sorted` 再按配方集中同一开炉时刻的必做工序，每炉最多四批。它按原 Lot 和工序索引还原成员，沿用完整炉腔的合池占用，保留放行时刻和冷却结束时刻。复验计数层的时间格点时，先用业务炉批评估原决策，再对整数时刻重组等时炉批。

`--lazy-link-seconds` 给每轮按需前驱搜索分配上限，优先选择更多已链接的 CP 前驱。如果当轮未找到候选，剩余预算改做严格门槛的可行性检验。原严格改善条件继续执行。所有可行排程按真实业务目标回算，链接数的目标界不用于生产评分证明。

`--compact-cards` 可用于完整完工片数模型，或固定完工片数之后的月内换线严格检验。配方集合、机台类型资格、换卡工时相同的针卡型号归为一组，已实装及固定在制的已知针卡型号保留。替换不会改变纯加工时刻，并只会缩短准备或减少计分换线。该模式仅求指定层，排程仍输出五项业务评分。

`--lot-symmetry` 可用于完整根模型。对投料时刻、实际路线、资格、片数和其他业务属性相同，且没有身份绑定的 Lot，只按源行键顺序约束首个实际资源操作的准备开始或开炉时刻。标准入口可同步重贴提示排程的标签。该模式使用独立根队列，和指定 Lot 或按 Lot 身份划分的证明分支分别记录。

`--all-monthly` 要求全部可计分 Lot 在严格月界前完工，并按路线后缀工时反推每道工序的最晚时刻。若独立复算确认达到了绝对可计分片数，主目标的可行值和上界相等。邻域的 `--neighborhood-flexible-calendar` 可放开生产允许移动的 PM 和借机，`--neighborhood-fill-on-time` 可在晚交 Lot 数不够时纳入月界前的候选 Lot。未发现可行表时，仍按实际模型和时基区分受限不可行与限时未知。

固定顺序模式可在 `--hint` 之外用 `--cp-order-template` 传入候选 CP 次序。输入是带 `lotKey`、`opIndex` 和可选 `machine`、`card`、数值 `start` 的记录列表。给定的 `start` 用来表示同机次序，实际开工及占用仍由模型求解。提供模板的实验界限于该顺序。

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

机群邻域可用 `--group-neighborhood wait`、`deadline` 或 `spread` 选择焦点和候选工序。`--group-chain CP-A CP-C CP-B` 依次指定瓶颈、桥接和接收机群，`--group-window-hours` 控制候选工序的选择时间范围。 `--group-retime-receivers` 还允许接收机台的少量相邻工序调整时刻。`--group-minimum-moves` 可对两段改派分别要求最低数量，求解器仍按五级生产评分比较同一范围内的排程。

`tools/exact_bound.py` 运行独立的月内完工片数上界。 `--keep-accepted-borrows` 进一步保留所有已被生产预排接受的借机承诺，计算该前提下的容量上界。两种上界分别记录范围。

Recipe 初解根据产品路线、机台资格、配方与针卡状态和负荷生成。默认可从当前输入识别瓶颈、桥接与接收组。指定 `--campaign-profile` 时仅运行相应策略的一次解码。匹配实验可用 `tools/run_exact_experiment.py --temperature campaign --mode fixed-order`。实验分别记录原始初解与 CP-SAT 返回的五项评分。

保留本地复验记录时，可用实验入口的 `--campaign-priority LOT_KEY OP_INDEX BIAS` 重跑一个定向 Recipe 初解。工序位置从 0 开始，负偏置在其他条件相同的候选中优先调度该工序。生成的排程仍按生产规则和原始输入指纹复验。
