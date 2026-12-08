# Sinan 定位

## 一句话定位

**Sinan 是「选型裁决器」：只做一件事——`custom_decide`，在调用方给定的选项里，
按 tech / edu / general 三种模式出带置信度和否决理由的裁决。**

原定位「任务路由器」（派给谁、放哪跑、用哪级工具）正式退役。

## 依据

真实用量说明：交互式真实决策里，custom_decide 三模式是主力，
路由三件套（decide / route_agent / place_node / choose_approach）合计只占个位数百分比，
且节点状态与名册的维护节奏实际执行不了——停摆数周无人察觉。
定调：没用的、用得少的可以不做考虑。

定位方案本身走了路由器 tech 模式：三方案里「收敛为选型裁决器」以 0.97 置信度胜出，
action=auto。问卷与裁决原文是内部记录，不进本仓。

## 现行规则

### 主业：custom_decide 三模式
- **tech**（主业）：技术选型。options 必须带 `risks`；阈值 auto 0.85 / review 0.55，头两名概率差 <0.15 强制 review；输出含 rejected_reasons。
- **edu**：教育决策。阈值同 tech；选项要站在学生视角写 criteria。
- **general**：通用选择题。阈值 auto 0.9 / review 0.7。
- 三模式共用同一工具、同一套门控，维护面就这一个工具。

### 冻结：路由三件套
- `decide` / `route_agent` / `place_node` / `choose_approach` 代码保留、仍可调用，但**定位外**：
  - 结论只当参考，默认按 escalate 处理，不许当定论执行；
  - **摘除全部维护义务**：agents.yaml / nodes.yaml / task_features.yaml / approaches.yaml 不再周审；node-status 同步不再恢复。golden 回归集随仓保留（golden_test.py），供验证代码用；路由结论本身已冻结、只当参考。
- 冻结写进 MCP-README，防后人误以为路由结论仍可信。

### decision_health（服务自检，非决策面）
- 定位：服务本体自检（进程、后端连通、配置在位），不属于三模式、也不属于路由三件套，保留不冻结。
- 但它的名册类检查（agents/nodes/task_features/approaches.yaml）在路由冻结后只作**参考信息**：
  名册不再维护，报 ok 不代表路由面有效。实现侧按此整改（名册项统一报 `frozen: true`＋info 条数、不参与 ok 判定）。

## 不动的东西
- 服务本体（systemd、后端、降级链、决策日志）保持现状。
- escalate 处理规范不变：先自查 degraded 与概率分布，能自己定的自己定，拿不准才问用户，问时带路由器输出。

## 将来什么情况下重开定位讨论
- 某个冻结工具 30 天交互调用涨到与 edu 相当（≥15 次/月），或三模式之外出现新的高频决策形态（如批量裁决产品化）时，再议。其余时间不重开。
