#!/usr/bin/env python3
"""backend_switch_test.py — 后端切换测试（Phase 3 清单第 8 项后半）。

三种坏情况都不炸服务：
  1. 配错后端：default_backend 指到不存在的名字、fallback 链里全是坏名字
  2. 后端挂了：主后端地址指到没人听的端口（连接拒绝）
  3. key 缺失：api_key_from 指到不存在的环境变量 / key 文件

每例都断言：返回合法 JSON、action == escalate、degraded == True、无异常抛出；
有活兜底（dots）时则断言 fallback 接住：choice 非空、backend == "dots"、fallback_used == True。

带 b 的三例（1b/2b/3b）需要本机 127.0.0.1:8788 有活的生成式兜底服务（见 backends.yaml
的 dots 一节）；没部署时自动跳过（⏭️ SKIP），不算失败——服务本身仍会正确降级 escalate。
想跑全 9 例，先起一个 OpenAI 式 /v1/chat/completions 服务在 :8788。

用法（在仓库目录下）:
    .venv/bin/python backend_switch_test.py

只影响本进程：改 SINAN_BACKENDS_FILE / SINAN_FORCE_BACKENDS、用完恢复；不碰生产 :3120。
决策日志写进 .golden-log，不污染生产 decision-log。
"""
import json
import os
import socket
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import importlib.util
spec = importlib.util.spec_from_file_location("srv", os.path.join(HERE, "server.py"))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)
srv.DECISION_LOG_DIR = os.path.join(HERE, ".golden-log")

def _custom():
    return json.loads(srv.custom_decide(QUESTION, OPTIONS))


def _dots_alive():
    """本机 dots 兜底服务（127.0.0.1:8788）在听吗？1b/2b/3b 依赖它。"""
    try:
        with socket.create_connection(("127.0.0.1", 8788), timeout=1):
            return True
    except OSError:
        return False


QUESTION = "用哪个向量库？"
OPTIONS = [
    {"name": "Chroma", "criteria": "本地嵌入、小数据量、零依赖"},
    {"name": "Qdrant", "criteria": "生产级、过滤、水平扩展"},
]


def _health():
    return json.loads(srv.decision_health())


