# 冻结排产的日历和时间精度审查

审查覆盖 2026-12-02 的六份不同输入指纹及其八条对照结果。用原始冻结 JSON 复现生产 `place_plans`，保留输入行顺序、固定在制和原始机台。对照排程采用已验收的生产提交 `405062afc74612e86485b53c5e4fdd8af3db3d0e`。日历复演只运行预排，无需运行生产解码或求解器。

## 六份冻结结果

| 输入 | 可动 PM 请求／预留 | 日期借机请求／预留 | 预排取消 | 历史借机顺延 | 原始时间常数的公约数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 九波（两种种子） | 11／11 | 119／119 | 0 | 0 | 60,000 ms |
| 十三波（两种种子） | 11／11 | 119／119 | 0 | 各 1 | 60,000 ms |
| 混合在制 | 11／11 | 119／119 | 0 | 0 | 60,000 ms |
| 五波 | 11／11 | 119／119 | 0 | 0 | 60,000 ms |
| 一次投料 | 11／11 | 119／119 | 0 | 0 | 60,000 ms |
| 全 CP 在制 | 11／11 | 119／119 | 0 | 0 | 30,000 ms |

六份均启用借机前最后两片例外。预排零日历错误，借机源记录均为按日待执行。用于资源和工艺约束的源时间常数均为整毫秒。历史排程的工序、批次、维护和借机记录也未发现毫秒以下的数值。这里的公约数涵盖相对月初的投料、WIP、日历时点，以及每片 CP、换卡、PM 和借机时长。

## 预约保留规则

