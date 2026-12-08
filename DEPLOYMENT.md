# Sinan 部署说明

> 本文件是“新机器从零搭起来”的步骤，不是现状描述。凭据只写落点、不写值。

## 一、服务简介

- 服务名：decision-mcp（与 SERVICE.yaml 的 name 一致）
- 一句话：「选型裁决器」——决策路由器（后端可配置，默认 jev），主业只做 custom_decide
- 跑法：systemd-user
- 端口：3120（默认只绑 127.0.0.1，不出公网）
- 部署说明：见 README.md

## 二、部署前置

- 后端见 backends.yaml（默认 jev，System One 协议；兜底 dots 经本机生成式服务；decider-local 见 systemd/decider-4b.service）
- 依赖软件：Python 3.12；见 requirements.txt（fastmcp、mcp、httpx、pydantic、uvicorn、pyyaml）
- 端口占用：3120，确认无冲突
- 凭据落点：各后端 key 按 backends.yaml 的 api_key_from 取（默认后端 key 推荐用环境变量 `TYPESAFE_API_KEY`，运行时读，绝不进日志）；凭据不进文档、不经聊天传值
- 数据目录：决策日志写到仓库上一级 `decision-log/`（jsonl，按天轮转，保留 30 天）；agents.yaml／approaches.yaml 等配置在代码目录内

## 三、后端配置

- 配置文件：`backends.yaml`（与 server.py 同目录）。换默认后端、改 fallback 链、加新后端只改这个文件，不改代码；改完重启服务生效。
- 默认后端：`jev`；fallback 链：`[jev, decider-local, dots]`（decider-local 未部署时连不上会立刻跳过，不堵链）。
- 缺 key / 配错 / 后端挂了：该后端标不可用、自动走链上下一个；全挂才走确定性降级（choice=null、action=escalate），服务不炸。
- 阈值：`task_features.yaml` 的分模式阈值不变；某后端想单独覆盖，在 backends.yaml 里给它加 `thresholds: {auto, review}`（可按 general/tech/edu 分模式）。
- 切换测试（不碰生产）：`SINAN_FORCE_BACKENDS=dots .venv/bin/python golden_test.py --layer stub,negative` 与 `.venv/bin/python backend_switch_test.py`，见两脚本头注释。
- decider-4b 服务：unit 文件是示例（`systemd/decider-4b.service`），只写好、不安装、不启用；注意 serve 只走 bf16 权重，GGUF 走直接调用，两者不混用。

## 四、安装步骤（从零）

1. 检出代码到部署目录（示例 `/opt/sinan`，systemd 文件里的路径按实际改）。
2. 新建 venv：`python3.12 -m venv /opt/sinan/.venv`，再装依赖：`/opt/sinan/.venv/bin/pip install -r /opt/sinan/requirements.txt`。
3. 配 key：`export TYPESAFE_API_KEY=...`（或按 backends.yaml 改 api_key_from）。
4. 放 unit 文件：先按实际路径改好 `systemd/decision-mcp.service`，再 `cp systemd/decision-mcp.service ~/.config/systemd/user/decision-mcp.service`，`systemctl --user daemon-reload`。
5. 起服务：`systemctl --user enable --now decision-mcp.service`（linger 已开，开机自启）。
6. 健康检查通过：`bash scripts/healthcheck.sh`（unit active＋:3120 在听＋backend_ping ok，默认后端）。

## 五、起停

- 启动：`systemctl --user start decision-mcp.service`
- 停止：`systemctl --user stop decision-mcp.service`
- 重启：`systemctl --user restart decision-mcp.service`
- 状态：`systemctl --user status decision-mcp.service`

## 六、健康检查

- 检查方式：`scripts/healthcheck.sh`（与 SERVICE.yaml 的 healthcheck 一致）
- 判定：unit active、端口在听、backend_ping ok（默认后端）；各后端状态见 health 输出的 backends 一节
- 失败处理：先看 `journalctl --user -u decision-mcp.service`；backend_ping 若 degraded（后端不可用、已降级），结论只当 escalate 处理

## 七、升级与回滚

- 改前备份：代码＋unit 备份到自己的备份目录，至少留两版
- 改后验证：healthcheck＋一次 custom_decide 调用
- 验证失败：立即回滚到备份版本，不留“先这样跑着”

## 八、常见问题

- backend_ping degraded：后端不可用，已降级；调用方按 action=escalate 处理，不要当正常结论用。
- 默认后端模型在 backends.yaml 里配（模型版本会变，改指现行版本；阈值原按旧版本调，待复核）。
- 经过代理的机器：把服务地址加进 NO_PROXY，否则请求会被代理吃掉。
