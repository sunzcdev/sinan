#!/usr/bin/env python3
"""golden_test.py — decision-mcp 46 例回归金标集执行器。

用法（在仓库目录下）:
    .venv/bin/python golden_test.py                      # 全跑（含真后端）
    .venv/bin/python golden_test.py --layer stub,negative # 只跑不打后端的层
    .venv/bin/python golden_test.py --backend dots        # 全跑在 dots 后端上（锁死 fallback 链）
    .venv/bin/python golden_test.py --backend jev         # 全跑在 jev 后端上（锁死 fallback 链）
    .venv/bin/python golden_test.py --id G11,G14          # 只跑指定用例

四层（见 golden_cases.json._layers）：
  stub     桩 Jev 原始 noul → 真 _features（含 boost/抑制）→ 硬规则
  live     真 Jev
  degraded 桩后端抛 BackendUnavailable → 降级路径
  negative 反例（不得误触发）

期望值写意图；harness 报 ❌ 时先判是代码错还是期望错。
"""
import argparse
import json
import os
import sys
import time
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
CASES = os.path.join(HERE, "golden_cases.json")

spec = importlib.util.spec_from_file_location("srv", os.path.join(HERE, "server.py"))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

# 测试不得污染生产决策日志
srv.DECISION_LOG_DIR = os.path.join(HERE, ".golden-log")

FEATURE_KEYS = ["needs_gpu", "sensitive_data", "urgent", "hardware_bound",
                "cost_sensitive", "risk_sensitive", "needs_domestic"]

_real_backend = srv._call_backend


def _fake_backend_factory(case):
    """桩后端：noul 问题回 case.jev_raw（缺省 0.05）；choice 问题回 case.choice。
    签名与 _call_backend(name, state, questions, timeout) 一致，桩住哪一层后端都一样回。"""
    raw = case.get("jev_raw", {})
    choice = case.get("choice")

    def fake(name, state, questions, timeout=None):
        answers = {}
        for key, q in questions.items():
            if q.get("type") == "noul":
                answers[key] = {"noul": float(raw.get(key, 0.05))}
            elif q.get("type") == "choice":
                if choice is None:
                    raise AssertionError(f"{case['id']}: 需要 choice 但用例未给")
                # 构造概率分布：选中的 choice 得到 confidence，其余均分剩余
                opts = [q["criteria"] for q in questions.values() if q.get("type") == "choice"]
                # 更简单：从 questions 里拿到所有 choice 的 criteria names
                all_choices = list(q.get("criteria", {}).keys())
                if not all_choices and "options" in case:
                    all_choices = [opt["name"] for opt in case["options"]]
                probs = {}
                remaining = 1.0 - float(choice["confidence"])
                if len(all_choices) > 1:
                    other_share = remaining / (len(all_choices) - 1)
                    for c in all_choices:
                        probs[c] = float(choice["confidence"]) if c == choice["name"] else other_share
                else:
                    probs[choice["name"]] = 1.0
                answers[key] = {"choice": choice["name"],
                                "confidence": float(choice["confidence"]),
                                "probabilities": probs}
            else:
                answers[key] = {"noul": 0.05}
        return {"answers": answers, "__backend__": name}
    return fake


def _call(tool, task, options=None, mode=None):
    fn = getattr(srv, tool)
    if tool == "custom_decide":
        kwargs = {"options": options or []}
        if mode:
            kwargs["mode"] = mode
        return json.loads(fn(task, **kwargs))
    return json.loads(fn(task))


