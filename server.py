#!/usr/bin/env python3
"""decision-mcp — 决策层 MCP 服务

工具:
  custom_decide(question, options, context?, thresholds?, mode?)  主业: 选型裁决器 (tech/edu/general)
  decision_health()   服务自检 (后端连通性 + 配置在位), 非决策面

后端: 可配置（见 backends.yaml）。后端只认一套统一契约：System One 协议
（POST /v1/systemone，body {model, state, questions}，返回 {answers: {...}}），
或生成式 chat 兜底（OpenAI 式 /v1/chat/completions）。server.py 不再认识任何一
家后端的名字，只认识“按名取后端配置、按协议调、按返回裁决”；默认后端与
fallback 链都在 backends.yaml 里配，key 按后端取、缺 key 只标该后端不可用。
节点实时状态: 已退役 (2026-11-20 路由冻结, node-status.json 停在 2026-10-30, 不再同步)

定位定版 2026-11-20 (详见 POSITIONING.md / MCP-README.md):
  decide / route_agent / place_node / choose_approach 代码保留可调, 但定位外 ——
  结论只当参考, 默认按 escalate 处理, 不可作执行依据; 名册与节点同步摘除维护义务。
"""
import contextvars
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from fastmcp import FastMCP, Context


class BackendUnavailable(Exception):
    """后端不可用（超时、HTTP 错误、网络异常、缺 key、配错等），触发 fallback 或确定性降级。"""
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


# 兼容旧名：金标测试与旧脚本曾用 JevUnavailable，现为同一异常。
JevUnavailable = BackendUnavailable

BASE = os.path.dirname(os.path.abspath(__file__))
# === 后端配置层（2026-12-08 Phase 3：后端可配置改造）===
# 配置文件 backends.yaml（与 server.py 同目录；可用 SINAN_BACKENDS_FILE 环境变量改路径）。
# 形态（地址与 key 名只许出现在配置里，不许进代码）：
#   default_backend: jev
#   fallback_chain: [jev, decider-local, dots]
#   backends:
#     jev:            # 名字任意，只是配置里的键
#       type: systemone
#       base_url: https://<vendor>/v1/systemone
#       model: jev-latest
#       api_key_from: env:TYPESAFE_API_KEY  # env:VAR / file:PATH[:VAR] / none
#       key_env: <KEY_VAR>
#       timeout_s: 30
#       thresholds: {auto: 0.9, review: 0.7}  # 可选，按后端覆盖阈值；也可按模式分 general/tech/edu
#     decider-local:
#       type: systemone
#       base_url: http://127.0.0.1:8000/v1/systemone
#       model: Mapika/decider-4b
#       api_key_from: none
#       timeout_s: 30
#     dots:           # 生成式兜底（经本机生成式服务 8788），只作最后防线
#       type: chat
#       base_url: http://127.0.0.1:8788/v1/chat/completions
#       model: deepseek-v4-flash  # 实测 auto 路由当前无可用模型，改指池里现能用的
#       api_key_from: none
#       timeout_s: 60
#       max_conf: 0.8
#       noul_lo: 0.2
#       noul_hi: 0.8
# 主后端仍是主路；主后端挂了时由 dots 顶上，custom_decide 也覆盖。
# dots 是生成式兜底，只在主后端不可用时顶上。
# 安全帽：生成式兜底置信度未校准，choice 置信度最高 0.8（只到 review，永不 auto）；noul 概率收进 [0.2, 0.8]。
# backends.yaml 缺失时用下面的内置最小配置顶着（默认后端 base_url 为空 → 标不可用走 fallback），服务照常起、不炸。
_BUILTIN_BACKENDS = {
    "default_backend": "jev",
    "fallback_chain": ["jev", "dots"],
    "backends": {
        "jev": {"type": "systemone", "base_url": "", "model": "",
                "api_key_from": "env:TYPESAFE_API_KEY", "key_env": "TYPESAFE_API_KEY", "timeout_s": 30},
        "dots": {"type": "chat", "base_url": "http://127.0.0.1:8788/v1/chat/completions",
                 "model": "deepseek-v4-flash", "api_key_from": "none", "timeout_s": 60,
                 "max_conf": 0.8, "noul_lo": 0.2, "noul_hi": 0.8},
    },
}
_BACKENDS_CACHE = None


def _backends_path() -> str:
    return os.environ.get("SINAN_BACKENDS_FILE") or os.path.join(BASE, "backends.yaml")


def _load_backends(force: bool = False) -> dict:
    """读后端配置（带缓存）。文件缺失/读坏时用内置最小配置顶着，绝不抛错炸服务。"""
    global _BACKENDS_CACHE
    if _BACKENDS_CACHE is not None and not force:
        return _BACKENDS_CACHE
    cfg = json.loads(json.dumps(_BUILTIN_BACKENDS))  # 深拷贝内置配置
    try:
        import yaml
        with open(_backends_path(), encoding="utf-8") as f:
            file_cfg = yaml.safe_load(f) or {}
        if isinstance(file_cfg, dict):
            if file_cfg.get("default_backend"):
                cfg["default_backend"] = file_cfg["default_backend"]
            if file_cfg.get("fallback_chain"):
                cfg["fallback_chain"] = list(file_cfg["fallback_chain"])
            if isinstance(file_cfg.get("backends"), dict):
                cfg["backends"] = file_cfg["backends"]
    except Exception:
        pass  # 配置读坏 = 内置配置顶着；health 检查会报默认后端不可用
    _BACKENDS_CACHE = cfg
    return cfg


def _reload_backends() -> dict:
    """测试用：清缓存重读配置。"""
    return _load_backends(force=True)


def _fnum(value, default: float = 0.0) -> float:
    """后端答案/配置里的数宽容解析：非数字或缺失时回 default，不炸服务。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _inum(value, default: int = 30) -> int:
    """配置里的整数宽容解析：非数字或缺失时回 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _answers(result) -> dict:
    """后端返回里的 answers：非 dict 一律当缺失处理。"""
    a = result.get("answers") if isinstance(result, dict) else None
    return a if isinstance(a, dict) else {}


def _ans(answers: dict, key: str) -> dict:
    """某题的答案：非 dict 一律当缺失处理。"""
    a = (answers or {}).get(key)
    return a if isinstance(a, dict) else {}


# 本次调用走过的后端（ContextVar，供决策日志与返回打标签；同调用内多次调后端只留最后一次）。
_CALL_INFO = contextvars.ContextVar("sinan_call_info", default=None)


def _set_call_info(backend, latency_ms, degraded, fallback_used) -> None:
    _CALL_INFO.set({"backend": backend, "latency_ms": latency_ms,
                    "degraded": degraded, "fallback_used": fallback_used})


def _call_info() -> dict:
    return _CALL_INFO.get() or {}


def _backend_thresholds(base: dict, mode: str) -> dict:
    """按后端覆盖阈值：后端配置里有 thresholds 就用它（扁平 {auto,review} 或按模式分），没有就用传进来的 base。
    task_features.yaml 的分模式阈值不变，这里只是在它之上按后端再覆盖一层。"""
    name = _call_info().get("backend")
    if not name:
        return base
    entry = (_load_backends().get("backends") or {}).get(name) or {}
    over = entry.get("thresholds") or {}
    if not isinstance(over, dict):
        return base
    if isinstance(over.get(mode), dict):
        over = over[mode]
    if "auto" in over and "review" in over:
        try:
            return {"auto": float(over["auto"]), "review": float(over["review"])}
        except (TypeError, ValueError):
            return base
    return base

mcp = FastMCP("decision")

# === P0-3 决策日志 (2026-10-13 定版) ===
# 每次 decide / route_agent / place_node / choose_approach 调用记一条 jsonl
# 字段: ts, tool, task(前200字), choice, confidence, action, degraded, caller, note
# 轮转: 按天, 文件名 decisions-YYYYMMDD.jsonl, 保留 30 天
DECISION_LOG_DIR = os.path.join(BASE, "..", "decision-log")
DECISION_LOG_DIR = os.path.normpath(DECISION_LOG_DIR)
DECISION_RETAIN_DAYS = 30


