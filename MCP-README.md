# Sinan MCP 接入文档

**现行定位（正本 POSITIONING.md）：「选型裁决器」——只做 `custom_decide` 一件事**，
在调用方给定的选项里按 tech / edu / general 三模式出带置信度和否决理由的裁决。
原「任务路由器」定位（route_agent / place_node / decide / choose_approach）已退役：
代码保留可调，结论只当参考、默认按 escalate 处理，且不再维护名册与节点状态。

## 服务地址

- 本机：`http://127.0.0.1:3120/mcp`
- 远程部署时把 `DECISION_MCP_URL` 环境变量指到实际地址；不要把服务绑到公网。
- systemd 服务：`decision-mcp.service`（user，linger 已开，开机自启）
- 代码：`server.py`；名册：`agents.yaml` / `nodes.yaml` / `task_features.yaml` / `approaches.yaml`（工具梯子）
- 后端：默认 Jev（key 运行时从环境变量读，绝不进日志）；见 `backends.yaml`
- 节点实时状态：已退役；`node-status.json` 不再同步，health 里的 frozen 提示忽略即可

## 接入（MCP 客户端）

```yaml
mcp_servers:
  decision:
    url: http://127.0.0.1:3120/mcp
    timeout: 60
    enabled: true
```

注意：经过代理的机器如设了 `http_proxy`，须把服务地址加进 `NO_PROXY`。

## 标准客户端（推荐，防握手踩坑）

`decision-client.py`（stdlib only，到处能跑）：

```bash
python3 decision-client.py custom '{"question": "引擎选哪个", "mode": "tech", "options": [{"name": "方案A", "criteria": "...", "risks": "..."}, {"name": "方案B", "criteria": "...", "risks": "..."}]}'
python3 decision-client.py health
# decide / route_agent / place_node / choose_approach 已冻结，命令保留但结论只当参考
```

握手（initialize → Mcp-Session-Id → SSE 解析 → session 过期重建）全包在里面，
调用方只管传任务描述。**不要自己手写裸 curl 调**——之前有人没走标准握手，误判服务"没响应"。

注意两点：
- 经过代理的机器如果设了 `http_proxy`，必须把服务地址加进 `NO_PROXY`。
- 返回里出现 `"degraded": true`，说明后端不可用、已降级，按 `action: escalate` 处理
  （升级给 LLM/人），不要当正常结论用。

## 工具

| 工具 | 状态 | 输入 | 输出 |
|---|---|---|---|
| `custom_decide(question, options, context?, thresholds?, mode?)` | **主业** | 决策问题 + 自带选项 `[{name, criteria, risks?}]` + mode（tech/edu/general） | 从给定选项里选 + 置信度 + action + rejected_reasons（tech/edu） |
| `decision_health()` | 在用 | 无 | key/名册/后端连通性（node_status 已退役，只作参考） |
| `decide` / `route_agent` / `place_node` / `choose_approach` | **冻结（定位外）** | 任务描述 | 代码保留可调；结论只当参考，默认按 escalate 处理，不许当定论 |

## 能力边界（先看这个，别问错地方）

- 这是**选型裁决器**：调用方自带选项和 criteria，它负责在选项里裁。
  **技术选型、方案二选一、教育决策正是主业**（tech/edu 模式）；它不替你生成选项，
  选项质量（尤其 criteria 和 risks 写没写清）决定裁决质量。
- 派给谁、放哪跑不在定位内：路由三件套已冻结，名册与节点状态不再维护，结论不可信。
- 它只给建议，不执行。`action: auto` 也不代表它替你干了，执行还是调用方自己来。
- 后端挂了会降级（`degraded: true`；custom_decide 无关键词兜底，直接 escalate），必须按 escalate 处理。

## escalate 处理规范

收到 `action: escalate` 时，按这个顺序处理：

1. **先自查**：看 `degraded` 是不是 true（后端故障降级）→ 看 confidence 差多少 → 看 probabilities 里有没有接近的备选。
2. **能自己定的自己定**：degraded 降级时，关键词直判的结果可作参考，结合你自己的判断做决定，不用每个都问用户。
3. **再问用户**：只有自查后仍拿不准、或涉及花钱/删数据/不可逆操作时，才升级给用户。问的时候带上路由器的输出（选项、置信度、为什么拿不准），别只扔一句"路由器让我问你"。

## 常见误调用排查

| 现象 | 原因 | 解法 |
|---|---|---|
| 连上但调工具没响应/超时 | 没走标准 MCP 握手（缺 initialize 或 Mcp-Session-Id） | 用 `decision-client.py`，别手写裸 curl |
| session 过期报 400/404 | Mcp-Session-Id 失效 | 标准客户端会自动重建；手写的自己重走 initialize |
| 远程机器连不上服务地址 | http_proxy 劫持了内网流量 | 把服务地址加进 `NO_PROXY` |
| 返回 `degraded: true` | 后端 key 失效或网络不通 | 按 escalate 处理；查 `decision_health()` 的 backend_ping |
| 置信度长期偏低 | 名册 criteria 过时 | 更新名册 criteria，双周复盘会回写 |

## 置信度门控

- general 模式：≥0.9 auto / 0.7–0.9 review / <0.7 escalate
- tech / edu 模式：≥0.85 auto / 0.55–0.85 review / <0.55 escalate；且头两名概率差 <0.15 强制 review

## 运维

- 维护面只有 custom_decide 一条线：模式阈值在 `task_features.yaml`（tech_thresholds / edu_thresholds），改完重启服务
- 名册（agents/nodes/approaches.yaml）已随路由冻结，**不再 review、不再同步**；node-status 同步已退役