def _check(case, got):
    """返回 (ok, 明细列表)。got = 工具返回的 dict。"""
    exp = case["expect"]
    det = []

    # 期望报错的用例
    if "error" in exp:
        got_err = got.get("error")
        det.append(("error", got_err, exp["error"], exp["error"] in got_err if got_err else False))
        ok = all(d[3] for d in det) if det else False
        return ok, det

    if "degraded" in exp:
        d = bool(got.get("degraded"))
        det.append(("degraded", d, exp["degraded"], d == exp["degraded"]))
    # live 用例不得走降级路径（否则验的不是端到端）
    if case.get("layer") == "live":
        d = bool(got.get("degraded"))
        det.append(("degraded=False", d, False, d is False))

    node = (got.get("node") or {}).get("name")
    nconf = (got.get("node") or {}).get("confidence") or 0
    agent = (got.get("agent") or {}).get("name")
    aconf = (got.get("agent") or {}).get("confidence") or 0

    if "node" in exp:
        det.append(("node", node, exp["node"], node == exp["node"]))
    if "node_not" in exp:
        det.append((f"node≠{exp['node_not']}", node, f"≠{exp['node_not']}",
                    node != exp["node_not"]))
    if "agent" in exp:
        det.append(("agent", agent, exp["agent"], agent == exp["agent"]))
    # conf_min 归属：agent 用例看 agent，node 用例看 node（别让两路互相污染）
    if "conf_min" in exp:
        if "agent" in exp and "node" not in exp:
            det.append(("agent.conf≥", round(aconf, 3), exp["conf_min"], aconf >= exp["conf_min"]))
        elif "choice" in exp:
            # custom_decide (general + tech) - confidence at top level
            cconf = got.get("confidence") or 0
            det.append(("choice.conf≥", round(cconf, 3), exp["conf_min"], cconf >= exp["conf_min"]))
        else:
            det.append(("node.conf≥", round(nconf, 3), exp["conf_min"], nconf >= exp["conf_min"]))

    # decide 的顶层 action
    if "action" in exp:
        det.append(("action", got.get("action"), exp["action"], got.get("action") == exp["action"]))

    # custom_decide (general + tech)
    if "choice" in exp:
        det.append(("choice", got.get("choice"), exp["choice"], got.get("choice") == exp["choice"]))
    if "conf_min" in exp and "choice" in exp:
        # custom_decide 返回顶层 confidence
        cconf = got.get("confidence") or 0
        det.append(("choice.conf≥", round(cconf, 3), exp["conf_min"], cconf >= exp["conf_min"]))
    if "rejected_reasons" in exp:
        # tech 模式专用：检查 rejected_reasons 存在且包含落选项
        rr = got.get("rejected_reasons") or {}
        det.append(("rejected_reasons存在", bool(rr), True, bool(rr)))

    # choose_approach
    if "task_type" in exp:
        det.append(("task_type", got.get("task_type"), exp["task_type"],
                    got.get("task_type") == exp["task_type"]))
    if "approach_in" in exp:
        ap = got.get("approach")
        det.append(("approach∈", ap, exp["approach_in"], ap in exp["approach_in"]))
    if "approach" in exp:
        det.append(("approach", got.get("approach"), exp["approach"],
                    got.get("approach") == exp["approach"]))

    ok = all(d[3] for d in det) if det else False
    return ok, det


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--layer", default="", help="逗号分隔，只跑这些层")
    ap.add_argument("--id", default="", help="逗号分隔，只跑这些 id")
    ap.add_argument("--backend", default="", help="锁死 fallback 链只跑指定后端（如 jev / dots），默认走 backends.yaml 的链")
    ap.add_argument("--report", default="", help="报告输出路径")
    args = ap.parse_args()

    if args.backend:
        # 锁死 fallback 链：只测指定后端，不 fallback、不兜底
        os.environ["SINAN_FORCE_BACKENDS"] = args.backend
        print(f"后端锁定：{args.backend}（SINAN_FORCE_BACKENDS）\n")

    with open(CASES, encoding="utf-8") as f:
        spec_json = json.load(f)
    cases = spec_json["cases"]
    if args.layer:
        want = set(args.layer.split(","))
        cases = [c for c in cases if c["layer"] in want]
    if args.id:
        want = set(args.id.split(","))
        cases = [c for c in cases if c["id"] in want]

    print(f"金标集：{len(cases)} 例\n" + "=" * 78)
    results, npass = [], 0
    for c in cases:
        t0 = time.time()
        layer = c["layer"]
        # 推断 custom_decide 的 mode：用例显式 mode 优先；否则 options 里有 risks 则为 tech
        mode = c.get("mode")
        if mode is None and c.get("tool") == "custom_decide" and c.get("options"):
            if any("risks" in opt for opt in c["options"]):
                mode = "tech"
        try:
            if layer in ("stub", "negative") and "jev_raw" in c:
                srv._call_backend = _fake_backend_factory(c)
                got = _call(c["tool"], c["task"], c.get("options"), mode)
            elif layer == "degraded":
                def _raise(*a, **k):
                    raise srv.BackendUnavailable("golden-test 注入故障")
                srv._call_backend = _raise
                got = _call(c["tool"], c["task"], c.get("options"), mode)
            else:  # live
                srv._call_backend = _real_backend
                got = _call(c["tool"], c["task"], c.get("options"), mode)
            srv._call_backend = _real_backend
            ok, det = _check(c, got)
            err = None
        except Exception as e:
            # 期望报错的用例
            if "error" in c.get("expect", {}):
                got = {"error": f"{type(e).__name__}: {e}"}
                ok, det = _check(c, got)
                err = None
            else:
                ok, det, err = False, [], f"{type(e).__name__}: {e}"
        dt = round(time.time() - t0, 1)
        npass += ok
        mark = "✅" if ok else "❌"
        print(f"{mark} {c['id']} [{layer:8s}] {c['task'][:26]:26s} ({dt}s)")
        if not ok:
            print(f"     why: {c['why']}")
            for name, got_v, exp_v, good in det:
                if not good:
                    print(f"     ✗ {name}: got={got_v!r} expect={exp_v!r}")
            if err:
                print(f"     EXC: {err}")
        results.append({"id": c["id"], "layer": layer, "task": c["task"], "ok": ok,
                        "secs": dt, "expect": c["expect"],
                        "got": {k: got.get(k) for k in ("node", "agent", "action",
                                                        "task_type", "approach",
                                                        "confidence", "degraded")} if err is None else None,
                        "error": err})

    print("=" * 78)
    tl = {}
    for r in results:
        a, b = tl.get(r["layer"], (0, 0))
        tl[r["layer"]] = (a + (1 if r["ok"] else 0), b + 1)
    for lay, (a, b) in tl.items():
        print(f"  {lay:9s} {a}/{b}")
    print(f"  总计      {npass}/{len(results)}   ({round(100*npass/max(len(results),1),1)}%)")

    out = args.report or os.path.join(HERE, f"golden-report-{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"_cases": len(results), "_pass": npass, "results": results},
                  f, ensure_ascii=False, indent=2)
    print(f"报告: {out}")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
