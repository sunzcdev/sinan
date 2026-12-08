# custom_decide 定稿 spec（2026-10-13，已 review）

## 目标
通用决策入口：除了 decide/route_agent/place_node/choose_approach 之外的"选哪个"决策，走这个工具。

## 工具名
`custom_decide`

## 输入
- `question`：决策问题（必填）
- `options`：`[{name, criteria}, ...]`（必填），tech 模式额外要求 `risks` 必填
- `context`：可选，补充上下文
- `thresholds`：可选，`{auto, review}`
- `mode`：可选，`"general"`（默认，零改动）或 `"tech"`（技术选型专用）

## 校验（通用 + tech 叠加）
- 至少 2 个选项，否则报错
- 每个选项必须有非空 criteria，否则报错
- **tech 模式**：每个选项必须有非空 `risks`（落选理由由调用方写入），缺即报错
- 超过 8 个选项：`warnings.warn(...)` 输出到 stderr（不报错）
- `thresholds` 传了就必须完整提供 `auto` 和 `review`，缺键报错，不做深度合并
- `thresholds` 没传：general 用 `task_features.yaml` 默认 0.9/0.7；tech 用 `tech_thresholds` 默认 0.85/0.55

## Jev state 构造
`context` 拼入 Jev state：`决策问题: {question}\n{context or ''}`

## 正常输出（通用）
`question`、`choice`、`confidence`、`probabilities`、`action`、`action_meaning`

## 正常输出（tech 模式额外字段）
`rejected_reasons`：`{落选选项名: 其 risks 文本}` —— 服务端从落选项的 `risks` 直接构造，Jev 只负责 `choice`

## 阈值门控（tech 模式额外二级门控）
- auto: confidence ≥ 0.85
- review: 0.55 ≤ confidence < 0.85
- **min_lead 门控**：头两名概率差 < 0.15 → 强制 review（把 confidence 压到 review 下沿 - 0.01）

## Jev 故障降级（两模式一致）
- `choice: null`、`action: escalate`、`degraded: true`、`degraded_reason`
- 自定义选项**不做**关键词 fallback（与四个旧工具不同）

## 结构要求
- general：抽 `_choice_decide(question, options, thresholds, context)` 私有函数，供四个旧工具和新工具复用
- tech：独立 `_tech_decide(question, options, thresholds, context)`，不复用通用路径
- 旧工具抽公共函数后跑回归，确保行为不变

## 测试要求（本地跑通再动 systemd）
1. 正常决策：输出结构完整（tech 模式含 `rejected_reasons`）
2. 低置信度：action 应为 escalate / review
3. 校验失败：选项不足/缺 criteria/缺 threshold 键/tech 缺 risks，各报错
4. min_lead 门控：概率差 < 0.15 强制 review
5. Jev 故障：临时改无效 JEV_URL，确认 degraded:true + escalate + choice:null，恢复后重启验证

## 执行顺序
基于最新 `server.py`（含 place_node 硬规则）开发 → 本地 4 类测试 → 动 systemd → 协调员 验收
