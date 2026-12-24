"""财务每日简报与待办确认队列（确定性 · 离线 · 审批与执行分离）。

把 FinanceRuntime.analyze() / reconcile() 的确定性信号转成「建议 → 用户确认 → 回写」
闭环：不调 LLM、不自动改账本或预算；只有批准后才执行对应动作，且守门人仍生效。
审批按 item_id 幂等，可选 JSONL 落盘决策记录。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

from .models import Transaction

_REVIEW_KINDS = {
    "anomalies": ("review_anomaly", "high", "异常消费"),
    "duplicate_charges": ("review_duplicate", "high", "重复扣款"),
}
_VERDICT_LABELS = {
    "refund_overdue_alert": ("review_refund", "medium", "退款未到账"),
    "renewal_reminder": ("review_renewal", "low", "即将续订"),
    "duplicate_charge_alert": ("review_duplicate", "high", "重复扣款"),
    "overspend_trend_alert": ("review_overspend", "medium", "超支趋势"),
}


def _item_id(kind: str, key: str) -> str:
    raw = f"{kind}:{key}".encode()
    return f"brief_{hashlib.sha256(raw).hexdigest()[:12]}"


def _make_item(kind: str, severity: str, title: str, reason: str,
               evidence: dict, proposal: dict) -> dict:
    key = json.dumps({k: v for k, v in evidence.items() if k in
                      ("transaction_id", "external_ref", "category", "entity", "date",
                       "ref", "id", "amount", "rule_id")},
                     ensure_ascii=False, sort_keys=True, default=str)
    return {
        "id": _item_id(kind, key), "kind": kind, "severity": severity,
        "title": title, "reason": reason, "evidence": evidence,
        "proposal": proposal, "status": "pending",
    }


def _analysis_items(report: dict) -> list[dict]:
    out: list[dict] = []
    seen = set()
    for field, (kind, severity, label) in _REVIEW_KINDS.items():
        for entry in report.get(field) or []:
            if not isinstance(entry, dict):
                continue
            ent = str(entry.get("entity") or entry.get("category") or "")
            amt = entry.get("amount")
            title = f"{label} · {ent}" + (f" ¥{abs(float(amt)):.0f}" if amt is not None else "")
            item = _make_item(
                kind, severity, title,
                str(entry.get("reason") or entry.get("rule") or label),
                entry, {"action": "review_only"})
            if item["id"] not in seen:
                seen.add(item["id"])
                out.append(item)
    for v in report.get("gatekeeper_verdicts") or []:
        if not isinstance(v, dict):
            continue
        label = _VERDICT_LABELS.get(v.get("rule_id", ""))
        if not label:
            continue
        kind, severity, name = label
        item = _make_item(
            kind, severity, f"{name} · {v.get('message', '')[:40]}",
            str(v.get("message") or name),
            {"rule_id": v.get("rule_id"), "transaction_id": v.get("transaction_id"),
             "severity": v.get("severity")},
            {"action": "review_only"})
        if item["id"] not in seen:
            seen.add(item["id"])
            out.append(item)
    for f in report.get("overspend_forecast") or []:
        if isinstance(f, dict) and f.get("reliable") and f.get("will_overspend"):
            out.append(_make_item(
                "review_overspend", "medium",
                f"超支预测 · {f.get('category', '')}",
                f"按当前速度月底预计 ¥{f.get('projected_month_end', 0):.0f}，"
                f"超出预算 ¥{f.get('projected_overage', 0):.0f}",
                {"category": f.get("category", ""),
                 "projected_month_end": f.get("projected_month_end")},
                {"action": "review_only"}))
    return out


def _reconcile_items(rec: dict) -> list[dict]:
    out: list[dict] = []
    for ext in rec.get("unmatched_external") or []:
        if not isinstance(ext, dict):
            continue
        out.append(_make_item(
            "import_external", "high",
            f"外部流水未入账 · {ext.get('entity', '')}",
            "系统未记录，疑漏记交易或非本人支出；批准后才录入并过守门人",
            ext, {"action": "add_transaction", "payload": ext}))
    for t in rec.get("unmatched_internal") or []:
        if not isinstance(t, dict):
            continue
        out.append(_make_item(
            "flag_duplicate", "medium",
            f"内部交易疑重复 · {t.get('entity', '')}",
            "外部流水无对应，疑漏记或重复记录；批准只打标记，不删不改金额",
            t, {"action": "tag_suspected_duplicate", "transaction_id": t.get("id", "")}))
    for m in rec.get("amount_mismatch") or []:
        if not isinstance(m, dict):
            continue
        inner = m.get("internal") or {}
        out.append(_make_item(
            "review_amount_mismatch", "medium",
            f"金额不符 · {inner.get('entity', '')}",
            f"系统 ¥{abs(float(inner.get('amount') or 0)):.0f} vs 外部"
            f" ¥{abs(float((m.get('external') or {}).get('amount') or 0)):.0f}，"
            f"差 ¥{abs(float(m.get('diff') or 0)):.0f}",
            {"id": inner.get("id", ""), "diff": m.get("diff")},
            {"action": "review_only"}))
    return out


class DailyBriefStore:
    """简报生成 + 待办确认队列。线程安全，审批按 item_id 幂等。"""

    def __init__(self, runtime, persist_path: str | Path | None = None):
        self.runtime = runtime
        self.persist_path = Path(persist_path) if persist_path else None
        self._lock = threading.RLock()
        self._decided: dict[str, dict] = {}
        self._items: dict[str, dict] = {}
        if self.persist_path and self.persist_path.exists():
            self._load_decisions()

    def _load_decisions(self):
        try:
            for line in self.persist_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict) and rec.get("item_id"):
                    self._decided[rec["item_id"]] = rec
        except Exception:
            pass

    def _append_decision(self, rec: dict):
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            with self.persist_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def build(self, *, external_records: list | None = None,
              date: str | None = None) -> dict:
        """生成一份简报与待办队列。analyze 用 calibrate=False，纯读不改 policy。"""
        report = self.runtime.analyze(calibrate=False)
        items = _analysis_items(report)
        rec = None
        if external_records:
            rec = self.runtime.reconcile(external_records)
            items.extend(_reconcile_items(rec))
        with self._lock:
            self._items.clear()
            for item in items:
                prev = self._decided.get(item["id"])
                if prev:
                    item["status"] = "approved" if prev["decision"] == "approve" else "rejected"
                self._items[item["id"]] = item
            pending = [i for i in items if i["status"] == "pending"]
            by_kind: dict[str, int] = {}
            for i in pending:
                by_kind[i["kind"]] = by_kind.get(i["kind"], 0) + 1
            high = sum(1 for i in pending if i["severity"] == "high")
            day = date or datetime.now().strftime("%Y-%m-%d")
            lines = [
                f"每日财务简报 {day}：本月 {report['transaction_count']} 笔交易，"
                f"待确认 {len(pending)} 项（高风险 {high} 项）。",
            ]
            for i in pending[:5]:
                lines.append(f"  · [{i['severity']}] {i['title']}：{i['reason']}")
            if len(pending) > 5:
                lines.append(f"  · 其余 {len(pending) - 5} 项见待办队列")
            brief = {
                "generated_at": datetime.now().isoformat(),
                "date": day,
                "summary": {
                    "transaction_count": report["transaction_count"],
                    "pending": len(pending),
                    "high_severity": high,
                    "by_kind": by_kind,
                    "period": report["period"],
                    "reconcile": rec["summary"] if rec else None,
                },
                "lines": lines,
                "items": items,
            }
            return brief

    def pending_items(self) -> list[dict]:
        """当前未裁决的待办(供主动调度 heartbeat 巡检复用)。"""
        with self._lock:
            return [dict(i) for i in self._items.values() if i["status"] == "pending"]

    def decide(self, item_id: str, decision: str) -> dict:
        """批准或驳回一项待办；重复裁决返回 already_decided，不重复执行。"""
        if decision not in ("approve", "reject"):
            return {"ok": False, "code": "invalid_decision"}
        with self._lock:
            if item_id in self._decided:
                return {"ok": False, "code": "already_decided",
                        "decision": self._decided[item_id]["decision"]}
            item = self._items.get(item_id)
            if item is None:
                return {"ok": False, "code": "unknown_item"}
            effect = "rejected"
            if decision == "approve":
                effect = self._apply(item)
                if effect.startswith("blocked"):
                    return {"ok": False, "code": effect, "item_id": item_id}
            rec = {"ts": datetime.now().isoformat(), "item_id": item_id,
                   "kind": item["kind"], "decision": decision, "effect": effect}
            self._decided[item_id] = rec
            self._items[item_id]["status"] = "approved" if decision == "approve" else "rejected"
            self._append_decision(rec)
            return {"ok": True, "item_id": item_id, "decision": decision, "effect": effect}

    def _apply(self, item: dict) -> str:
        proposal = item.get("proposal") or {}
        action = proposal.get("action")
        if action == "review_only":
            return "marked_reviewed"
        if action == "tag_suspected_duplicate":
            tid = proposal.get("transaction_id")
            for t in self.runtime.transactions:
                if t.id == tid:
                    if "suspected_duplicate" not in t.tags:
                        t.tags.append("suspected_duplicate")
                        self.runtime.save()
                        return "tagged"
                    return "already_tagged"
            return "blocked_transaction_missing"
        if action == "add_transaction":
            ext = proposal.get("payload") or {}
            try:
                amount = float(ext.get("amount", 0))
                if amount == 0:
                    return "blocked_invalid_amount"
                txn = Transaction(
                    amount=amount,
                    category=str(ext.get("category") or "misc"),
                    entity=str(ext.get("entity") or "外部流水"),
                    account=str(ext.get("account") or "default"),
                    timestamp=str(ext.get("date") or datetime.now().isoformat()),
                    note="每日简报确认录入",
                    source="brief_import",
                )
                bal = self.runtime.account_balances.get(txn.account)
                verdicts = self.runtime.policy.evaluate_transaction(txn, bal)
                if any(v.action in ("veto", "freeze") for v in verdicts):
                    return "blocked_by_gatekeeper"
                self.runtime.add_transaction(txn, run_gatekeeper=True)
                return "imported"
            except (TypeError, ValueError):
                return "blocked_invalid_amount"
        return "blocked_unknown_action"
