"""防漂移门禁(FoxClaw 架构宪章 §6,机器层防线)。

宪章:snowserve/docs/FoxClaw-架构宪章.md。本文件把宪章里能自动验证的部分
钉成测试,三层中最容易漏的两层:

- 默认值快照:治理开关 opt-in → default-on 的悄悄漂移(Hestia 化最常见入口)。
  改默认值必须有意更新本快照并在提交信息里写理由。
- 冷启动回归(D01/D06):清空全部治理开关后,Local 核心路径仍完整可用 ——
  Serve/守门人/Broker 不是核心功能的强制依赖。
- import 门禁(F08):企业侧命名空间/重框架依赖不得进入 foxclaw。

 drift 判定问题:这是在增强个人智能体的能力,还是在增强管理个人智能体的
平台的能力?测试红 = 你正在做后者。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 治理开关清单:个人模式(全部关闭)必须与宪章 §0 定位一致。
# 值 = 期望的默认语义。新增治理开关时必须在此登记,否则快照测试失败。
_GOVERNANCE_SWITCHES = [
    # (env 变量, 默认值, 所在文件, 个人模式语义)
    ("FOXCLAW_GUARDIAN", "0", "foxclaw/__init__.py",
     "守门人进程默认关闭,动作裁决走进程内路径"),
    ("FOXCLAW_CREDENTIAL_BROKER", "", "foxclaw/security/broker_runtime.py",
     "凭证隔离/Broker/聊天代理默认关闭,生产路径零行为变化"),
    ("FOXCLAW_BROWSER_GUARD_REQUESTS", "1", "foxclaw/browser/driver/playwright_driver.py",
     "请求守卫默认开启(保护性默认,非治理面 —— 记录在案防止反向漂移)"),
    # FOXCLAW_ALLOW_OBF_SECRETS 迁移阀门已删除(2026-11-29,§8.2 收尾):
    # headless 安全存储路径(加密文件 Vault)落地,§3.2 无例外条款。
    # FOXCLAW_CRED_VAULT_KEY 是部署注入的主密钥(非治理开关),不入快照。
]

# 企业侧命名空间/重框架依赖:出现即为架构违例(F08)。按需扩充。
_FORBIDDEN_IMPORT_ROOTS = [
    "snowserve",      # 企业侧治理本体(双模的 Serve 侧),foxclaw 只允许薄 client 且经懒加载的独立实现
    "kubernetes",     # 企业基础设施
    "celery",         # 企业任务调度
    "ldap",           # 企业目录服务
]


def _pkg_root() -> Path:
    return _PROJECT_ROOT / "foxclaw"


# ── 默认值快照(宪章 §6 第一道) ───────────────────────────────────────────


def test_governance_switch_defaults_snapshot():
    """治理开关默认值快照:任何默认值变化都必须有意更新此快照。"""
    for env, default, rel, why in _GOVERNANCE_SWITCHES:
        src = (_PROJECT_ROOT / rel).read_text(encoding="utf-8")
        # 匹配 os.environ.get("ENV", "<default>") 的字面默认值
        pat = re.compile(
            r'environ\.get\(\s*"' + re.escape(env) + r'"\s*,\s*'
            r'(?:f?")([^"]*)("|\'|\))')
        m = pat.search(src)
        assert m is not None, f"{env} 的读取点在 {rel} 中找不到 —— 若移除了该开关,须同步更新宪章与本快照"
        assert m.group(1) == default, (
            f"治理开关 {env} 默认值漂移: 期望 {default!r}, 实际 {m.group(1)!r}。\n"
            f"语义: {why}\n"
            f"若是深思熟虑的有意变更,更新 test_drift_guards.py 快照并在提交信息说明理由;"
            f"否则改回(宪章红线:不能为治理而削弱 Local)。")


def test_broker_disabled_by_default(monkeypatch):
    from foxclaw.security import broker_runtime

    monkeypatch.delenv("FOXCLAW_CREDENTIAL_BROKER", raising=False)
    assert broker_runtime.broker_enabled() is False


# ── 冷启动回归(D01/D06:Local 不依赖 Serve/守门人/Broker) ────────────────


def test_local_cold_start_without_governance(monkeypatch):
    """清空全部治理开关 = 模拟未做任何企业接入的个人设备:核心路径完整可用。"""
    from foxclaw.core.model_router import ModelRouter
    from foxclaw.security import broker_runtime

    for env, _d, _f, _w in _GOVERNANCE_SWITCHES:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("FOXCLAW_GUARDIAN_SECRETS", raising=False)
    monkeypatch.delenv("FOXCLAW_GUARDIAN_MCP_SERVERS", raising=False)

    assert broker_runtime.broker_enabled() is False
    router = ModelRouter()  # 冷启动:provider 探测/客户端装配不触碰 Serve/Broker/守门人
    assert router.provider, "冷启动必须能探测出可用 provider(无外部服务依赖)"
    # 客户端装配可以失败(没配 key),但不允许抛治理类异常
    try:
        router._init_client()
    except Exception as e:  # pragma: no cover - 仅治理依赖会走到这里
        pytest.fail(f"冷启动客户端装配被非配置因素阻断: {e}")


# ── import 门禁(F08:不依赖组织/租户/企业侧命名空间) ─────────────────────


def _iter_py_files():
    yield from (_pkg_root().rglob("*.py"))


def test_no_enterprise_namespace_imports():
    """foxclaw 核心不得 import 企业侧命名空间(D01 的静态形态)。

    Serve 接入(G3)应做成:foxclaw 侧独立薄 client + 懒加载,或经 HTTP 边界,
    而不是把 snowserve 包作为依赖引入。
    """
    offenders = []
    for py in _iter_py_files():
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                # 相对导入(level>0)属于包内,跳过;绝对导入取顶层命名空间
                roots = [node.module.split(".")[0]] if (node.module and node.level == 0) else []
            else:
                continue
            for root in roots:
                if root.lower() in _FORBIDDEN_IMPORT_ROOTS:
                    offenders.append(f"{py.relative_to(_PROJECT_ROOT)}: {root}")
    assert not offenders, (
        "发现企业侧命名空间 import(架构宪章 §2/红线三): "
        + ", ".join(offenders))


# ── G4 边界门禁(Browser/Desktop Worker 面不触碰凭证面;T12/D03 配套) ────────

# 凭证面模块:Browser/Desktop Worker 面出现任一 import 即为违例(G4 工作项 3/4)。
# 凭证读取集中在 skill/broker/sentinel 路径;Worker 面只有动作语义,没有凭证语义。
_CREDENTIAL_FACE_MODULES = ("foxclaw.core.secrets", "foxclaw.security")


def _resolved_module(node) -> list[str]:
    """把 import 解析成 foxclaw 根绝对模块名(相对导入按 foxclaw.<plane> 下解析)。"""
    out: list[str] = []
    if isinstance(node, ast.Import):
        out.extend(a.name for a in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module:
        full = f"foxclaw.{node.module}" if node.level else node.module
        out.append(full)
    return out


def test_worker_planes_never_import_credential_face():
    """G4 工作项 3/4:browser/desktop Worker 面不得 import 凭证面。

    凭证语义(密钥加载/Vault/Broker)只存在于 skill/sentinel/broker 路径;
    Worker 面引入凭证语义 = 凭证泄漏面扩大,必须先过评审并同步宪章。
    """
    offenders: list[str] = []
    for plane in ("browser", "desktop"):
        for py in (_pkg_root() / plane).rglob("*.py"):
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                for mod in _resolved_module(node):
                    if mod in _CREDENTIAL_FACE_MODULES or mod.startswith(
                            tuple(f"{m}." for m in _CREDENTIAL_FACE_MODULES)):
                        offenders.append(
                            f"{py.relative_to(_PROJECT_ROOT)}: {mod}")
    assert not offenders, "Worker 面出现凭证面 import(G4 边界): " + ", ".join(offenders)


def test_browser_driver_never_attaches_persistent_profile():
    """G4 工作项 1/2 + 验收「Agent 无法导出浏览器 Cookie」的结构性依据。

    Browser 只用 chromium.launch 临时实例:无 user_data_dir(不指向用户 profile)、
    无 CDP 直连、无 storage_state 导出。出现任一字符串 = 引入持久会话/导出面。
    """
    banned = ("user_data_dir", "connect_over_cdp", "--remote-debugging-port",
              "storage_state")
    hits: list[str] = []
    for py in (_pkg_root() / "browser").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        for token in banned:
            if token in src:
                hits.append(f"{py.relative_to(_PROJECT_ROOT)}: {token}")
    assert not hits, "浏览器面出现持久会话/导出能力(G4 边界): " + ", ".join(hits)


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))
