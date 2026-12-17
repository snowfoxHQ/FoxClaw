"""有界快速决策层（Decider）：只回答结构化小问题，不生成计划、不执行动作。

所有问题都有固定答案集合；模型后端失败、超时或返回非法答案一律 fail-closed。
本地启发式覆盖风险/完整度/过期判断；完成判断默认 unknown，终局仍只由 finish_gate 决定。
"""
from __future__ import annotations

import re

QUESTIONS = ("addressed", "complete", "risk", "stale", "done")

_ALLOWED = {
    "addressed": frozenset({"yes", "no", "uncertain"}),
    "complete": frozenset({"wait", "ready"}),
    "risk": frozenset({"low", "medium", "high"}),
    "stale": frozenset({"fresh", "stale"}),
    "done": frozenset({"done", "not_done", "unknown"}),
}

_FAIL_CLOSED = {
    "addressed": "uncertain",
    "complete": "wait",
    "risk": "high",
    "stale": "stale",
    "done": "unknown",
}

_HIGH_RISK = re.compile(
    r"付款|支付|转账|删除|清空|覆盖|替换|提交订单|下单|汇款|充值|购买|发送|提交|"
    r"格式化|密码|凭据|凭证|安装|卸载|退出|"
    r"password|credential|pay|delete|remove|send|submit|purchase|format",
    re.I)
_LOW_RISK = re.compile(
    r"滚动|翻页|查找|查询|读取|查看|浏览|下拉|上滑|搜索|定位|"
    r"scroll|find|read|search|wait|done",
    re.I)
_MEDIUM_ACTIONS = re.compile(
    r"^(mouse:click|mouse:right_click|mouse:double_click|mouse:move|mouse:drag|"
    r"mouse:scroll|keyboard:type|keyboard:press|keyboard:hotkey|window:focus|"
    r"ui:invoke|ui:set_value|ui:select|ui:toggle|ui:expand|ui:collapse|ui:click|"
    r"ui:locate|type|click|double_click|drag|press|scroll|find)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?。！？]\s*$")


class CuaDecider:
    """结构化问题判断器；backend(question, payload) 可选，必须返回允许答案之一。"""

    def __init__(self, *, backend=None):
        self._backend = backend

    def ask(self, question: str, payload: dict | None = None) -> dict:
        q = str(question or "")
        if q not in _ALLOWED:
            return {"question": q, "answer": "unknown", "reason": "未知问题",
                    "source": "decider", "fail_closed": True}
        if self._backend is not None:
            try:
                raw = self._backend(q, dict(payload or {}))
                ans = raw.get("answer") if isinstance(raw, dict) else raw
                ans = str(ans or "").strip().lower()
                if ans in _ALLOWED[q]:
                    return {"question": q, "answer": ans, "reason": "backend",
                            "source": "model", "fail_closed": False}
            except Exception as e:
                return {"question": q, "answer": _FAIL_CLOSED[q],
                        "reason": f"backend error: {type(e).__name__}",
                        "source": "decider", "fail_closed": True}
            return {"question": q, "answer": _FAIL_CLOSED[q],
                    "reason": "backend 返回非法答案", "source": "decider",
                    "fail_closed": True}
        return self._heuristic(q, dict(payload or {}))

    def _heuristic(self, q: str, payload: dict) -> dict:
        if q == "addressed":
            text = str(payload.get("text") or "").strip().lower()
            goal = str(payload.get("task") or "").strip().lower()
            if not text or not goal:
                ans, why = "uncertain", "缺少文本或任务目标"
            else:
                toks = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text))
                goal_toks = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", goal))
                common = toks & goal_toks
                if not common:
                    ans, why = "no", "与任务目标无重叠"
                elif len(common) >= 2 or len(text) >= 4:
                    ans, why = "yes", "与任务目标重叠"
                else:
                    ans, why = "uncertain", "重叠不足"
        elif q == "complete":
            text = str(payload.get("text") or "").strip()
            if not text:
                ans, why = "wait", "空文本"
            elif _SENTENCE_END.search(text):
                ans, why = "ready", "句末标点"
            else:
                ans, why = "wait", "未见完整句末"
        elif q == "risk":
            text = str(payload.get("text") or payload.get("action") or "")
            if _HIGH_RISK.search(text):
                ans, why = "high", "命中高风险词"
            elif _LOW_RISK.search(text) or text.startswith("scroll"):
                ans, why = "low", "命中低风险词"
            elif _MEDIUM_ACTIONS.search(text.strip()):
                ans, why = "medium", "普通交互动作"
            else:
                ans, why = "high", "无法判为低/中风险"
        elif q == "stale":
            plan = str(payload.get("plan_frame_id") or "")
            cur = str(payload.get("current_frame_id") or "")
            if not plan or not cur:
                ans, why = "stale", "缺少计划帧或当前帧"
            elif plan != cur or bool(payload.get("page_changed")):
                ans, why = "stale", "帧/页面已变化"
            else:
                ans, why = "fresh", "帧未变化"
        else:
            ans, why = "unknown", "完成候选仅由模型/外部给出"
        return {"question": q, "answer": ans, "reason": why,
                "source": "heuristic", "fail_closed": False}

    def assess_risk(self, text: str) -> str:
        return self.ask("risk", {"text": text})["answer"]

    def plan_stale(self, plan_frame_id: str, current_frame_id: str,
                   page_changed: bool = False) -> str:
        return self.ask("stale", {
            "plan_frame_id": plan_frame_id, "current_frame_id": current_frame_id,
            "page_changed": bool(page_changed)})["answer"]

    def is_complete(self, text: str) -> str:
        return self.ask("complete", {"text": text})["answer"]

    def is_addressed(self, text: str, task: str) -> str:
        return self.ask("addressed", {"text": text, "task": task})["answer"]

    def step_done(self, summary: str = "") -> str:
        return self.ask("done", {"summary": summary})["answer"]