**已预排接受的借机必须保留。** `place_plans` 先落实固定在制、停机、PM 和借机，并把已安排的借机加入原机台占用。`simulate` 随后排产，生产占用须避开这些区间。两片例外可把已接受预约顺延至合格纯加工结束，机台和完整预约时长照旧。日期预约的普通开始必须在原日期北京时间 08:00 至 15:00（含边界），连续占用允许跨日。指定时刻按原值处理，已执行借机须保留原始时点。六份冻结输入均同时可保留 119 条预约。即使先按保留条数优化预约、再优化生产，保留数也必须为 119。保留原已接受状态没有删去这些输入的合法生产分支。 [生产日历及派工顺序](../../backend/scheduler.py#L405) [借机业务规则](前端技术文档.md#维护与借机) [两片例外提交](../../backend/borrow_grace.py#L300)

**区分业务守卫和诊断严重度。** 通用诊断将未执行的待执行预约记为 `C04`，将已执行预约遗漏或取消记为硬异常 `R05`。正式冻结验收另外重建源预排，要求无例外的预约状态与源预排一致，并检查请求、机台和时长。允许生产用量挤占已接受待执行预约会改变业务范围。 [生产诊断](../../backend/diagnostics.py#L195) [冻结验收的日历守卫](../../tools/run_exact_experiment.py#L181)

**通用输入的取消与恢复。** 非 RUN 原机台的待执行预约无法普通安排。与不可移动占用冲突的固定预约，以及在其完整合法窗口内都找不到连续空档的日期预约，也无法普通安排。已执行预约缺实际开始或与固定占用冲突属于输入错误。生产只为原先取消且指定开始、同时有同机固定 WIP 纯加工证据的预约提供恢复例外。因移动预约的贪心顺序而取消时，仅凭一次预排不能断定在重新安排日历后仍无解。通用全窗口模型应区分已执行、已接受、可恢复及可拒绝请求，明确哪些状态源自批准的业务承诺。若批准在生产前重新决定接受集合，可先按批准的日历优先级求解保留集合，再在其最优集合范围内排产。相关验收条件也须随口径调整。 [预排优先级](../../backend/input_rules.py#L141) [固定在制恢复规则](../../backend/borrow_grace.py#L213)

**当前范围边界。** 完整求解会放开已预排成功的可动 PM 和日期预约。PM 保留原作用设备，炉台维护同时占用其各腔，开始受原日期窗及 08:00 至 15:00 限制，完成须在 `Over` 日内。当前入口会先对生产预排的 PM 失败报错，因此尚未覆盖通用输入中“贪心预排失败、重新分配多个可动 PM 后可行”的联合日历。已接受预约的两片例外使用源预排的名义起点及区间，独立验收也使用该起点。若业务允许重新确定例外的名义起点，需增加单独的名义日历和对应验收。这些边界均未屏蔽六份冻结输入的已接受生产日历。 [完整日历建模](../../backend/exact_calendar.py#L285) [原名义区间诊断](../../backend/diagnostics.py#L225)

## 时间格点与证明适用范围

生产时间解析接受秒后 1 至 6 位小数，内部使用浮点 epoch 毫秒。普通投料及日历时点、工时校验和生产 `now + 1` 防停滞步长均未建立统一的整毫秒规则。余两片例外要求纯加工开始严格早于名义起点、纯加工结束严格晚于名义起点，且结束不晚于名义起点加两片工时。合法的结束、实际借机开始及此后的释放可能落在整数毫秒之间。 `--time-quantum-us 1000` 与输入及提示取公约数，实验应读取 `modelTimeQuantumUs`。 [源时点解析](../../backend/input_rules.py#L90) [epoch 毫秒转换及推进](../../backend/scheduler.py#L38) [借机严格边界](../../backend/borrow_rules.py#L22) [模型刻度](../../backend/exact_scheduler.py#L190)

合成校验将名义时间设为 `08:00:00`，令一片的纯加工从 `07:59:00.000001` 开始，恰好一分钟后结束。生产的 `grace_evidence` 接受这条预约顺延；浮点 epoch 毫秒记录的延迟约为 `0.00098 ms`。

**前三项计数目标可单列时间格点等价证明。** 固定机台、针卡、同资源顺序、炉批、预约使用方式及全部月界分类后，剩余的工艺与日历时序可写为差分约束。用同一精度单位表示业务常数。若每条简单有向环的非严格基础松弛量为零或至少 `g`，并且 `g` 大于该环所含严格边数乘以 1 ms，则可把每条严格边的最小分离统一改成 1 ms，仍保留可行性。基础松弛量为零且含严格边的环在任何正精度上都不可行。六份冻结源常数提供至少 30,000 ms 的 `g`。仅计 Lot 完工、CP 换线归月和每条例外的两道严格边，严格边总数在 2,400 以内。采用这一判据时仍应枚举实际证明模型的全部严格边并复核计数。

**全部严格时序比较均使用同一绝对时间锚点时，可以取更粗的安全刻度。** 月界、排产起点和两片例外的名义起点都是冻结常数。固定上述离散选择后，严格边都与同一个零时刻锚点相连。任一简单有向环最多经过该锚点一次，故最多含两条严格边。将每条严格边收紧一格 `δ`，无严格边的环权不变，含严格边的环原权至少为 `g`，收紧后仍大于零，只要 `2δ < g`。所有边界仍是 `δ` 的整数倍时，差分图最短路给出整格可行时刻。六份冻结输入的计数严格改进可以据此使用 1 秒刻度，条件是仅固定更高计数层，按机台或 Lot 月界分类的互补分支，以及上述原业务日历。按绝对时点分支须将其时间阈值纳入 `g`。端点目标、原提示附带的绝对尾部上限、未来将名义预约改成可选时点等情形须另行验算。

**末批完工和资源占用结束需要单独审查。** 即使格点变换保留片数和换线次数，最早时刻仍可能因强制分离改变。若使用 1 ms 来证明时刻严格改善不可行，应把目标截止值一并放进上述差分论证。建议以源文本可表达的微秒精度做这些挑战。若业务另行批准只在整毫秒上决策，可直接按该批准口径使用 1 ms。两者均需在证据中标明所覆盖的精度和预约范围。

针对已核验排程给定的绝对端点做严格改善时，新的严格边仍与零时刻锚点相连。前缀若固定末批时刻，先选择达到此前缀最大值的实际工序，再将该工序时刻设为已证端点，其他工序约束为至多此时刻。此时可以将全部目标端点和前缀端点一并纳入 `g`，再应用 `2δ < g`。原始常数与模型实际刻度分别记录为 `sourceTimeQuantumUs` 和 `modelTimeQuantumUs`。若端点使新 `g` 过小，应使用更细时基或单独推出端点等价。该论证直接适用于固定截止时刻的可行性检验，连续最早时刻和单次格点最优值仍须依据实际端点检验。

证明结果另记 `timeAnchorQuantumUs`，把绝对分支时刻及实际比较的末端目标阈值一并纳入源常数公约数。相同队列的互补叶保留共同网格。若该值无法由实际格长整除或不足以覆盖 `2δ < g`，这次试验仍可按其实际网格复现；应为全业务域证据另选合适的共同刻度，并审核所有严格边的端点。

末次生产占用结束只需比较末批时刻，以及放行后必经工艺总长不足两小时的 BAKE 道次的放行加冷却。CP 加工结束总由本 Lot 的完工时刻覆盖。同一炉批至少一条成员流程的尾部达到两小时，亦能覆盖该炉批的冷却结束。模型保守保留每个短尾成员的相同炉批端点，适用于炉批可变、同质炉腔或按开炉时刻重组三种表达。此化简保持完整业务评分。

## 本地复验

在仓库根目录运行以下脚本。脚本读取本地冻结 JSON 和生产代码，输出聚合日历计数及时间常数公约数。

```powershell
$env:XMC_DOMAIN_FROZEN = 'E:\xmc\output\experiments\20261202_lot_delivery\frozen_baseline'
@'
from collections import Counter
from pathlib import Path
import json
from math import gcd
import os
import sys

sys.path.insert(0, 'backend')
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import DAY, HOUR, MIN, initialize_resources, parse_date, place_plans

root = Path(os.environ['XMC_DOMAIN_FROZEN'])
for case in ('nine', 'thirteen', 'wip', 'five', 'single', 'allcp'):
    raw = json.loads((root / (case + '.json')).read_text(encoding='utf-8-sig'))['input']
    data = normalize_platforms(raw)
    data['wip'] = resolve_wip(data)
    ctx = dict(data=data, start=parse_date(data['meta']['start']), wip=data['wip'],
               machineMap={}, machines=[], eqpByType={}, chambers=[], pmRecords=[], borrows=[])
    initialize_resources(ctx)
    issues = place_plans(ctx)
    dates = [parse_date(row[4]) for row in data['lots']]
    for field, keys in [('pm', ('early', 'over', 'start')), ('borrow', ('date', 'start')),
                        ('wip', ('start', 'end', 'pureStart', 'pureEnd')), ('downtime', ('start', 'end'))]:
        dates.extend(parse_date(row[key]) for row in data.get(field, ()) for key in keys if row.get(key))
    dates.extend(row[key] for field in ('pmRecords', 'borrows') for row in ctx[field]
                 for key in ('start', 'end') if key in row)
    spans = [data['meta']['days'] * DAY, HOUR, MIN]
    spans += [op[2] * MIN for route in data['flows'].values() for op in route if op[0].startswith('CP')]
    spans += [value * MIN for value in data.get('cardSetupMinutes', {}).values()]
    spans += [row['hours'] * HOUR for field in ('pm', 'borrow') for row in data[field]]
    spans += [row['timePerWafer'] * MIN for row in data['wip'] if isinstance(row.get('timePerWafer'), (int, float))]
    spans.extend(date - ctx['start'] for date in dates)
    print(case, len(ctx['pmRecords']), dict(Counter(row['status'] for row in ctx['borrows'])),
          len(issues), gcd(*(round(value * 1000) for value in spans)) / 1000)
'@ | python -
```
