"""
用 FastAPI TestClient 在同进程内验证 API 端点。
直接使用 ASGI 传输层。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import os
import tempfile
import json
from fastapi.testclient import TestClient


def show(title, data, limit=None):
    print(f"\n【{title}】")
    s = json.dumps(data, ensure_ascii=False, indent=2)
    if limit:
        s = "\n".join(s.splitlines()[:limit])
    print(s)


def test_api():
    os.environ["FOXCLAW_SHADOW_ROUNDS"] = "6"
    os.environ["FOXCLAW_DATA_DIR"] = tempfile.mkdtemp(prefix="foxclaw_test_")
    from foxclaw.api import app

    with TestClient(app) as c:
        print("="*64)
        print("FOXCLAW · API 端到端验证 (ASGI TestClient)")
        print("="*64)

        r = c.get("/api/status")
        print(f"\n[GET /api/status] HTTP {r.status_code}")
        data = r.json()
        for aid, s in data.items():
            tc = s["thought_chain"]
            print(f"  {aid:<12} 节点={tc['total_nodes']:<3} shadow={s['harness']['shadow_mode']}")

        print("\n[POST /api/task] 连发 7 个财务任务触发校准")
        for i, t in enumerate(["分析支出","制定预算","评估风险","季度报告","追踪消费","明年规划","同期对比"], 1):
            r = c.post("/api/task", json={"task": t, "agent_id": "finance"})
            d = r.json()
            err = d.get("error", "ok")
            print(f"  [{i}] {t} → HTTP {r.status_code} · {err}")

        r = c.get("/api/harness/finance/status")
        show("GET /api/harness/finance/status", r.json())

        r = c.get("/api/thoughtchain/finance/chain")
        nodes = r.json()["nodes"]
        print(f"\n[GET /api/thoughtchain/finance/chain] HTTP {r.status_code} · {len(nodes)} 节点")
        for n in nodes[-5:]:
            print(f"  {n['type']:<16} {n['harness_status']:<9} "
                  f"conf={n['conf']:.2f} Δ={n.get('harness_delta') or 0:.3f}")

        r = c.get("/api/thoughtchain/finance/trend?limit=10")
        trend = r.json()["trend"]
        print(f"\n[GET .../trend] {len(trend)} 数据点 · Δ 序列:")
        print("  " + " ".join(f"{t['delta']:.2f}" for t in trend[:10]))

        r = c.get("/api/harness/finance/policy")
        pol = r.json()
        print(f"\n[GET /api/harness/finance/policy] v{pol['version']} · "
              f"{len(pol.get('rules',[]))} 规则")

        r = c.get("/api/preferences")
        assert r.status_code == 200 and "preferences" in r.json(), r.text
        r = c.delete("/api/preferences/nonexistent_id")
        assert r.status_code == 200 and r.json().get("ok") is False, r.text
        print("\n[GET/DELETE /api/preferences] 列出+删除通路 ok")

        r = c.put("/api/profile", json={"nickname": "  snow  "})
        assert r.status_code == 200 and r.json().get("nickname") == "snow", r.text
        r = c.get("/api/profile")
        assert r.json().get("nickname") == "snow", r.text
        c.put("/api/profile", json={"nickname": "snow2"})
        r = c.get("/api/preferences")
        nicks = [p["content"] for p in r.json()["preferences"] if "称呼我为" in p["content"]]
        assert nicks == ["用户偏好:称呼我为 snow2"], nicks
        print("\n[GET/PUT /api/profile] 称呼写入/读回/替换 ok")

        r = c.get("/api/system/info")
        info = r.json()
        assert r.status_code == 200 and "update" in info, r.text
        up = info["update"]
        assert {"enabled", "current", "latest", "update_available"} <= set(up), up
        assert up["enabled"] is False and up["update_available"] is False, up
        print("\n[GET /api/system/info] update 字段存在,默认关闭")

        print("\n" + "="*64)
        print("✓ API 端到端验证完成 · 所有端点返回真实数据")
        print("="*64)


def test_execution_mode_endpoint(monkeypatch):
    """P5-4：运行时切换端点双人确认、管理员 token fail-closed。"""
    from foxclaw.api import app

    monkeypatch.delenv("FOXCLAW_API_KEY", raising=False)
    monkeypatch.delenv("FOXCLAW_ADMIN_TOKEN", raising=False)
    payload = {"mode": "local", "reason": "演练",
               "actor": "admin:a", "confirm_actor": "admin:b"}
    with TestClient(app) as client:
        current = client.get("/api/execution-mode")
        assert current.status_code == 200
        assert current.json()["allowed_modes"] == ["local", "serve", "auto"]
        assert client.post("/api/execution-mode", json=payload).status_code == 403

        monkeypatch.setenv("FOXCLAW_ADMIN_TOKEN", "admin-secret")
        headers = {"X-FoxClaw-Admin-Token": "admin-secret"}
        assert client.post("/api/execution-mode", json=payload,
                           headers={"X-FoxClaw-Admin-Token": "wrong"}).status_code == 403
        bad = client.post("/api/execution-mode",
                          json={**payload, "confirm_actor": "admin:a"},
                          headers=headers)
        assert bad.status_code == 400
        switched = client.post("/api/execution-mode", json=payload, headers=headers)
        assert switched.status_code == 200
        body = switched.json()
        assert body["mode"] == "local" and body["restart_required"] is False
        assert client.get("/api/execution-mode").json()["mode"] == "local"


if __name__ == "__main__":
    test_api()
