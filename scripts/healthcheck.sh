#!/bin/bash
# decision-mcp 健康检查：unit active + 端口在听 + 各后端 backend_ping
# 用法：bash scripts/healthcheck.sh（exit 0 = 正常）
# 环境变量可覆盖（供测试实例用）：DECISION_MCP_PORT（默认 3120）、
# DECISION_MCP_URL（默认 http://127.0.0.1:3120/mcp）、SKIP_UNIT_CHECK=1（测试实例无 unit 时跳过）。
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${DECISION_MCP_PORT:-3120}"
URL="${DECISION_MCP_URL:-http://127.0.0.1:3120/mcp}"
if [ -z "$SKIP_UNIT_CHECK" ]; then
  systemctl --user is-active decision-mcp.service >/dev/null
fi
ss -tln | grep -q ":${PORT} "
OUT=$(DECISION_MCP_URL="$URL" python3 "$ROOT/decision-client.py" health)
echo "$OUT" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True, d; print("backend_ping:", d["checks"].get("backend_ping")); print("backends:", json.dumps(d["checks"].get("backends", {}), ensure_ascii=False))'
echo "decision-mcp OK: unit active, :${PORT} listening, backend_ping ok"
