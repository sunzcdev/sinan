# Sinan（司南）——决策路由器

选型裁决器：调用方自带选项，服务在选项里按 `tech` / `edu` / `general`
三种模式出带置信度和否决理由的裁决。只给建议，不执行。

后端可配置（见 `backends.yaml`）：后端只认一套统一契约——System One 协议
（`POST /v1/systemone`，body `{model, state, questions}`），或生成式 chat 兜底。
默认后端是 Jev（TypeSafe 商业接口，需自己申请 key）；本地开源后端
decider-4b 可作 fallback，中文对照实测未达到默认后端标准，见 `backends.yaml` 注释。

## 快速上手

```bash
git clone <本仓地址> sinan
cd sinan
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 配默认后端 key（推荐环境变量；不要把 key 写进 backends.yaml）
export TYPESAFE_API_KEY=...

# 起服务（默认只绑 127.0.0.1:3120）
.venv/bin/python server.py

# 健康检查（另开终端）
python3 decision-client.py health

# 来一次裁决
python3 decision-client.py custom '{"question": "用哪个向量库？", "mode": "tech", "options": [{"name": "Chroma", "criteria": "本地嵌入、小数据量", "risks": "量大了扛不住"}, {"name": "Qdrant", "criteria": "生产级、过滤、水平扩展", "risks": "要多运维一个服务"}]}'
```

换默认后端、改 fallback 链、加新后端：只改 `backends.yaml`，不改代码，改完重启服务。

## MCP 工具

| 工具 | 状态 | 说明 |
|---|---|---|
| `custom_decide(question, options, context?, thresholds?, mode?)` | 主业 | 在给定选项里裁决，带置信度、action（auto/review/escalate）与否决理由 |
| `decision_health()` | 在用 | 服务自检：各后端 key 在位 + backend_ping；ok 只认默认后端 |
| `decide` / `route_agent` / `place_node` / `choose_approach` | 已冻结 | 代码保留可调，结论只当参考，默认按 escalate 处理，不可作执行依据 |

置信度门控：general 模式 ≥0.9 auto / 0.7–0.9 review / <0.7 escalate；
tech / edu 模式 ≥0.85 auto / 0.55–0.85 review / <0.55 escalate，且头两名概率差 <0.15 强制 review。

## 测试

```bash
# 不打后端：stub + negative + degraded 三层（27 例）
.venv/bin/python golden_test.py --layer stub,negative,degraded
# 后端切换测试：配错 / 后端挂了 / key 缺失都不炸服务（9 例；dots 兜底未部署时 3 例跳过）
.venv/bin/python backend_switch_test.py
# 全跑（含真后端 live 层）需要默认后端 key 在位：
.venv/bin/python golden_test.py
```

## 部署

见 [DEPLOYMENT.md](DEPLOYMENT.md)；接入说明见 [MCP-README.md](MCP-README.md)；
定位见 [POSITIONING.md](POSITIONING.md)。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
