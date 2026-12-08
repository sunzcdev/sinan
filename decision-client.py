#!/usr/bin/env python3
"""Decision MCP 标准客户端（只用 stdlib，到处能跑）。

把 MCP 握手包起来，调用方不用管 initialize / Mcp-Session-Id / SSE 解析。
之前有人因为没走标准握手误判服务"没响应"，这个脚本就是防重蹈的。

用法：
    python3 decision-client.py decide "学生数学作业有道应用题不会"
    python3 decision-client.py route_agent "部署 nginx 证书"
    python3 decision-client.py place_node "编译固件"
    python3 decision-client.py choose_approach "查 serve 鉴权实现"
    python3 decision-client.py health
    python3 decision-client.py custom '{"question": "今晚吃啥", "options": [{"name": "火锅", "criteria": "热闹，人多"}, {"name": "面条", "criteria": "快，一个人"}]}'

注意：
- 经过代理的机器如果设了 http_proxy，必须把服务地址加进 NO_PROXY，
  否则请求会被代理吃掉。
- 返回里出现 "degraded": true，说明 后端不可用、已降级为关键词直判，
  调用方应按 action=escalate 处理（升级给 LLM/人），不要当正常结论用。
"""
import json
import os
import sys
import urllib.request
import urllib.error

MCP_URL = os.environ.get("DECISION_MCP_URL", "http://127.0.0.1:3120/mcp")  # 默认本机；只绑 127.0.0.1，不出公网


class DecisionClient:
    def __init__(self, url=MCP_URL, timeout=60):
        self.url = url
        self.timeout = timeout
        self.sid = None

    def _post(self, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.url, data=data,
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        if self.sid:
            req.add_header("Mcp-Session-Id", self.sid)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                if not self.sid:
                    self.sid = r.headers.get("Mcp-Session-Id")
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (400, 404) and self.sid:
                self.sid = None  # session 失效，下次调用重建
            raise
        for line in body.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise RuntimeError("MCP 返回不是 SSE: " + body[:200])

    def _init(self):
        self.sid = None
        self._post({"jsonrpc": "2.0", "id": "init", "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "decision-client", "version": "1.0"}}})
        if not self.sid:
            raise RuntimeError("initialize 没返回 Mcp-Session-Id，服务可能没按标准 MCP 流程响应")
        try:  # initialized 通知，无响应是正常的
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass

    def call(self, tool, arguments):
        if not self.sid:
            self._init()
        try:
            res = self._post({"jsonrpc": "2.0", "id": "call", "method": "tools/call",
                              "params": {"name": tool, "arguments": arguments}})
        except urllib.error.HTTPError:
            self._init()  # 重建 session 再试一次
            res = self._post({"jsonrpc": "2.0", "id": "call2", "method": "tools/call",
                              "params": {"name": tool, "arguments": arguments}})
        if "error" in res:
            raise RuntimeError("MCP 错误: %s" % json.dumps(res["error"], ensure_ascii=False))
        texts = [c.get("text", "") for c in res.get("result", {}).get("content", [])]
        return json.loads("".join(texts)) if texts else res.get("result")

    # 快捷方法
    def decide(self, task): return self.call("decide", {"task": task})
    def route_agent(self, task): return self.call("route_agent", {"task": task})
    def place_node(self, task): return self.call("place_node", {"task": task})
    def choose_approach(self, task): return self.call("choose_approach", {"task": task})
    def health(self): return self.call("decision_health", {})
    def custom_decide(self, question, options, context="", thresholds=None, mode=None):
        """自定义决策口：自带选项+ criteria，适配其他"选哪个"类决策。
        options: [{"name": ..., "criteria": ..., "risks"(tech模式必填): ...}]。
        mode: "general"(默认) / "tech"(技术选型：risks必填，输出rejected_reasons)。"""
        args = {"question": question, "options": options}
        if context: args["context"] = context
        if thresholds: args["thresholds"] = thresholds
        if mode: args["mode"] = mode
        return self.call("custom_decide", args)


def main(argv):
    if len(argv) < 2 or argv[1] not in (
            "decide", "route_agent", "place_node", "choose_approach", "health", "custom"):
        print(__doc__.split("注意：")[0])
        return 2
    tool = argv[1]
    try:
        if tool == "health":
            out = DecisionClient().health()
        elif tool == "custom":
            spec = json.loads(" ".join(argv[2:]))
            out = DecisionClient().custom_decide(
                spec["question"], spec["options"],
                spec.get("context", ""), spec.get("thresholds"),
                spec.get("mode"))
        else:
            out = DecisionClient().call(tool, {"task": " ".join(argv[2:])})
    except Exception as e:
        print("调用失败: %s" % e, file=sys.stderr)
        print("排查：1) 服务在不在（decision_health）；2) 有没有走标准握手（本脚本已包好）；"
              "3) http_proxy 有没有把 127.0.0.1 加进 NO_PROXY。", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if isinstance(out, dict) and out.get("degraded"):
        print("\n[降级] 后端不可用：%s，请按 escalate 处理。"
              % out.get("degraded_reason"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