class Cfg:
    """with 块里换一份 backends.yaml，退出恢复原配置。"""

    def __init__(self, yaml_text=None):
        self.yaml_text = yaml_text
        self._old_file = os.environ.get("SINAN_BACKENDS_FILE")
        self._old_force = os.environ.get("SINAN_FORCE_BACKENDS")
        self._tmp = None

    def __enter__(self):
        if self.yaml_text is None:
            os.environ.pop("SINAN_BACKENDS_FILE", None)
        else:
            fd, path = tempfile.mkstemp(suffix=".yaml", prefix="sinan-test-backends-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(self.yaml_text)
            self._tmp = path
            os.environ["SINAN_BACKENDS_FILE"] = path
        srv._reload_backends()
        return self

    def __exit__(self, *exc):
        if self._tmp:
            try:
                os.remove(self._tmp)
            except OSError:
                pass
        if self._old_file is None:
            os.environ.pop("SINAN_BACKENDS_FILE", None)
        else:
            os.environ["SINAN_BACKENDS_FILE"] = self._old_file
        if self._old_force is None:
            os.environ.pop("SINAN_FORCE_BACKENDS", None)
        else:
            os.environ["SINAN_FORCE_BACKENDS"] = self._old_force
        srv._reload_backends()
        return False


DOTS_OK = """default_backend: dots
fallback_chain: [dots]
backends:
  dots:
    type: chat
    base_url: http://127.0.0.1:8788/v1/chat/completions
    model: deepseek-v4-flash
    api_key_from: none
    timeout_s: 60
    max_conf: 0.8
    noul_lo: 0.2
    noul_hi: 0.8
"""

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


@case("1.配错后端名：default 指到不存在的名字，链里只有它 → 降级 escalate，不炸")
def _():
    with Cfg("""default_backend: nope
fallback_chain: [nope]
backends:
  nope:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: nope
    api_key_from: none
    timeout_s: 5
"""):
        r = _custom()
        assert r.get("action") == "escalate", r
        assert r.get("degraded") is True, r
        assert r.get("choice") is None, r


@case("1b.配错后端名：链里有活兜底 dots → dots 接住，backend=dots")
def _():
    with Cfg("""default_backend: nope
fallback_chain: [nope, dots]
backends:
  nope:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: nope
    api_key_from: none
    timeout_s: 5
  dots:
    type: chat
    base_url: http://127.0.0.1:8788/v1/chat/completions
    model: deepseek-v4-flash
    api_key_from: none
    timeout_s: 60
    max_conf: 0.8
    noul_lo: 0.2
    noul_hi: 0.8
"""):
        r = _custom()
        assert r.get("backend") == "dots", r
        assert r.get("fallback_used") is True, r
        assert r.get("choice") in ("Chroma", "Qdrant"), r
        assert r.get("degraded") is not True, r


@case("2.后端挂了：主后端指到没人听的端口，链里只有它 → 降级 escalate，不炸")
def _():
    with Cfg("""default_backend: jev
fallback_chain: [jev]
backends:
  jev:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: jev-latest
    api_key_from: none
    timeout_s: 5
"""):
        r = _custom()
        assert r.get("action") == "escalate", r
        assert r.get("degraded") is True, r
        assert r.get("choice") is None, r


@case("2b.后端挂了：链里有活兜底 dots → dots 接住")
def _():
    with Cfg("""default_backend: jev
fallback_chain: [jev, dots]
backends:
  jev:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: jev-latest
    api_key_from: none
    timeout_s: 5
  dots:
    type: chat
    base_url: http://127.0.0.1:8788/v1/chat/completions
    model: deepseek-v4-flash
    api_key_from: none
    timeout_s: 60
    max_conf: 0.8
    noul_lo: 0.2
    noul_hi: 0.8
"""):
        r = _custom()
        assert r.get("backend") == "dots", r
        assert r.get("fallback_used") is True, r
        assert r.get("choice") in ("Chroma", "Qdrant"), r


@case("3.key 缺失：api_key_from 指到不存在的环境变量，链里只有它 → 降级 escalate，不炸")
def _():
    with Cfg("""default_backend: jev
fallback_chain: [jev]
backends:
  jev:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: jev-latest
    api_key_from: env:SINAN_NO_SUCH_KEY_12345
    timeout_s: 5
"""):
        r = _custom()
        assert r.get("action") == "escalate", r
        assert r.get("degraded") is True, r
        assert r.get("choice") is None, r


@case("3b.key 缺失：链里有活兜底 dots → dots 接住（缺 key 只标该后端不可用）")
def _():
    with Cfg("""default_backend: jev
fallback_chain: [jev, dots]
backends:
  jev:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: jev-latest
    api_key_from: env:SINAN_NO_SUCH_KEY_12345
    timeout_s: 5
  dots:
    type: chat
    base_url: http://127.0.0.1:8788/v1/chat/completions
    model: deepseek-v4-flash
    api_key_from: none
    timeout_s: 60
    max_conf: 0.8
    noul_lo: 0.2
    noul_hi: 0.8
"""):
        r = _custom()
        assert r.get("backend") == "dots", r
        assert r.get("fallback_used") is True, r


@case("4.配置文件缺失：SINAN_BACKENDS_FILE 指到不存在的文件 → 内置配置顶着，服务照常（走 dots 兜底）")
def _():
    with Cfg(None):
        os.environ["SINAN_BACKENDS_FILE"] = "/nonexistent/sinan-backends.yaml"
        srv._reload_backends()
        r = _custom()
        assert r.get("backend") == "dots" or r.get("degraded") is True, r
        assert "choice" in r, r


@case("5.health：key 缺失的配置下 decision_health 返回合法 JSON、ok=False，不抛错")
def _():
    with Cfg("""default_backend: jev
fallback_chain: [jev]
backends:
  jev:
    type: systemone
    base_url: http://127.0.0.1:9/v1/systemone
    model: jev-latest
    api_key_from: env:SINAN_NO_SUCH_KEY_12345
    timeout_s: 5
"""):
        h = _health()
        assert h.get("ok") is False, h
        assert h["checks"]["backends"]["jev"]["key"] == "missing", h
        assert "backend_ping" in h["checks"], h


@case("6.现行配置：默认后端仍是 jev、fallback 链含 dots（评测前默认后端不动）")
def _():
    cfg = srv._load_backends()
    assert cfg.get("default_backend") == "jev", cfg
    assert "dots" in (cfg.get("fallback_chain") or []), cfg


def main():
    print(f"后端切换测试：{len(CASES)} 例\n" + "=" * 78)
    npass = 0
    nskip = 0
    dots = _dots_alive()
    for name, fn in CASES:
        if "dots 接住" in name and not dots:
            nskip += 1
            print(f"⏭️ {name}（跳过：本机 127.0.0.1:8788 无活兜底服务，降级路径已由同号主例覆盖）")
            continue
        try:
            fn()
            npass += 1
            print(f"✅ {name}")
        except Exception as e:
            print(f"❌ {name}\n     {type(e).__name__}: {e}")
    print("=" * 78)
    print(f"  总计      {npass}/{len(CASES)}（跳过 {nskip} 例）")
    return 0 if npass + nskip == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