def _caller_id(ctx: Context | None) -> str:
    """取调用方身份：优先 Mcp-Session-Id，拿不到就记 'unknown'。"""
    if ctx is None:
        return "unknown"
    try:
        sid = ctx.session_id
        if sid:
            return sid
    except Exception:
        pass
    return "unknown"


def _log_decision(tool: str, task: str, result: str, ctx: Context | None = None,
                  degraded: bool = False, degraded_reason: str | None = None) -> None:
    """把一次决策调用追加写入当天的 jsonl。写失败静默（绝不影响主流程）。"""
    try:
        try:
            d = json.loads(result)
        except Exception:
            d = {}
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": tool,
            "task": task[:200],
            "choice": d.get("agent") or d.get("node") or d.get("approach") or d.get("task_type") or d.get("choice"),
            "confidence": d.get("confidence"),
            "action": d.get("action"),
            "degraded": degraded,
            "caller": _caller_id(ctx),
        }
        if d.get("backend"):
            entry["backend"] = d["backend"]
        if d.get("backend_latency_ms") is not None:
            entry["backend_latency_ms"] = d["backend_latency_ms"]
        if d.get("fallback_used"):
            entry["fallback_used"] = True
        if degraded_reason:
            entry["degraded_reason"] = degraded_reason
        note = d.get("note")
        if note:
            entry["note"] = note
        if d.get("features"):
            entry["features"] = d["features"]
        if d.get("rejected_reasons"):
            entry["rejected_reasons"] = d["rejected_reasons"]
        if d.get("mode"):
            entry["mode"] = d["mode"]
        os.makedirs(DECISION_LOG_DIR, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = os.path.join(DECISION_LOG_DIR, f"decisions-{day}.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _rotate_log()
    except Exception:
        pass  # 日志写失败绝不能打断决策


def _rotate_log() -> None:
    """删掉超过保留期的旧 jsonl。只删 decisions-*.jsonl，不碰别的。"""
    try:
        cutoff = datetime.now(timezone.utc).timestamp() - DECISION_RETAIN_DAYS * 86400
        for name in os.listdir(DECISION_LOG_DIR):
            m = re.match(r"decisions-(\d{8})\.jsonl", name)
            if not m:
                continue
            ts = datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()
            if ts < cutoff:
                os.remove(os.path.join(DECISION_LOG_DIR, name))
    except Exception:
        pass


def _inject_backend_info(result: str) -> str:
    """往工具返回里打后端标签：backend / backend_latency_ms / fallback_used。
    error 返回不动；没调过后端（纯关键词路径等）不打。"""
    try:
        d = json.loads(result)
    except Exception:
        return result
    if not isinstance(d, dict) or "error" in d:
        return result
    info = _call_info()
    if info.get("backend"):
        d["backend"] = info["backend"]
    if info.get("latency_ms") is not None:
        d["backend_latency_ms"] = info["latency_ms"]
    d["fallback_used"] = bool(info.get("fallback_used"))
    if info.get("degraded"):
        d.setdefault("degraded", True)
    return json.dumps(d, ensure_ascii=False)


def _wrap(tool_name: str):
    """装饰器：在工具执行后把决策记入 jsonl。"""
    def deco(fn):
        from functools import wraps
        @wraps(fn)
        def wrapper(task: str, ctx: Context | None = None) -> str:
            _CALL_INFO.set(None)
            result = fn(task, ctx)
            result = _inject_backend_info(result)
            try:
                d = json.loads(result)
                degraded = bool(d.get("degraded"))
                reason = d.get("degraded_reason")
            except Exception:
                degraded, reason = False, None
            _log_decision(tool_name, task, result, ctx, degraded, reason)
            return result
        return wrapper
    return deco


def _wrap_custom(tool_name: str):
    """装饰器：为 custom_decide 记录决策日志（参数签名不同）。"""
    def deco(fn):
        from functools import wraps
        @wraps(fn)
        def wrapper(question: str, options: list, context: str | None = None,
                    thresholds: dict | None = None, mode: str = "general", ctx: Context | None = None) -> str:
            _CALL_INFO.set(None)
            result = fn(question, options, context, thresholds, mode, ctx)
            result = _inject_backend_info(result)
            try:
                d = json.loads(result)
                degraded = bool(d.get("degraded"))
                reason = d.get("degraded_reason")
            except Exception:
                degraded, reason = False, None
            _log_decision(tool_name, question, result, ctx, degraded, reason)
            return result
        return wrapper
    return deco


def _load_backend_key(name: str, entry: dict) -> str | None:
    """按后端取 key。返回 None = 该后端缺 key（调用方标不可用、不抛错阻断其他后端）。
    api_key_from 三种写法：none（不要 key）、env:VAR、file:PATH 或 file:PATH:VAR。
    file 写法在文件里找 `VAR=...` 行，VAR 默认取 entry 的 key_env。key 绝不打日志。"""
    spec = (entry.get("api_key_from") or "none").strip()
    if spec == "none":
        return None
    if spec.startswith("env:"):
        return os.environ.get(spec[4:].strip()) or None
    if spec.startswith("file:"):
        rest = spec[5:].strip()
        var = (entry.get("key_env") or "").strip()
        path = rest
        parts = rest.rsplit(":", 1)
        if len(parts) == 2 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parts[1] or ""):
            path, var = parts[0], parts[1]
        if not var:
            return None
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"\s*" + re.escape(var) + r"\s*=\s*(\S+)", line)
                    if m:
                        return m.group(1)
        except OSError:
            return None
        return None
    return None


def _load_yaml(path: str):
    import yaml
    with open(os.path.join(BASE, path)) as f:
        return yaml.safe_load(f)


