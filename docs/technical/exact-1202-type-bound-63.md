# 全 CP 在制满交付时至少需要 63 次月内换线

在 449 个应排批次、10,381 片全部月内完工的前提下，任何至多换线 62 次的排程，都比 A 型、C 型机台能够提供的工时至少多用 6.02 个加权小时。由此得到月内换线至少 63 次的全局下界。27 个固定在制批次已从应排量剔除，其月初占用和已装配方、针卡仍纳入计算。满交付时所有计分生产工序均在月内，两种换线次数相等。

## 机时上界

A、B、C 型机台各 9 台，9 月每种机型有 6,480 机时。27 台在月初均有一条已知配方和针卡的固定在制。9 月内须完成的 CP 保养在每种机型各占 15 小时。119 条日期借机均被原生产日历接受。只计 9 月 1 至 29 日的借机，即使遇到两片宽限，按该输入最长每片 40 分钟推算，预约也均在 10 月 1 日前结束。保养、借机与固定在制在同台机器上互斥。 [冻结基准](exact-1202-baseline.json)

| 机型 | 原始机时 | 月初在制 | 月内保养 | 1 至 29 日借机 | 剩余机时上界 | 证书采用上界 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 6,480 | 34 | 15 | 528 | 5,903 | 5,903 |
| C | 6,480 | 29.975 | 15 | 473.5 | 5,961.525 | 5,962 |

证明给 A 型机时权重 1、C 型权重 0.35、B 型权重 0。将 C 型可用机时向上取整后，全月可用加权机时至多为 5,903 + 0.35 × 5,962 = **7,989.70 小时**。

## 每种配方所需的最低机时

每种配方可以选在哪些机型工作。只要有一台该型机在月初已经挂有该配方，计算便允许该配方免费使用此机型。对于其余机型，生产中第一次使用该配方至少发生一次换线，同时至少耗费 120 分钟配方准备。若假设整月至多换线 62 次，所有配方合计最多可增加 62 个这样的“配方、机型”组合。同型多台、重复换回和额外换卡造成的次数均可由实际生产承担，计算对它们给出零额外次数，因而覆盖实际排程。

对每个选用机型的方案，把配方下的每份加工负载安排到合格机型中权重最低的一类。相同配方的加工负载按只可用 A、可用 A 或 C、可用 B 或 C 三类分别汇总，保留全部应排批次的纯加工分钟。

31 个配方按能否共用针卡连接成 23 个分量。所有月初在制的针卡都属于其当时的配方。若某机型从未挂有一个分量里的任何配方，在该机型上第一次加工该分量的配方，至少还须装一次该分量的卡，耗费 120 分钟。这项准备和换配方工时相加；同时发生时生产评分仍计一次换线。计算对整个机型、整个分量仅收取一次装卡工时。 [原生产准备及计数规则](../../backend/changeovers.py)

按共享针卡分量枚举机型方案，再用整数动态规划逐项合并。在不超过 62 个新组合的全部方案中，至少需要 **7,995.72 加权小时**，超过容量上界 6.02 小时。这个结论容许自由选择具体机台、工序时刻、批组成和可动日历。后续证明仍须收紧换线上下界。 [证书数据及输入摘要](exact-1202-type-bound-63.json)

## 独立复算

以下 Python 仅使用标准库，在仓库根目录运行。证书提供 31 个配方的初装机型、加工分钟和针卡分量。程序把权重放大 100 倍，使用整数分钟处理全部运算。

```python
import json
from itertools import product
from pathlib import Path

cert = json.loads(Path("docs/technical/exact-1202-type-bound-63.json").read_bytes())
price = cert["resourceWeights"]
types = tuple(price)
budget = cert["maximumNewRecipeTypesTested"]

def alternatives(recipe):
    initial = set(recipe["initialTypes"])
    for flags in product((False, True), repeat=len(types)):
        chosen = {t for t, flag in zip(types, flags) if flag}
        if not initial <= chosen:
            continue
        paid = chosen - initial
        cost = cert["recipeSetupMinutes"] * sum(price[t] for t in paid)
        for permitted, minutes in recipe["processingMinutes"].items():
            eligible = chosen.intersection(permitted)
            if minutes and not eligible:
                break
            if minutes:
                cost += minutes * min(price[t] for t in eligible)
        else:
            yield len(paid), cost, paid

best = {0: 0}
for group in cert["cardComponents"]:
    initial = set().union(*(set(r["initialTypes"]) for r in group))
    entry_cost = {}
    for choice in product(*(alternatives(r) for r in group)):
        count = sum(n for n, _, _ in choice)
        mounts = set().union(*(added for _, _, added in choice)) - initial
        cost = sum(value for _, value, _ in choice)
        cost += cert["cardSetupMinutes"] * sum(price[t] for t in mounts)
        entry_cost[count] = min(entry_cost.get(count, cost), cost)
    updated = {}
    for used, before in best.items():
        for added, extra in entry_cost.items():
            total = used + added
            if total <= budget:
                updated[total] = min(updated.get(total, before + extra), before + extra)
    best = updated

capacity = sum(price[t] * h * 60 for t, h in cert["adequateCapacityHours"].items())
required = min(best.values())
assert required == cert["minimumWeightedMinutes"] == 47_974_320
assert capacity == cert["maximumWeightedMinutes"] == 47_938_200
assert required > capacity
print((required - capacity) / 6000)
```