def _llm_fallback(state: str, questions: dict, timeout: int = 60,
                  entry: dict | None = None, backend_name: str = "dots") -> dict:
    """生成式兜底后端：把后端式问题转成 prompt 让生成式 LLM 答，返回同样形状的 {answers: {...}}。
    只在链上 System One 后端都挂了时由 _call_backend 调。返回里带 __backend__ 标签供排查认；
    成功时往 fallback 日志记一行。置信度钳制按该后端配置（默认 choice 最高 0.8、noul 收进 [0.2, 0.8]）。
    任一步失败都抛 BackendUnavailable，让调用方走确定性降级。"""
    entry = entry or {}
    max_conf = _fnum(entry.get("max_conf"), 0.8)
    noul_lo = _fnum(entry.get("noul_lo"), 0.2)
    noul_hi = _fnum(entry.get("noul_hi"), 0.8)
    t0 = time.time()
    qdesc = []
    for key, q in questions.items():
        qtype = q.get("type")
        inst = q.get("instructions", "")
        crit = q.get("criteria") or {}
        if qtype == "noul":
            qdesc.append(
                f"- {key} (noul): {inst} 判断为真的标准: {crit.get('true', '')}；"
                f"判断为假的标准: {crit.get('false', '')}。返回该陈述为真的概率（0 到 1 之间的数）。"
            )
        elif qtype == "choice":
            opts = "; ".join(f"{name}: {c}" for name, c in crit.items())
            qdesc.append(
                f"- {key} (choice): {inst} 选项及各自标准: {opts}。"
                f"返回选中项名、置信度（0 到 1）、每个选项的概率（加起来为 1）。"
            )
        else:
            qdesc.append(f"- {key} ({qtype}): {inst} 返回一个 0 到 1 之间的数。")
    prompt = (
        "你是一个决策裁决器。只返回 JSON，不要解释、不要多余文字。\n"
        "状态如下：\n" + state + "\n"
        "请回答以下问题，返回形如 {\"answers\": {\"<key>\": {\"noul\": 0.7} 或 "
        "{\"choice\": \"<选项名>\", \"confidence\": 0.7, \"probabilities\": {\"<选项>\": 0.7}}}} 的 JSON：\n"
        + "\n".join(qdesc)
    )
    body = {
        "model": entry.get("model") or "deepseek-v4-flash",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 2000,
    }
    req = urllib.request.Request(
        (entry.get("base_url") or "http://127.0.0.1:8788/v1/chat/completions"),
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise BackendUnavailable(f"{backend_name} fallback HTTP {e.code}: {e.read().decode()[:200]}")
    except Exception as e:
        raise BackendUnavailable(f"{backend_name} fallback request failed: {e}")
    try:
        content = (raw.get("choices") or [{}])[0].get("message", {}).get("content", "")
        content = content.strip()
        if content.startswith("```"):
            content = content.strip("`").strip()
            if content.lower().startswith("json"):
                content = content[4:].strip()
        try:
            parsed = json.loads(content)
        except Exception:
            start = content.find("{")
            end = content.rfind("}")
            if start < 0 or end <= start:
                raise
            parsed = json.loads(content[start:end + 1])
        answers = parsed.get("answers") or {}
    except Exception as e:
        raise BackendUnavailable(f"{backend_name} fallback bad JSON: {e}")
    out = {}
    for key, q in questions.items():
        a = answers.get(key)
        if not isinstance(a, dict):
            raise BackendUnavailable(f"{backend_name} fallback missing answer for {key}")
        qtype = q.get("type")
        if qtype == "noul":
            try:
                p = float(a.get("noul", 0.5))
            except Exception:
                raise BackendUnavailable(f"{backend_name} fallback bad noul for {key}")
            p = min(max(p, noul_lo), noul_hi)
            out[key] = {"noul": round(p, 3)}
        elif qtype == "choice":
            choice = a.get("choice")
            crit = q.get("criteria") or {}
            if choice not in crit:
                raise BackendUnavailable(f"{backend_name} fallback bad choice for {key}: {choice!r}")
            try:
                conf = float(a.get("confidence", 0))
            except Exception:
                raise BackendUnavailable(f"{backend_name} fallback bad confidence for {key}")
            conf = min(max(conf, 0.0), max_conf)
            probs = {}
            for opt_name in crit:
                try:
                    probs[opt_name] = round(float((a.get("probabilities") or {}).get(opt_name, 0)), 3)
                except Exception:
                    probs[opt_name] = 0.0
            out[key] = {"choice": choice, "confidence": round(conf, 3), "probabilities": probs}
        else:
            try:
                v = float(a.get("noul", a.get("score", 0.5)))
            except Exception:
                raise BackendUnavailable(f"{backend_name} fallback bad value for {key}")
            out[key] = {"noul": round(min(max(v, noul_lo), noul_hi), 3)}
    try:
        log_dir = os.path.join(BASE, "..", "decision-log")
        log_dir = os.path.normpath(log_dir)
        os.makedirs(log_dir, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        with open(os.path.join(log_dir, f"fallback-{day}.jsonl"), "a") as f:
            f.write(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "backend": backend_name,
                "questions": sorted(questions.keys()),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return {"answers": out, "__backend__": backend_name,
            "__backend_latency_ms__": round((time.time() - t0) * 1000)}


def _call_backend(name: str, state: str, questions: dict, timeout: int | None = None) -> dict:
    """通用后端调用：只按协议调，不认识任何一家后端的名字。
    type=systemone：POST {model?, state, questions}，返回 {answers}（打 __backend__ 标签）；
    type=chat：生成式兜底（_llm_fallback），置信度钳制按该后端配置。
    缺 key / 配错 / 挂了都抛 BackendUnavailable，不炸服务、不阻断链上下一个后端。"""
    cfg = _load_backends()
    entry = (cfg.get("backends") or {}).get(name)
    if entry is None:
        raise BackendUnavailable(f"未知后端: {name}")
    btype = (entry.get("type") or "systemone").strip()
    if btype == "chat":
        return _llm_fallback(state, questions,
                             timeout=timeout or _inum(entry.get("timeout_s"), 60),
                             entry=entry, backend_name=name)
    if btype != "systemone":
        raise BackendUnavailable(f"后端 {name}: 未知类型 {btype!r}")
    base_url = (entry.get("base_url") or "").strip()
    if not base_url:
        raise BackendUnavailable(f"后端 {name}: base_url 未配置")
    key = _load_backend_key(name, entry)
    if (entry.get("api_key_from") or "none").strip() != "none" and not key:
        raise BackendUnavailable(f"后端 {name}: api key 缺失")
    body: dict = {"state": state[:4000], "questions": questions}
    if entry.get("model"):
        body["model"] = entry["model"]
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(
        base_url,
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers=headers,
        method="POST",
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout or _inum(entry.get("timeout_s"), 30)) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise BackendUnavailable(f"后端 {name} HTTP {e.code}: {e.read().decode()[:300]}")
    except Exception as e:
        raise BackendUnavailable(f"后端 {name} 请求失败: {e}")
    if not isinstance(data, dict) or "answers" not in data:
        raise BackendUnavailable(f"后端 {name}: 返回缺 answers")
    data["__backend__"] = name
    data["__backend_latency_ms__"] = round((time.time() - t0) * 1000)
    return data


def _call_chain(state: str, questions: dict, backends: list | None = None) -> dict:
    """按 fallback_chain 逐个调后端，第一个成功的返回；全挂才抛 BackendUnavailable。
    SINAN_FORCE_BACKENDS 环境变量（逗号分隔）可把链锁死在指定后端——只供测试用。"""
    cfg = _load_backends()
    if backends is None:
        forced = os.environ.get("SINAN_FORCE_BACKENDS")
        if forced:
            backends = [b.strip() for b in forced.split(",") if b.strip()]
        else:
            chain = list(cfg.get("fallback_chain") or [])
            default = cfg.get("default_backend")
            if default and default not in chain:
                chain = [default] + chain
            backends = chain or [default or "jev"]
    last_err: Exception | None = None
    for i, name in enumerate(backends):
        t0 = time.time()
        try:
            r = _call_backend(name, state, questions)
            _set_call_info(name, round((time.time() - t0) * 1000), False, i > 0)
            return r
        except BackendUnavailable as e:
            last_err = e
            continue
    _set_call_info(None, None, True, len(backends) > 1)
    raise BackendUnavailable(str(last_err) if last_err else "无可用后端")


def _jev(state: str, questions: dict, timeout: int = 30) -> dict:
    """兼容旧名：走可配 fallback 链。timeout 只留签名兼容，实际超时以后端配置为准。"""
    return _call_chain(state, questions)


def _node_status() -> dict:
    """返回 {name: {ok, mem_pct, disk_pct, cpu_pct, ts}}；读不到则返回空并标注。"""
    p = os.path.join(BASE, "node-status.json")
    try:
        d = json.load(open(p))
    except OSError:
        return {"_meta": {"fresh": False, "note": "node-status.json missing"}}
    out = {"_meta": {"fresh": True, "ts": d.get("ts")}}
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        # 探针 ts 按 Asia/Shanghai 写, 服务可能跑在 UTC 机器上
        ts = datetime.strptime(d["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        age = time.time() - ts.timestamp()
        out["_meta"]["age_min"] = round(age / 60, 1)
        if age > 30 * 60:
            out["_meta"]["fresh"] = False
            out["_meta"]["note"] = "stale >30min"
    except Exception:
        pass
    for name, n in (d.get("nodes") or {}).items():
        out[name] = {
            "ok": bool(n.get("ok")),
            "mem_pct": n.get("mem_pct"),
            "disk_pct": n.get("disk_pct"),
            "cpu_pct": n.get("cpu_pct"),
            "error": n.get("error"),
        }
    return out


# 关键词提示：显式词无歧义，命中即视为该特征高置信。
# - 主路径 _features() 用它对 BOOST_KEYS 做增强（防后端漏判/过判）
# - 降级路径 _deterministic_features() 用它做纯关键词打分
KEYWORD_HINTS = {
    "needs_gpu": ["gpu", "显卡", "推理", "训练", "cuda", "模型跑", "视频编码"],
    "sensitive_data": ["孩子", "家庭", "隐私", "照片", "敏感", "身份证", "医疗"],
    "urgent": ["急", "马上", "立刻", "1小时", "一小时", "尽快", "现在就要"],
    "hardware_bound": ["usb", "烧录", "麦克风", "喇叭", "本地照片", "硬件", "串口", "核心板"],
    "cost_sensitive": ["常驻", "长期", "一直跑", "后台服务", "daemon", "7x24", "7×24", "持续运行",
                       "重计算", "大量计算", "批量处理", "长期任务", "长时间"],
    # 注意：不含裸 "webhook"（可能指国际 webhook）；只认显式国内标记
    "risk_sensitive": ["登录", "账号", "注册", "封号", "风控", "验证码", "批量操作",
                       "爬虫", "自动化", "模拟", "矩阵", "多开", "批量注册", "批量登录"],
    "needs_domestic": ["微信", "支付宝", "国内api", "国内 api", "国内接口", "国内服务",
                       "国内 webhook", "接国内", "调国内", "国内节点", "国内服务器",
                       "国内中转", "国内支付", "国内短信", "国内通知"],
    # 注意：不含裸 "X"（会误伤 X86/Linux 等）；裸 X 靠 后端的 noul 分类识别
    "needs_overseas": ["x.com", "推特", "twitter", "刷推", "推文", "x时间线", "x 时间线",
                       "境外服务", "境外api", "境外 api", "境外接口", "境外网站", "境外平台",
                       "国外服务", "youtube", "油管", "google", "谷歌", "github"],
}
# 只有这四个新特征在主路径做关键词增强，限制改动面（其余沿用原后端判定）
BOOST_KEYS = ("cost_sensitive", "risk_sensitive", "needs_domestic", "needs_overseas")
BOOST_SCORE = 0.85

# 反向抑制：这些词表明任务是"短/事件驱动"而非长跑。用于压制后端把"服务"
# 误判成长跑（已实测：短 webhook 服务被后端打成 cost_sensitive=0.76）。
# 仅在【无正向长跑关键词】时生效，避免误杀"常驻 webhook 服务"这类真长跑。
NOT_LONG_RUNNING_HINTS = ["webhook", "一次性", "单次调用", "即时", "实时响应",
                          "按需触发", "临时", "查询接口", "短脚本", "一次导出"]


def _features(task: str) -> dict:
    cfg = _load_yaml("task_features.yaml")
    qs = {}
    for f in cfg["features"]:
        qs[f["key"]] = {
            "type": "noul",
            "instructions": f["question"],
            "criteria": {"true": f["criteria_true"], "false": f["criteria_false"]},
        }
    r = _call_chain(task, qs)
    answers = _answers(r)
    feats = {}
    for f in cfg["features"]:
        a = _ans(answers, f["key"])
        feats[f["key"]] = round(_fnum(a.get("noul"), 0.5), 3)
    # 关键词增强：显式关键词命中 → 特征置高（确定性优先，防止后端漏判/过判）
    task_lower = task.lower()
    for key in BOOST_KEYS:
        if any(w in task_lower for w in KEYWORD_HINTS.get(key, [])):
            feats[key] = max(feats.get(key, 0), BOOST_SCORE)
    # 反向抑制：短/事件驱动任务压掉 后端的 cost_sensitive 误判（无正向长跑词时才压）
    if feats.get("cost_sensitive", 0) > 0.6:
        has_long = any(w in task_lower for w in KEYWORD_HINTS["cost_sensitive"])
        has_short = any(w in task_lower for w in NOT_LONG_RUNNING_HINTS)
        if has_short and not has_long:
            feats["cost_sensitive"] = 0.3
    return feats, _backend_thresholds(cfg["thresholds"], "general")


def _pick_agent(task: str, feats: dict) -> dict:
    cfg = _load_yaml("agents.yaml")
    criteria = {a["name"]: a["criteria"] for a in cfg["agents"]}
    feat_txt = "；".join(f"{k}={v}" for k, v in feats.items())
    state = f"任务: {task}\n任务特征: {feat_txt}"
    r = _call_chain(state, {"agent": {
        "type": "choice",
        "instructions": "这个任务最应该派给哪个 agent？看 criteria 的职责边界选。",
        "criteria": criteria,
    }})
    a = _ans(_answers(r), "agent")
    probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
    return {
        "name": a.get("choice"),
        "confidence": round(_fnum(a.get("confidence"), 0), 3),
        "probabilities": {k: round(_fnum(v), 3) for k, v in probs.items()},
    }


def _pick_node(task: str, feats: dict) -> dict:
    cfg = _load_yaml("nodes.yaml")
    status = _node_status()
    criteria = {}
    excluded = []
    for n in cfg["nodes"]:
        name = n["name"]
        if n.get("paused"):
            excluded.append(f"{name}(名册暂停)")
            continue
        st = status.get(name)
        if isinstance(st, dict) and not st.get("ok", True):
            excluded.append(f"{name}(探针异常: {st.get('error')})")
            continue
        if isinstance(st, dict):
            if (st.get("disk_pct") or 0) >= 90 or (st.get("mem_pct") or 0) >= 95:
                excluded.append(f"{name}(资源告警)")
                continue
        criteria[name] = n["criteria"]
    if feats.get("hardware_bound", 0) > 0.7:
        # 硬件绑定直接定 home，不问模型
        return {"name": "home", "confidence": 1.0, "probabilities": {"home": 1.0},
                "note": "hardware_bound>0.7，直派 home", "excluded": excluded}
    # 硬规则 1.5: needs_overseas > 0.6 → cloud（境外出口唯一解）
    #   home 国内家宽、domestic 国内机房都直连不了 X 等境外服务；
    #   可达性优先于风控（到不了，住宅 IP 再干净也没意义）。
    #   cloud 境外节点且可直连境外服务。cloud 不可用时落到后续后端选择。
    if feats.get("needs_overseas", 0) > 0.6 and "cloud" in criteria:
        excluded.append("home(needs_overseas: 国内家宽直连不了境外服务)")
        excluded.append("domestic(needs_overseas: 国内机房直连不了境外服务)")
        return {"name": "cloud", "confidence": 0.85, "probabilities": {"cloud": 0.85},
                "note": "needs_overseas>0.6，境外出口唯一解 → cloud", "excluded": excluded}
    # 硬规则 2: risk_sensitive > 0.6 → home（住宅 IP 唯一解）
    if feats.get("risk_sensitive", 0) > 0.6:
        return {"name": "home", "confidence": 0.85, "probabilities": {"home": 0.85},
                "note": "risk_sensitive>0.6，风控敏感需住宅 IP → home", "excluded": excluded}
    # 硬规则 3: needs_domestic > 0.6 → domestic（国内出口唯一解）
    #   同时 cost_sensitive > 0.6：domestic 贵 + 上传带宽硬伤，home 国内住宅 IP 免费完胜
    if feats.get("needs_domestic", 0) > 0.6:
        if feats.get("cost_sensitive", 0) > 0.6:
            return {"name": "home", "confidence": 0.8, "probabilities": {"home": 0.8},
                    "note": "needs_domestic+cost_sensitive，home 国内住宅 IP 免费完胜", "excluded": excluded}
        return {"name": "domestic", "confidence": 0.8, "probabilities": {"domestic": 0.8},
                "note": "needs_domestic>0.6，国内出口唯一解 → domestic", "excluded": excluded}
    # 硬规则 4: cost_sensitive > 0.6 → 排除 domestic（付费 + 上传带宽硬伤）
    #   防御：若排除后无可选节点（cloud/home 都不可用），保留 domestic 并标注
    if feats.get("cost_sensitive", 0) > 0.6 and "domestic" in criteria:
        if len(criteria) > 1:
            excluded.append("domestic(cost_sensitive: 付费+上传带宽硬伤)")
            del criteria["domestic"]
        else:
            excluded.append("(cost_sensitive 想排除 domestic 但无替代节点，保留)")
    feat_txt = "；".join(f"{k}={v}" for k, v in feats.items())
    state = f"任务: {task}\n任务特征: {feat_txt}\n已排除节点: {', '.join(excluded) or '无'}"
    r = _call_chain(state, {"node": {
        "type": "choice",
        "instructions": "这个任务最适合在哪个节点跑？看 criteria 的资源/成本/网络要求选。",
        "criteria": criteria,
    }})
    a = _ans(_answers(r), "node")
    probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
    return {
        "name": a.get("choice"),
        "confidence": round(_fnum(a.get("confidence"), 0), 3),
        "probabilities": {k: round(_fnum(v), 3) for k, v in probs.items()},
        "excluded": excluded,
    }


def _gate(conf: float, thresholds: dict) -> str:
    if conf >= thresholds["auto"]:
        return "auto"
    if conf >= thresholds["review"]:
        return "review"
    return "escalate"


def _action_meaning(action: str) -> str:
    return {
        "auto": "直接执行",
        "review": "LLM/人工看一眼再定",
        "escalate": "升级: LLM 细想或问用户",
    }.get(action, "未知处置")


# === 通用选择逻辑：供 custom_decide 与四个旧工具复用 ===
def _choice_decide(question: str, options: list, thresholds: dict | None = None,
                   context: str | None = None) -> dict:
    """
    通用"选哪个"决策：给问题 + 选项列表，走 后端 choice 打分，返回 choice/confidence/probabilities/action。

    旧工具改用本函数后，可保证：阈值门控、降级行为、日志格式、后端 state 拼接 完全一致。
    """
    # 校验
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError("options 必须是至少 2 个元素的列表")
    for opt in options:
        if not isinstance(opt, dict) or not opt.get("name") or not opt.get("criteria"):
            raise ValueError("每个选项必须包含非空 name 和 criteria")
    if len(options) > 8:
        import warnings
        warnings.warn(f"选项超过 8 个 ({len(options)})，后端判别力可能下降", RuntimeWarning)

    # thresholds：传了就必须全，不传用 task_features.yaml 默认
    if thresholds is not None:
        if "auto" not in thresholds or "review" not in thresholds:
            raise ValueError("thresholds 必须同时包含 auto 和 review 两个键")
        thresh = {"auto": float(thresholds["auto"]), "review": float(thresholds["review"])}
    else:
        cfg = _load_yaml("task_features.yaml")
        thresh = cfg["thresholds"]

    # 后端 state
    state = f"决策问题: {question}\n{context or ''}".strip()

    # 后端 choice 问题
    criteria = {opt["name"]: opt["criteria"] for opt in options}
    try:
        r = _call_chain(state, {"choice": {
            "type": "choice",
            "instructions": "根据 criteria 选最合适的一项。",
            "criteria": criteria,
        }})
        a = _ans(_answers(r), "choice")
        choice = a.get("choice")
        confidence = round(_fnum(a.get("confidence"), 0), 3)
        probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
        probabilities = {k: round(_fnum(v), 3) for k, v in probs.items()}
        if thresholds is None:
            thresh = _backend_thresholds(thresh, "general")
        action = _gate(confidence, thresh)
        return {
            "question": question[:200],
            "choice": choice,
            "confidence": confidence,
            "probabilities": probabilities,
            "action": action,
            "action_meaning": _action_meaning(action),
        }
    except BackendUnavailable as e:
        # 降级：自定义选项不做关键词 fallback
        return {
            "question": question[:200],
            "choice": None,
            "confidence": 0.0,
            "probabilities": {},
            "action": "escalate",
            "action_meaning": _action_meaning("escalate"),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
        }


# === tech 模式：技术方案二选一决策（输入侧逼 risks）===
def _tech_decide(question: str, options: list, thresholds: dict | None = None,
                 context: str | None = None) -> dict:
    """
    技术选型专用决策：
    - options[].risks 必填（落选理由由调用方写入）
    - 后端只做 choice 打分，服务端把落选项的 risks 透出为 rejected_reasons
    - 阈值：auto 0.85 / review 0.55（来自 task_features.yaml tech_thresholds，fallback 硬编码）
    - 二级门控：头两名概率差 < min_lead(0.15) 强制 review
    - 降级：后端故障 → choice=null + escalate + degraded
    """
    # 校验：至少 2 个选项、name/criteria/risks 非空
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError("options 必须是至少 2 个元素的列表")
    for opt in options:
        if not isinstance(opt, dict) or not opt.get("name") or not opt.get("criteria") or not opt.get("risks"):
            raise ValueError("tech 模式每个选项必须包含非空 name、criteria、risks")
    if len(options) > 8:
        import warnings
        warnings.warn(f"选项超过 8 个 ({len(options)})，后端判别力可能下降", RuntimeWarning)

    # thresholds：优先 task_features.yaml tech_thresholds，fallback 硬编码 0.85/0.55
    if thresholds is not None:
        if "auto" not in thresholds or "review" not in thresholds:
            raise ValueError("thresholds 必须同时包含 auto 和 review 两个键")
        thresh = {"auto": float(thresholds["auto"]), "review": float(thresholds["review"])}
    else:
        cfg = _load_yaml("task_features.yaml")
        thresh = cfg.get("tech_thresholds", {"auto": 0.85, "review": 0.55})

    # min_lead 二级门控（默认 0.15）
    min_lead = cfg.get("tech_min_lead", 0.15) if thresholds is None else 0.15

    # 后端 state
    state = f"决策问题: {question}\n{context or ''}".strip()

    # 后端 choice 问题
    criteria = {opt["name"]: opt["criteria"] for opt in options}
    try:
        r = _call_chain(state, {"choice": {
            "type": "choice",
            "instructions": "根据 criteria 选最合适的一项。",
            "criteria": criteria,
        }})
        a = _ans(_answers(r), "choice")
        choice = a.get("choice")
        confidence = round(_fnum(a.get("confidence"), 0), 3)
        probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
        probabilities = {k: round(_fnum(v), 3) for k, v in probs.items()}

        # rejected_reasons = 落选选项的 risks
        rejected_reasons = {}
        close_race = False
        if choice and probabilities:
            sorted_probs = sorted(probabilities.items(), key=lambda x: x[1], reverse=True)
            if len(sorted_probs) >= 2:
                # min_lead 门控：头两名太接近，结论不可 auto、也不应直接 escalate，强制 review
                close_race = sorted_probs[0][1] - sorted_probs[1][1] < min_lead

            for opt in options:
                if opt["name"] != choice:
                    rejected_reasons[opt["name"]] = opt["risks"]

        if thresholds is None:
            thresh = _backend_thresholds(thresh, "tech")
        action = _gate(confidence, thresh)
        if close_race:
            action = "review"
        return {
            "question": question[:200],
            "choice": choice,
            "confidence": confidence,
            "probabilities": probabilities,
            "action": action,
            "action_meaning": _action_meaning(action),
            "rejected_reasons": rejected_reasons,
        }
    except BackendUnavailable as e:
        # 降级：自定义选项不做关键词 fallback
        return {
            "question": question[:200],
            "choice": None,
            "confidence": 0.0,
            "probabilities": {},
            "action": "escalate",
            "action_meaning": _action_meaning("escalate"),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
            "rejected_reasons": {},
        }


# === 确定性降级逻辑：不调后端，按关键词/规则直判 ===
def _deterministic_features(task: str) -> dict:
    """按 KEYWORD_HINTS 对 7 个 feature 做关键词匹配，返回 feats + thresholds（不调后端）。"""
    cfg = _load_yaml("task_features.yaml")
    task_lower = task.lower()
    feats = {}
    for key, words in KEYWORD_HINTS.items():
        hit = any(w in task_lower for w in words)
        feats[key] = 0.8 if hit else 0.5  # 命中高 / 未命中中性
    return feats, cfg["thresholds"]


def _deterministic_agent(task: str, feats: dict) -> dict:
    """按职责关键词选 agent，confidence 固定 0.6（低于 auto 门槛，自然落 escalate）。"""
    task_lower = task.lower()
    # 优先级顺序：硬件绑定 -> 教育 -> 运维 -> 研究 -> 探针/音乐 -> 命理 -> 兜底
    if feats.get("hardware_bound", 0) > 0.6:
        return {"name": "运维员", "confidence": 0.6, "probabilities": {"运维员": 0.6}, "note": "降级：硬件绑定 -> 运维员"}
    if any(w in task_lower for w in ["作业", "学习", "辅导", "课文", "生字", "教育", "孩子", "应用题", "口算", "听写", "默写", "组词", "背诵", "错题", "作文", "预习", "复习", "试卷", "单元测试", "期中", "期末", "造句", "拼音", "阅读理解", "家长会"]):
        return {"name": "辅导员", "confidence": 0.6, "probabilities": {"辅导员": 0.6}, "note": "降级：教育关键词 -> 辅导员"}
    if any(w in task_lower for w in ["运维", "部署", "网关", "服务", "docker", "systemd", "证书", "nginx", "重启"]):
        return {"name": "运维员", "confidence": 0.6, "probabilities": {"运维员": 0.6}, "note": "降级：运维关键词 -> 运维员"}
    if any(w in task_lower for w in ["研究", "调研", "逆向", "分析", "架构", "评审", "设计", "源码"]):
        return {"name": "研究员", "confidence": 0.6, "probabilities": {"研究员": 0.6}, "note": "降级：研究关键词 -> 研究员"}
    if any(w in task_lower for w in ["节点探针", "音乐推荐", "产品说明"]):
        return {"name": "巡检员", "confidence": 0.6, "probabilities": {"巡检员": 0.6}, "note": "降级：探针/音乐关键词 -> 巡检员"}
    if any(w in task_lower for w in ["八字", "命理", "命盘", "排盘", "大运", "流年"]):
        return {"name": "命理顾问", "confidence": 0.6, "probabilities": {"命理顾问": 0.6}, "note": "降级：命理关键词 -> 命理顾问"}
    # 兜底
    return {"name": "协调员", "confidence": 0.5, "probabilities": {"协调员": 0.5}, "note": "降级：无明显特征 -> 协调员 兜底"}


def _deterministic_node(task: str, feats: dict) -> dict:
    """复用 _pick_node 的硬规则直判，其余按关键词：教育/研究->domestic(国内)、运维->cloud、其余->cloud。"""
    # 硬规则 1: hardware_bound > 0.7 → home（confidence 1.0）
    if feats.get("hardware_bound", 0) > 0.7:
        return {"name": "home", "confidence": 1.0, "probabilities": {"home": 1.0},
                "note": "hardware_bound>0.7，直派 home", "excluded": []}
    # 硬规则 1.5: needs_overseas > 0.6 → cloud（境外出口唯一解）
    if feats.get("needs_overseas", 0) > 0.6:
        return {"name": "cloud", "confidence": 0.85, "probabilities": {"cloud": 0.85},
                "note": "降级：needs_overseas -> cloud(境外出口)", "excluded": []}
    # 硬规则 2: risk_sensitive > 0.6 → home（住宅 IP 唯一解）
    if feats.get("risk_sensitive", 0) > 0.6:
        return {"name": "home", "confidence": 0.85, "probabilities": {"home": 0.85},
                "note": "降级：risk_sensitive -> home(住宅IP)", "excluded": []}
    # 硬规则 3: needs_domestic > 0.6 → domestic（国内出口唯一解）
    #   同时 cost_sensitive > 0.6：home 国内住宅 IP 免费完胜
    if feats.get("needs_domestic", 0) > 0.6:
        if feats.get("cost_sensitive", 0) > 0.6:
            return {"name": "home", "confidence": 0.8, "probabilities": {"home": 0.8},
                    "note": "降级：needs_domestic+cost_sensitive -> home(国内住宅IP免费)", "excluded": []}
        return {"name": "domestic", "confidence": 0.8, "probabilities": {"domestic": 0.8},
                "note": "降级：needs_domestic -> domestic(国内出口)", "excluded": []}
    # 硬规则 4: cost_sensitive > 0.6 → 排除 domestic，交给后续关键词或默认 cloud
    if feats.get("cost_sensitive", 0) > 0.6:
        task_lower = task.lower()
        # 敏感数据优先不出境/内网
        if feats.get("sensitive_data", 0) > 0.6:
            return {"name": "home", "confidence": 0.6, "probabilities": {"home": 0.6},
                    "note": "降级：cost_sensitive+敏感数据 -> home(住宅IP)", "excluded": []}
        # 运维/重计算 -> cloud
        if any(w in task_lower for w in ["运维", "部署", "推理", "训练", "重计算", "gpu", "模型"]):
            return {"name": "cloud", "confidence": 0.6, "probabilities": {"cloud": 0.6},
                    "note": "降级：cost_sensitive+重计算 -> cloud", "excluded": []}
        # 教育/调研 -> home（免费 + 国内住宅 IP）
        if any(w in task_lower for w in ["作业", "学习", "辅导", "调研", "研究", "文档", "搜索"]):
            return {"name": "home", "confidence": 0.6, "probabilities": {"home": 0.6},
                    "note": "降级：cost_sensitive+轻量任务 -> home(免费)", "excluded": []}
        return {"name": "cloud", "confidence": 0.6, "probabilities": {"cloud": 0.6},
                "note": "降级：cost_sensitive -> cloud(免费重计算)", "excluded": []}
    task_lower = task.lower()
    # 敏感数据优先不出境/内网
    if feats.get("sensitive_data", 0) > 0.6:
        return {"name": "home", "confidence": 0.6, "probabilities": {"home": 0.6}, "note": "降级：敏感数据 -> home(住宅IP)", "excluded": []}
    # 运维/重计算 -> cloud
    if any(w in task_lower for w in ["运维", "部署", "推理", "训练", "重计算", "gpu", "模型"]):
        return {"name": "cloud", "confidence": 0.6, "probabilities": {"cloud": 0.6}, "note": "降级：重计算/运维 -> cloud", "excluded": []}
    # 教育/调研 -> domestic (国内轻量)
    if any(w in task_lower for w in ["作业", "学习", "辅导", "调研", "研究", "文档", "搜索"]):
        return {"name": "domestic", "confidence": 0.6, "probabilities": {"domestic": 0.6}, "note": "降级：轻量调研/教育 -> domestic", "excluded": []}
    return {"name": "cloud", "confidence": 0.5, "probabilities": {"cloud": 0.5}, "note": "降级：默认 -> cloud", "excluded": []}


def _deterministic_approach(task: str) -> dict:
    """任务类型关键词归类 + 梯子第一级。"""
    task_lower = task.lower()
    # 优先中文关键词，避免英文单词误触发
    if any(w in task_lower for w in ["源码", "代码", "函数", "类", "项目", "仓库", "repo", "github", "git", "实现", "怎么实现", "读源码", "看代码", "源码分析"]):
        tlabel, approach = "读源码/读项目", "single_file_fetch"
    elif any(w in task_lower for w in ["视频", "音频", "听", "看", "youtube", "bilibili", "字幕", "视频内容", "看视频"]):
        tlabel, approach = "看视频/听内容", "transcript_fetch"
    else:
        tlabel, approach = "信息调查", "web_search"
    return {"task_type": tlabel, "approach": approach, "confidence": 0.6, "probabilities": {approach: 0.6}, "ladder": [], "note": f"降级：关键词归类 {tlabel} -> {approach}"}


@mcp.tool(
    annotations={"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True,
                 "title": "decide（冻结·定位外）"},
    tags={"deprecated", "positioning-outside", "reference-only"},
    meta={"deprecated": True, "positioning": "reference-only",
          "note": "定位外：路由三件套已冻结。结论只当参考，默认按 escalate 处理，不可作执行依据。"},
)
@_wrap("decide")
def decide(task: str, ctx: Context | None = None) -> str:
    """[冻结·定位外，结论不可作执行依据] 完整决策: 给任务描述, 返回推荐 agent + 节点 + 置信度 + 处置(auto/review/escalate)。

    2026-11-20 定版：Decision MCP 定位收敛为「选型裁决器」，只做 custom_decide 三模式。
    本工具代码保留可调，但结论只当参考，默认按 escalate 处理，不许当定论执行；名册与节点同步摘除维护义务。

    例: decide("学生数学作业有道应用题不会做")
    """
    task = task.strip()
    if not task:
        return json.dumps({"error": "task 为空"}, ensure_ascii=False)
    try:
        feats, thresholds = _features(task)
        agent = _pick_agent(task, feats)
        node = _pick_node(task, feats)
        conf = min(agent["confidence"], node["confidence"])
        action = _gate(conf, thresholds)
        return json.dumps({
            "task": task[:200],
            "features": feats,
            "agent": agent,
            "node": node,
            "confidence": round(conf, 3),
            "action": action,
            "action_meaning": _action_meaning(action),
        }, ensure_ascii=False)
    except BackendUnavailable as e:
        # 降级路径
        feats, thresholds = _deterministic_features(task)
        agent = _deterministic_agent(task, feats)
        node = _deterministic_node(task, feats)
        conf = min(agent["confidence"], node["confidence"])
        action = _gate(conf, thresholds)
        return json.dumps({
            "task": task[:200],
            "features": feats,
            "agent": agent,
            "node": node,
            "confidence": round(conf, 3),
            "action": action,
            "action_meaning": _action_meaning(action),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
        }, ensure_ascii=False)


@mcp.tool(
    annotations={"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True,
                 "title": "route_agent（冻结·定位外）"},
    tags={"deprecated", "positioning-outside", "reference-only"},
    meta={"deprecated": True, "positioning": "reference-only",
          "note": "定位外：路由三件套已冻结。结论只当参考，默认按 escalate 处理，不可作执行依据。"},
)
@_wrap("route_agent")
def route_agent(task: str, ctx: Context | None = None) -> str:
    """[冻结·定位外，结论不可作执行依据] 只做 agent 路由: 返回推荐 agent + 置信度 + 处置建议。

    2026-11-20 定版：Decision MCP 定位收敛为「选型裁决器」，只做 custom_decide 三模式。
    本工具代码保留可调，但结论只当参考，默认按 escalate 处理，不许当定论执行；名册与节点同步摘除维护义务。
    """
    task = task.strip()
    if not task:
        return json.dumps({"error": "task 为空"}, ensure_ascii=False)
    try:
        feats, thresholds = _features(task)
        agent = _pick_agent(task, feats)
        action = _gate(agent["confidence"], thresholds)
        return json.dumps({"task": task[:200], "features": feats, "agent": agent,
                           "action": action, "action_meaning": _action_meaning(action)}, ensure_ascii=False)
    except BackendUnavailable as e:
        feats, thresholds = _deterministic_features(task)
        agent = _deterministic_agent(task, feats)
        action = _gate(agent["confidence"], thresholds)
        return json.dumps({
            "task": task[:200], "features": feats, "agent": agent,
            "action": action, "action_meaning": _action_meaning(action),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
        }, ensure_ascii=False)


@mcp.tool(
    annotations={"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True,
                 "title": "place_node（冻结·定位外）"},
    tags={"deprecated", "positioning-outside", "reference-only"},
    meta={"deprecated": True, "positioning": "reference-only",
          "note": "定位外：路由三件套已冻结。结论只当参考，默认按 escalate 处理，不可作执行依据。"},
)
@_wrap("place_node")
def place_node(task: str, ctx: Context | None = None) -> str:
    """[冻结·定位外，结论不可作执行依据] 只做节点放置: 返回推荐节点 + 置信度 + 被排除的节点及原因。

    2026-11-20 定版：Decision MCP 定位收敛为「选型裁决器」，只做 custom_decide 三模式。
    本工具代码保留可调，但结论只当参考，默认按 escalate 处理，不许当定论执行；名册与节点同步摘除维护义务。
    """
    task = task.strip()
    if not task:
        return json.dumps({"error": "task 为空"}, ensure_ascii=False)
    try:
        feats, thresholds = _features(task)
        node = _pick_node(task, feats)
        action = _gate(node["confidence"], thresholds)
        return json.dumps({"task": task[:200], "features": feats, "node": node,
                           "action": action, "action_meaning": _action_meaning(action)}, ensure_ascii=False)
    except BackendUnavailable as e:
        feats, thresholds = _deterministic_features(task)
        node = _deterministic_node(task, feats)
        action = _gate(node["confidence"], thresholds)
        return json.dumps({
            "task": task[:200], "features": feats, "node": node,
            "action": action, "action_meaning": _action_meaning(action),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
        }, ensure_ascii=False)


@mcp.tool(
    annotations={"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True,
                 "title": "choose_approach（冻结·定位外）"},
    tags={"deprecated", "positioning-outside", "reference-only"},
    meta={"deprecated": True, "positioning": "reference-only",
          "note": "定位外：路由三件套已冻结。结论只当参考，默认按 escalate 处理，不可作执行依据。"},
)
@_wrap("choose_approach")
def choose_approach(task: str, ctx: Context | None = None) -> str:
    """[冻结·定位外，结论不可作执行依据] 选工具/方案: 给任务描述, 先判任务类型(读源码/信息调查/看视频),
    再在该类型的"工具梯子"里选最合适的一级, 专治"总选最易上手"。

    2026-11-20 定版：Decision MCP 定位收敛为「选型裁决器」，只做 custom_decide 三模式。
    本工具代码保留可调，但结论只当参考，默认按 escalate 处理，不许当定论执行；名册与节点同步摘除维护义务。
    """

    task = task.strip()
    if not task:
        return json.dumps({"error": "task 为空"}, ensure_ascii=False)
    try:
        cfg = _load_yaml("approaches.yaml")
        types = cfg["task_types"]
        # step 1: 任务类型
        r = _call_chain(task, {"task_type": {
            "type": "choice",
            "instructions": "这个任务主要属于哪种类型？",
            "criteria": {t["key"]: t["label"] for t in types},
        }})
        tkey = _ans(_answers(r), "task_type").get("choice")
        tdef = next((t for t in types if t["key"] == tkey), None)
        if not tdef:
            return json.dumps({"task": task[:200], "action": "escalate",
                               "note": "任务类型无法归类, LLM 定方案"}, ensure_ascii=False)
        # step 2: 梯子选级
        r2 = _call_chain(f"任务: {task}\n任务类型: {tdef['label']}", {"approach": {
            "type": "choice",
            "instructions": "选最合适的一级。不要默认选最轻的：看 criteria 里什么情况下该用哪一级，按任务实际需要选。",
            "criteria": {o["name"]: o["criteria"] for o in tdef["options"]},
        }})
        a = _ans(_answers(r2), "approach")
        conf = round(_fnum(a.get("confidence"), 0), 3)
        _, thresholds = _features(task)
        action = _gate(conf, thresholds)
        return json.dumps({
            "task": task[:200],
            "task_type": tdef["label"],
            "approach": a.get("choice"),
            "confidence": conf,
            "probabilities": {k: round(_fnum(v), 3) for k, v in (a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}).items()},
            "ladder": [o["name"] for o in tdef["options"]],
            "action": action,
            "action_meaning": _action_meaning(action),
        }, ensure_ascii=False)
    except BackendUnavailable as e:
        det = _deterministic_approach(task)
        _, thresholds = _deterministic_features(task)
        action = _gate(det["confidence"], thresholds)
        return json.dumps({
            "task": task[:200],
            "task_type": det["task_type"],
            "approach": det["approach"],
            "confidence": det["confidence"],
            "probabilities": det["probabilities"],
            "ladder": det["ladder"],
            "action": action,
            "action_meaning": _action_meaning(action),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
            "note": det["note"],
        }, ensure_ascii=False)


# === edu 模式：教育决策专用（辅导点/计划结构/解题讲法/批改标准）===
# 与 tech 模式同构，差异只在三处：
#   1. risks 语义 = 学生理解门槛/误导风险（不是技术风险）
#   2. 后端 state 带固定教育上下文（学生受众原则）
#   3. 阈值走 edu_thresholds / edu_min_lead（默认 0.85/0.55/0.15）
EDU_CTX = ("教育决策上下文（固定）：面向学生呈现时语言必须通俗易懂、"
           "只说怎么做、不点名过错。")

def _edu_decide(question: str, options: list, thresholds: dict | None = None,
                context: str | None = None) -> dict:
    """教育决策专用：
    - options[].risks 必填（学生理解门槛/误导风险，落选理由由调用方写入）
    - 后端只做 choice 打分，服务端把落选项的 risks 透出为 rejected_reasons
    - 阈值：auto 0.85 / review 0.55（来自 task_features.yaml edu_thresholds，fallback 硬编码）
    - 二级门控：头两名概率差 < min_lead(0.15) 强制 review
    - 降级：后端故障 → choice=null + escalate + degraded
    """
    # 校验：至少 2 个选项、name/criteria/risks 非空
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError("options 必须是至少 2 个元素的列表")
    for opt in options:
        if not isinstance(opt, dict) or not opt.get("name") or not opt.get("criteria") or not opt.get("risks"):
            raise ValueError("edu 模式每个选项必须包含非空 name、criteria、risks")
    if len(options) > 8:
        import warnings
        warnings.warn(f"选项超过 8 个 ({len(options)})，后端判别力可能下降", RuntimeWarning)

    # thresholds：优先 task_features.yaml edu_thresholds，fallback 硬编码 0.85/0.55
    if thresholds is not None:
        if "auto" not in thresholds or "review" not in thresholds:
            raise ValueError("thresholds 必须同时包含 auto 和 review 两个键")
        thresh = {"auto": float(thresholds["auto"]), "review": float(thresholds["review"])}
    else:
        cfg = _load_yaml("task_features.yaml")
        thresh = cfg.get("edu_thresholds", {"auto": 0.85, "review": 0.55})

    # min_lead 二级门控（默认 0.15）
    min_lead = cfg.get("edu_min_lead", 0.15) if thresholds is None else 0.15

    # 后端 state：固定教育上下文 + 问题 + 调用方 context
    state = f"{EDU_CTX}\n决策问题: {question}\n{context or ''}".strip()

    # 后端 choice 问题
    criteria = {opt["name"]: opt["criteria"] for opt in options}
    try:
        r = _call_chain(state, {"choice": {
            "type": "choice",
            "instructions": "根据 criteria 选最适合学生的一项。优先学生能听懂、能执行、不打击信心的做法。",
            "criteria": criteria,
        }})
        a = _ans(_answers(r), "choice")
        choice = a.get("choice")
        confidence = round(_fnum(a.get("confidence"), 0), 3)
        probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
        probabilities = {k: round(_fnum(v), 3) for k, v in probs.items()}

        # rejected_reasons = 落选选项的 risks
        rejected_reasons = {}
        close_race = False
        if choice and probabilities:
            sorted_probs = sorted(probabilities.items(), key=lambda x: x[1], reverse=True)
            if len(sorted_probs) >= 2:
                # min_lead 门控：头两名太接近，结论不可 auto、也不应直接 escalate，强制 review
                close_race = sorted_probs[0][1] - sorted_probs[1][1] < min_lead

            for opt in options:
                if opt["name"] != choice:
                    rejected_reasons[opt["name"]] = opt["risks"]

        if thresholds is None:
            thresh = _backend_thresholds(thresh, "edu")
        action = _gate(confidence, thresh)
        if close_race:
            action = "review"
        return {
            "question": question[:200],
            "choice": choice,
            "confidence": confidence,
            "probabilities": probabilities,
            "action": action,
            "action_meaning": _action_meaning(action),
            "rejected_reasons": rejected_reasons,
        }
    except BackendUnavailable as e:
        # 降级：自定义选项不做关键词 fallback
        return {
            "question": question[:200],
            "choice": None,
            "confidence": 0.0,
            "probabilities": {},
            "action": "escalate",
            "action_meaning": _action_meaning("escalate"),
            "degraded": True,
            "degraded_reason": f"后端不可用: {e.reason}",
            "rejected_reasons": {},
        }


@mcp.tool()
@_wrap_custom("custom_decide")
def custom_decide(question: str, options: list, context: str | None = None,
                  thresholds: dict | None = None, mode: str = "general",
                  ctx: Context | None = None) -> str:
    """
    通用决策入口：给问题 + 选项列表（每项含 name + criteria），返回 choice/confidence/probabilities/action。

    例: custom_decide(
            "用哪个向量库？",
            [{"name": "Chroma", "criteria": "本地嵌入、小数据量、零依赖"},
             {"name": "Qdrant", "criteria": "生产级、过滤、水平扩展"},
             {"name": "Weaviate", "criteria": "GraphQL、模块化、混合检索"}]
        )

    关键点：
    - mode="general"（默认）：复用 _choice_decide，阈值门控/降级/日志与四大旧工具完全一致
    - mode="tech"：技术选型专用，走 _tech_decide
    - mode="edu"：教育决策专用（辅导点/计划结构/解题讲法/批改标准），走 _edu_decide
        * options[].risks 必填（语义：学生理解门槛/误导风险）
        * 阈值：auto 0.85 / review 0.55（来自 task_features.yaml edu_thresholds）
        * 二级门控：头两名概率差 < 0.15 强制 review
        * 返回额外字段：rejected_reasons（落选选项的 risks）
    - 校验：≥2 选项、非空 criteria、thresholds 传则全、>8 选项警告
    - tech/edu 模式额外校验：非空 risks
    - 后端 state: "决策问题: {question}\n{context}"
    - 降级：choice=null, action=escalate, degraded=true，不做关键词 fallback
    """
    if mode not in ("general", "tech", "edu"):
        return json.dumps({"error": f"mode 必须是 'general'、'tech' 或 'edu'，收到: {mode}"}, ensure_ascii=False)

    try:
        if mode == "tech":
            res = _tech_decide(question, options, thresholds, context)
        elif mode == "edu":
            res = _edu_decide(question, options, thresholds, context)
        else:
            res = _choice_decide(question, options, thresholds, context)
        res["mode"] = mode
        return json.dumps(res, ensure_ascii=False)
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


@mcp.tool(
    annotations={"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True},
    meta={"positioning": "service-self-check",
          "note": "服务自检，非决策面：只查进程/后端连通/配置在位。名册与 node_status 已随路由冻结退役，"
                  "其结果只作参考信息，不参与 ok 判定、不作为健康指标。"},
)
def decision_health() -> str:
    """服务自检：各后端 key 在位 + backend_ping。key 不会出现在输出里。

    2026-11-20 定版后口径：名册类检查（agents/nodes/task_features/approaches.yaml）与
    node_status 已随路由冻结退役，只报 frozen/info 参考信息，**不再影响 ok 判定**——
    报 ok 不代表路由面有效，避免 stale 长期报警误导调用方。
    ok 只认默认后端：默认后端 key 在位且 backend_ping ok 才 ok；其他后端只报状态、不拉低 ok。
    """
    out = {"ok": True, "checks": {}}
    cfg = _load_backends()
    default = cfg.get("default_backend")
    per = {}
    for name, entry in (cfg.get("backends") or {}).items():
        b: dict = {}
        spec = (entry.get("api_key_from") or "none").strip()
        if spec == "none":
            b["key"] = "not-needed"
        else:
            b["key"] = "found" if _load_backend_key(name, entry) else "missing"
        if b["key"] == "missing":
            b["ping"] = "skipped: key missing"
        else:
            try:
                r = _call_backend(name, "健康检查", {"ping": {"type": "noul", "instructions": "这是一条健康检查吗？",
                                          "criteria": {"true": "是健康检查", "false": "不是"}}}, timeout=10)
                a = _ans(_answers(r), "ping")
                noul = a.get("noul")
                b["ping"] = f"ok (noul={noul})" if isinstance(noul, (int, float)) else "fail: ping 答案缺 noul"
            except Exception as e:
                b["ping"] = f"fail: {e}"
        per[name] = b
    out["checks"]["backends"] = per
    out["checks"]["default_backend"] = default
    dflt = per.get(default or "")
    if dflt is None:
        out["ok"] = False
        out["checks"]["backend_ping"] = f"fail: 未知默认后端 {default!r}"
    else:
        out["checks"]["backend_ping"] = f"{default}: {dflt.get('ping')}"
        if dflt.get("key") == "missing":
            out["ok"] = False
        elif not str(dflt.get("ping", "")).startswith("ok"):
            out["ok"] = False
    # 名册：路由冻结后摘除维护义务，只作参考信息，永不拉低 ok
    for name in ("agents.yaml", "nodes.yaml", "task_features.yaml", "approaches.yaml"):
        try:
            d = _load_yaml(name)
            n = len(d.get("agents") or d.get("nodes") or d.get("features") or [])
            out["checks"][name] = {"frozen": True, "info": f"{n} 条"}
        except Exception as e:
            out["checks"][name] = {"frozen": True, "info": f"bad: {e}"}
    # node_status：2026-11-20 起同步已退役，只保留历史快照供参考，不作健康指标
    st = _node_status()
    meta = st.pop("_meta", {})
    out["checks"]["node_status"] = {"frozen": True, "info": meta,
                                    "nodes_seen": [k for k in st
                                                   if isinstance(st[k], dict) and st[k].get("ok")]}
    return json.dumps(out, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="http",
            host=os.environ.get("DECISION_MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("DECISION_MCP_PORT", "3120")))
