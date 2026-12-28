"""主动协助：本地观察判断、反馈闭环与可读偏好规则（Coco 风格的本地确定性实现）。

  · Observer —— 输出四元组 observation/user_intent/rationale/need_support；
    可注入视觉/多模态 judge，失败或非法输出 fail-closed 为「不打扰」。
  · ObservationGraph —— 二部图：观察节点 / 命题节点 / 证据边，可沿证据查看、改写、删除。
  · SuggestionLoop —— 短邀请建议台账与隐式反馈（接受/点踩/未展开即关闭/沉默后求助），
    产出修订样本；偏好规则按提示词演化收敛（上限 50 条、每批 8 样本、每次最多 8 处改动）。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

MAX_OBSERVATIONS = 500
MAX_PROPOSITIONS = 200
MAX_RULES = 50
MAX_SUGGESTIONS = 300
MAX_SAMPLES = 300
MAX_AUDIT = 200
REFLECT_BATCH = 8
MAX_RULE_CHANGES = 8
MIN_MISSED_EVIDENCE = 2
MIN_AMBIGUOUS_CLOSES = 3
AMBIGUOUS_WINDOW_MINUTES = 60 * 24 * 7
SUGGEST_TTL_MINUTES = 30
SUPPRESS_MINUTES = 30
MAX_SUPPRESS = 100

# 保守本地启发式：只认明确求助/受阻信号；单看 TODO/报错不触发（与 Coco 结论一致）。
_HELP_CUE = re.compile(r"帮我|求助|卡住|不知(?:道)?怎么|不会做|反复失败|stuck|help me|need help", re.I)
_STALL_CUE = re.compile(r"反复|重复|卡住|失败|报错|stuck|retry|repeat|error", re.I)


def _norm(text: Any, limit: int) -> str:
    return str(text or "").replace("\r", " ").strip()[:limit]


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _parse_ts(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text or ""))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ObservationSignal:
    observation: str
    user_intent: str = ""
    rationale: str = ""
    need_support: bool = False
    confidence: float = 0.5
    source: str = "local"

    def to_dict(self) -> dict:
        return {
            "observation": self.observation,
            "user_intent": self.user_intent,
            "rationale": self.rationale,
            "need_support": self.need_support,
            "confidence": self.confidence,
            "source": self.source,
        }


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("yes", "true", "1", "help"):
        return True
    if text in ("no", "false", "0", "quiet"):
        return False
    return None


class Observer:
    """观察判断：本地启发式默认；注入 judge 时由外部多模态模型决定，失败不打扰。"""

    def __init__(self, *, judge: Callable[[dict], dict] | None = None,
                 clock: Callable[[], datetime] | None = None):
        self.judge = judge
        self.clock = clock or datetime.now

    def evaluate(self, context: dict | str, *, history: list[dict] | None = None,
                 rules: list[str] | None = None,
                 recent_feedback: dict | None = None) -> ObservationSignal:
        if isinstance(context, dict):
            observation = _norm(context.get("observation") or context.get("activity")
                                or context.get("text") or "", 300)
            intent = _norm(context.get("user_intent") or context.get("intent") or "", 160)
            explicit = context.get("need_support")
        else:
            observation, intent, explicit = _norm(context, 300), "", None

        if self.judge is not None:
            payload = {
                "observation": observation,
                "user_intent": intent,
                "history": list(history or [])[-5:],
                "rules": list(rules or []),
                "recent_feedback": recent_feedback or {},
            }
            try:
                raw = self.judge(payload)
                if not isinstance(raw, dict):
                    raise ValueError("judge 输出必须是对象")
                need = _parse_bool(raw.get("need_support"))
                if need is None:
                    raise ValueError("need_support 不合法")
                conf = float(raw.get("confidence", 0.5))
                return ObservationSignal(
                    observation=_norm(raw.get("observation") or observation, 300),
                    user_intent=_norm(raw.get("user_intent") or intent, 160),
                    rationale=_norm(raw.get("rationale") or "judge", 300),
                    need_support=need,
                    confidence=max(0.0, min(1.0, conf)),
                    source="judge",
                )
            except Exception:
                return ObservationSignal(
                    observation=observation, user_intent=intent,
                    rationale="judge_failed_fail_closed", need_support=False,
                    confidence=0.0, source="judge_fail_closed",
                )

        blob = f"{observation} {intent}"
        if explicit is not None:
            need = bool(_parse_bool(explicit))
            why = "explicit_signal"
        elif _HELP_CUE.search(blob):
            need = True
            why = "explicit_help_cue"
        elif _STALL_CUE.search(blob) and re.search(r"反复|重复|repeat|retry", blob, re.I):
            need = True
            why = "repeated_stall_cue"
        else:
            need, why = False, "no_help_cue"
        return ObservationSignal(
            observation=observation, user_intent=intent, rationale=why,
            need_support=need, confidence=0.6 if need else 0.35, source="local",
        )


def _extract_json(text: Any):
    """从模型回复里提取 JSON；允许代码围栏与前后解释文本，失败抛出。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("空输出")
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        return json.loads(raw)
    except Exception:
        pass
    for left, right in (("{", "}"), ("[", "]")):
        start, end = raw.find(left), raw.rfind(right)
        if start != -1 and end > start:
            try:
                return json.loads(raw[start:end + 1])
            except Exception:
                continue
    raise ValueError("模型输出不是合法 JSON")


def build_model_judge(router, *, agent_id: str = "assist"):
    """用 ModelRouter 构造观察判断器；模型未配置/不可用时返回 None（走本地启发式）。"""
    if router is None or getattr(router, "is_stub", True):
        return None
    system = (
        "你是主动协助观察判断器。只判断当前观察是否需要主动提供帮助，不执行任何操作。"
        "只输出 JSON 对象，字段：observation(字符串)、user_intent(字符串)、"
        "rationale(字符串)、need_support(布尔值)、confidence(0-1 数字)。"
        "仅在用户明确求助、反复受阻或强烈需要帮助时 need_support=true；"
        "普通浏览、编辑或单看 TODO/报错不打扰。参考给定规则与最近反馈；"
        "无法确定时 need_support=false。只输出 JSON，不要解释。"
    )

    def judge(payload: dict) -> dict:
        msg = json.dumps(payload or {}, ensure_ascii=False)[:6000]
        out = router.complete(
            system, [{"role": "user", "content": msg}],
            max_tokens=512, agent_id=agent_id)
        obj = _extract_json(out)
        if not isinstance(obj, dict):
            raise ValueError("模型输出不是对象")
        return obj

    return judge


def build_model_reflector(router, *, agent_id: str = "assist"):
    """用 ModelRouter 构造偏好规则反思器；模型未配置/不可用时返回 None。"""
    if router is None or getattr(router, "is_stub", True):
        return None
    system = (
        "你是主动协助偏好规则反思器。根据错误反馈样本与现有规则，只提出必要的规则增删改提案。"
        "只输出 JSON 数组，最多 8 项；每项字段：op(add|edit|delete)、"
        "text(规则文本，add/edit 必填)、rule_id(现有规则 id，edit/delete 必填)、"
        "evidence(可选字符串数组)。"
        "规则要短、可读、可执行；不要修改与样本无关的规则；没有必要时输出 []。"
        "只输出 JSON，不要解释。"
    )

    def reflector(samples: list[dict], rules: list[str]) -> list[dict]:
        payload = {
            "samples": list(samples or [])[:REFLECT_BATCH],
            "rules": list(rules or [])[:MAX_RULES],
        }
        msg = json.dumps(payload, ensure_ascii=False)[:10000]
        out = router.complete(
            system, [{"role": "user", "content": msg}],
            max_tokens=1024, agent_id=agent_id)
        obj = _extract_json(out)
        if isinstance(obj, dict):
            obj = obj.get("proposals") or obj.get("changes") or []
        if not isinstance(obj, list):
            raise ValueError("模型输出不是数组")
        return [p for p in obj if isinstance(p, dict)][:MAX_RULE_CHANGES]

    return reflector


class AssistStore:
    """观察图 + 建议台账 + 偏好规则，JSON 原子落盘。"""

    def __init__(self, persist_path: str | Path | None = None,
                 clock: Callable[[], datetime] | None = None,
                 observer: Observer | None = None,
                 reflector: Callable[[list[dict], list[str]], list] | None = None):
        self.persist_path = Path(persist_path) if persist_path else None
        self.clock = clock or datetime.now
        self.observer = observer or Observer(clock=self.clock)
        self.reflector = reflector
        self._lock = threading.RLock()
        self._state: dict = {
            "observations": [], "propositions": [], "rules": [],
            "suggestions": [], "samples": [], "missed": [], "suppress": [],
            "audit": [], "last_reflect": None,
        }
        if self.persist_path and self.persist_path.exists():
            self._load()

    def _load(self):
        try:
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in self._state:
                    if k in data:
                        self._state[k] = data[k]
        except Exception:
            pass

    def _save(self):
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.persist_path)
        except OSError:
            pass

    def _now(self) -> str:
        return self.clock().isoformat()

    def _audit(self, action: str, **fields):
        self._state["audit"].append({"ts": self._now(), "action": action, **fields})
        self._state["audit"] = self._state["audit"][-MAX_AUDIT:]

    # ── 观察与二部图 ──────────────────────────────────────────────

    def record_observation(self, signal: ObservationSignal, *, context: str = "") -> dict:
        now = self._now()
        obs = {
            "id": f"obs_{uuid.uuid4().hex[:12]}",
            "ts": now,
            "observation": _norm(signal.observation, 300),
            "user_intent": _norm(signal.user_intent, 160),
            "rationale": _norm(signal.rationale, 300),
            "need_support": bool(signal.need_support),
            "confidence": float(signal.confidence),
            "source": _norm(signal.source, 32) or "local",
            "context": _norm(context, 300),
        }
        with self._lock:
            self._state["observations"].append(obs)
            self._state["observations"] = self._state["observations"][-MAX_OBSERVATIONS:]
            self._audit("observe", observation_id=obs["id"],
                        need_support=obs["need_support"])
            self._save()
            return dict(obs)

    def recent_observations(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return [dict(o) for o in self._state["observations"][-max(1, int(limit)):]]

    def _find_observation(self, oid: str) -> dict | None:
        return next((o for o in self._state["observations"]
                     if o["id"] == oid), None)

    def propose(self, claim: str, evidence_ids: list[str]) -> dict:
        text = _norm(claim, 200)
        if not text:
            return {"ok": False, "code": "empty_claim"}
        ids = []
        for eid in evidence_ids or []:
            if self._find_observation(str(eid)) and str(eid) not in ids:
                ids.append(str(eid))
        if not ids:
            return {"ok": False, "code": "no_valid_evidence"}
        with self._lock:
            active = next((p for p in self._state["propositions"]
                           if p["status"] == "active"
                           and p["claim"].strip().lower() == text.lower()), None)
            now = self._now()
            if active is not None:
                for eid in ids:
                    if eid not in active["evidence"]:
                        active["evidence"].append(eid)
                active["updated_at"] = now
                self._audit("proposition_extend", proposition_id=active["id"])
                self._save()
                return {"ok": True, "proposition": dict(active)}
            if len([p for p in self._state["propositions"]
                    if p["status"] == "active"]) >= MAX_PROPOSITIONS:
                return {"ok": False, "code": "propositions_full"}
            prop = {
                "id": f"prop_{uuid.uuid4().hex[:12]}",
                "claim": text, "evidence": ids, "status": "active",
                "created_at": now, "updated_at": now, "amendments": [],
            }
            self._state["propositions"].append(prop)
            self._audit("proposition", proposition_id=prop["id"])
            self._save()
            return {"ok": True, "proposition": dict(prop)}

    def list_propositions(self, status: str = "active") -> list[dict]:
        with self._lock:
            return [dict(p) for p in self._state["propositions"]
                    if status in ("all", p["status"])]

    def proposition_evidence(self, pid: str) -> list[dict]:
        with self._lock:
            prop = next((p for p in self._state["propositions"]
                         if p["id"] == pid), None)
            if prop is None or prop.get("status") != "active":
                return []
            rows = [self._find_observation(eid) for eid in prop["evidence"]]
            return [dict(r) for r in rows if r is not None]

    def edit_proposition(self, pid: str, claim: str, reason: str = "") -> dict:
        text = _norm(claim, 200)
        if not text:
            return {"ok": False, "code": "empty_claim"}
        with self._lock:
            prop = next((p for p in self._state["propositions"]
                         if p["id"] == pid and p["status"] == "active"), None)
            if prop is None:
                return {"ok": False, "code": "unknown_proposition"}
            prop["amendments"].append({
                "ts": self._now(), "before": prop["claim"],
                "after": text, "reason": _norm(reason, 200),
            })
            prop["claim"] = text
            prop["updated_at"] = self._now()
            self._audit("proposition_edit", proposition_id=pid)
            self._save()
            return {"ok": True, "proposition": dict(prop)}

    def delete_proposition(self, pid: str, reason: str = "") -> dict:
        with self._lock:
            prop = next((p for p in self._state["propositions"]
                         if p["id"] == pid and p["status"] == "active"), None)
            if prop is None:
                return {"ok": False, "code": "unknown_proposition"}
            prop["status"] = "deleted"
            prop["deleted_at"] = self._now()
            prop["delete_reason"] = _norm(reason, 200)
            self._audit("proposition_delete", proposition_id=pid,
                        reason=prop["delete_reason"])
            self._save()
            return {"ok": True, "proposition_id": pid}

    # ── 偏好规则（可读、可改、可重置） ─────────────────────────────

    def list_rules(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._state["rules"]]

    def render_rules(self) -> list[str]:
        return [r["text"] for r in self.list_rules()]

    def add_rule(self, text: str, *, evidence: list[str] | None = None) -> dict:
        body = _norm(text, 200)
        if not body:
            return {"ok": False, "code": "empty_rule"}
        with self._lock:
            if any(r["text"].strip().lower() == body.lower()
                   for r in self._state["rules"]):
                return {"ok": False, "code": "duplicate_rule"}
            if len(self._state["rules"]) >= MAX_RULES:
                return {"ok": False, "code": "rules_full"}
            now = self._now()
            valid = []
            for eid in evidence or []:
                eid = str(eid)
                if self._find_observation(eid) and eid not in valid:
                    valid.append(eid)
            rule = {
                "id": f"rule_{uuid.uuid4().hex[:12]}",
                "text": body,
                "evidence": valid[:20],
                "created_at": now, "updated_at": now,
            }
            self._state["rules"].append(rule)
            self._audit("rule_add", rule_id=rule["id"])
            self._save()
            return {"ok": True, "rule": dict(rule)}

    def rule_evidence(self, rid: str) -> list[dict]:
        """沿规则证据查看对应的观察节点（与命题证据同一语义）。"""
        with self._lock:
            rule = next((r for r in self._state["rules"] if r["id"] == rid), None)
            if rule is None:
                return []
            rows = [self._find_observation(str(eid)) for eid in rule.get("evidence", [])]
            return [dict(r) for r in rows if r is not None]

    def edit_rule(self, rid: str, text: str) -> dict:
        body = _norm(text, 200)
        if not body:
            return {"ok": False, "code": "empty_rule"}
        with self._lock:
            rule = next((r for r in self._state["rules"]
                         if r["id"] == rid), None)
            if rule is None:
                return {"ok": False, "code": "unknown_rule"}
            if any(r["id"] != rid and r["text"].strip().lower() == body.lower()
                   for r in self._state["rules"]):
                return {"ok": False, "code": "duplicate_rule"}
            rule["text"] = body
            rule["updated_at"] = self._now()
            self._audit("rule_edit", rule_id=rid)
            self._save()
            return {"ok": True, "rule": dict(rule)}

    def remove_rule(self, rid: str) -> dict:
        with self._lock:
            kept = [r for r in self._state["rules"] if r["id"] != rid]
            if len(kept) == len(self._state["rules"]):
                return {"ok": False, "code": "unknown_rule"}
            self._state["rules"] = kept
            self._audit("rule_remove", rule_id=rid)
            self._save()
            return {"ok": True, "rule_id": rid}

    def reset_rules(self) -> dict:
        with self._lock:
            n = len(self._state["rules"])
            self._state["rules"] = []
            self._audit("rules_reset", removed=n)
            self._save()
            return {"ok": True, "removed": n}

    # ── 建议台账与隐式反馈 ────────────────────────────────────────

    @staticmethod
    def _close_key(obs: dict) -> str:
        return _key(_norm(obs.get("observation") or obs.get("id"), 300).strip().lower())

    def _active_suppressions(self, now: datetime) -> dict:
        rows = [r for r in self._state["suppress"]
                if (_parse_ts(r.get("until")) or now) > now]
        self._state["suppress"] = rows[-MAX_SUPPRESS:]
        return {r["key"]: r for r in rows}

    def _set_suppression(self, key: str, now: datetime, *, minutes: float = SUPPRESS_MINUTES):
        if not key:
            return
        until = (now + timedelta(minutes=minutes)).isoformat()
        rows = [r for r in self._state["suppress"] if r.get("key") != key]
        rows.append({"key": key, "until": until})
        self._state["suppress"] = rows[-MAX_SUPPRESS:]

    def expire_unopened(self) -> int:
        """未展开的建议超时自动记为「当时不方便」(模糊反馈，不直接产生负样本)。"""
        now = self.clock()
        changed = 0
        with self._lock:
            for sug in self._state["suggestions"]:
                if sug["state"] != "proposed":
                    continue
                ts = _parse_ts(sug.get("ts"))
                if ts is None or (now - ts).total_seconds() / 60 < SUGGEST_TTL_MINUTES:
                    continue
                sug["state"] = "closed"
                sug["feedback"] = None
                sug["ambiguous"] = True
                sug["settled_at"] = now.isoformat()
                sug["source"] = "ttl_unopened"
                changed += 1
            if changed:
                self._audit("suggestions_expire", count=changed)
                self._save()
        return changed

    def observe_and_maybe_suggest(self, context: dict | str, *, detail: str = "",
                                  invite: str = "") -> dict:
        self.expire_unopened()
        with self._lock:
            history = [o for o in self._state["observations"][-5:]]
            rules = self.render_rules()
            fb = self.feedback_stats()
        signal = self.observer.evaluate(context, history=history, rules=rules,
                                        recent_feedback=fb)
        obs = self.record_observation(signal)
        suggestion = None
        suppressed = False
        if signal.need_support:
            now = self.clock()
            with self._lock:
                suppressed = self._close_key(obs) in self._active_suppressions(now)
            if not suppressed:
                detail_text = _norm(detail or signal.user_intent or signal.observation, 500)
                suggestion = self.suggest(obs, detail_text, invite=invite)
        return {"signal": signal.to_dict(), "observation": obs,
                "suggestion": suggestion, "suppressed": suppressed}

    def suggest(self, observation: dict, detail: str, *, invite: str = "") -> dict | None:
        text = _norm(detail, 500)
        if not text:
            return None
        if not observation.get("need_support") and observation.get("source") != "user_explicit":
            return None
        with self._lock:
            if any(s["state"] == "proposed"
                   and s["detail"] == text for s in self._state["suggestions"]):
                return None
            now = self._now()
            sug = {
                "id": f"sug_{uuid.uuid4().hex[:12]}",
                "ts": now, "observation_id": observation.get("id", ""),
                "invite": _norm(invite or observation.get("observation", ""), 80),
                "detail": text, "state": "proposed", "feedback": None,
                "ambiguous": False, "close_key": self._close_key(observation),
                "settled_at": None,
            }
            self._state["suggestions"].append(sug)
            self._state["suggestions"] = self._state["suggestions"][-MAX_SUGGESTIONS:]
            self._audit("suggest", suggestion_id=sug["id"])
            self._save()
            return dict(sug)

    def feedback(self, sid: str, action: str) -> dict:
        """区分明确拒绝与「当时不方便」：单次关闭不落负样本、不永久压制。"""
        act = str(action or "").strip().lower()
        mapping = {"accept": ("accepted", True, False),
                   "dismiss": ("dismissed", False, False),
                   "reject": ("dismissed", False, False),
                   "close": ("closed", None, True),
                   "closed": ("closed", None, True)}
        if act not in mapping:
            return {"ok": False, "code": "unknown_action"}
        state, positive, ambiguous = mapping[act]
        with self._lock:
            sug = next((s for s in self._state["suggestions"]
                        if s["id"] == sid), None)
            if sug is None:
                return {"ok": False, "code": "unknown_suggestion"}
            if sug["state"] != "proposed":
                return {"ok": False, "code": "already_settled"}
            now_dt = self.clock()
            now = now_dt.isoformat()
            sug["state"] = state
            sug["feedback"] = 1 if positive is True else (0 if positive is False else None)
            sug["ambiguous"] = ambiguous
            sug["settled_at"] = now
            obs = self._find_observation(sug["observation_id"]) or {}
            key = sug.get("close_key") or self._close_key(obs)
            sug["close_key"] = key

            sample = None
            ambiguous_count = 0
            if ambiguous:
                cutoff = (now_dt - timedelta(minutes=AMBIGUOUS_WINDOW_MINUTES)).isoformat()
                ambiguous_count = sum(
                    1 for s in self._state["suggestions"]
                    if s.get("state") == "closed" and s.get("close_key") == key
                    and str(s.get("settled_at") or "") >= cutoff)
                self._audit("feedback_ambiguous", suggestion_id=sid,
                            count=ambiguous_count)
                if ambiguous_count < MIN_AMBIGUOUS_CLOSES:
                    self._save()
                    return {"ok": True, "suggestion": dict(sug),
                            "sample": None, "ambiguous_count": ambiguous_count}
                self._set_suppression(key, now_dt)
            elif positive:
                self._state["suppress"] = [r for r in self._state["suppress"]
                                           if r.get("key") != key]
            else:
                self._set_suppression(key, now_dt)

            sample = {
                "id": f"smp_{uuid.uuid4().hex[:12]}",
                "ts": now, "suggestion_id": sid,
                "observation_id": sug["observation_id"],
                "observation": obs.get("observation", ""),
                "user_intent": obs.get("user_intent", ""),
                "text": sug["detail"],
                "predicted": True, "expected": bool(positive),
                "source": "repeated_close" if ambiguous else "feedback",
                "weak": bool(ambiguous), "revised": False,
            }
            self._state["samples"].append(sample)
            self._state["samples"] = self._state["samples"][-MAX_SAMPLES:]
            self._audit("feedback", suggestion_id=sid, result=act)
            self._save()
            return {"ok": True, "suggestion": dict(sug),
                    "sample": dict(sample), "ambiguous_count": ambiguous_count}

    def record_missed_opportunity(self, observation_text: str, *,
                                  reason: str = "user_asked_after_silence") -> dict:
        """沉默后用户主动求助 / 反复操作：需 >=2 条证据才生成修订样本，避免单次误判。"""
        text = _norm(observation_text, 300)
        if not text:
            return {"ok": False, "code": "empty_observation"}
        fp = _key(text.lower())
        now = self._now()
        with self._lock:
            cand = next((m for m in self._state["missed"] if m["fingerprint"] == fp), None)
            if cand is None:
                cand = {"fingerprint": fp, "observation": text,
                        "count": 0, "reasons": [], "created_at": now}
                self._state["missed"].append(cand)
            cand["count"] += 1
            cand["reasons"] = (cand["reasons"] + [_norm(reason, 60)])[-10:]
            cand["updated_at"] = now
            if cand["count"] < MIN_MISSED_EVIDENCE:
                self._audit("missed_candidate", fingerprint=fp, count=cand["count"])
                self._save()
                return {"ok": True, "sample": None, "count": cand["count"]}
            silent = [o for o in self._state["observations"]
                      if not o.get("need_support")
                      and o.get("observation", "").strip().lower() == text.lower()]
            if not silent:
                self._save()
                return {"ok": True, "sample": None, "count": cand["count"]}
            sample = {
                "id": f"smp_{uuid.uuid4().hex[:12]}",
                "ts": now, "suggestion_id": "",
                "observation_id": silent[-1]["id"],
                "observation": silent[-1]["observation"],
                "user_intent": silent[-1].get("user_intent", ""),
                "text": "", "predicted": False, "expected": True,
                "source": "missed", "reason": cand["reasons"][-1],
                "revised": False,
            }
            self._state["samples"].append(sample)
            self._state["samples"] = self._state["samples"][-MAX_SAMPLES:]
            self._audit("missed_sample", fingerprint=fp, sample_id=sample["id"])
            self._save()
            return {"ok": True, "sample": dict(sample), "count": cand["count"]}

    def feedback_stats(self) -> dict:
        with self._lock:
            settled = [s for s in self._state["suggestions"]
                       if s["state"] != "proposed"]
            pos = sum(1 for s in settled if s.get("feedback") == 1)
            neg = sum(1 for s in settled if s.get("feedback") == 0)
            amb = sum(1 for s in settled if s.get("feedback") is None)
            proposed = sum(1 for s in self._state["suggestions"]
                           if s["state"] == "proposed")
            active = len(self._active_suppressions(self.clock()))
            return {"proposed": proposed, "accepted": pos, "rejected": neg,
                    "ambiguous": amb, "suppressed": active}

    def list_suggestions(self, limit: int = 30) -> list[dict]:
        with self._lock:
            return [dict(s) for s in self._state["suggestions"][-max(1, int(limit)):]]

    def pending_suggestions(self) -> list[dict]:
        with self._lock:
            return [dict(s) for s in self._state["suggestions"]
                    if s["state"] == "proposed"]

    # ── 反思与规则收敛（Coco-PE 风格） ────────────────────────────

    def wrong_samples(self, limit: int = REFLECT_BATCH) -> list[dict]:
        with self._lock:
            rows = [dict(s) for s in self._state["samples"]
                    if not s.get("revised")
                    and s.get("predicted") != s.get("expected")]
            return rows[:max(1, min(int(limit), REFLECT_BATCH))]

    def revise_rules(self, proposals: list[dict]) -> dict:
        """应用外部/用户给出的规则改动提案，每次最多 MAX_RULE_CHANGES 处。"""
        changes, errors = [], []
        for prop in list(proposals or [])[:MAX_RULE_CHANGES]:
            if not isinstance(prop, dict):
                errors.append({"op": "", "code": "invalid_proposal"})
                continue
            op = str(prop.get("op") or "").strip().lower()
            if op == "add":
                res = self.add_rule(str(prop.get("text") or ""),
                                    evidence=prop.get("evidence"))
            elif op == "edit":
                res = self.edit_rule(str(prop.get("rule_id") or ""),
                                     str(prop.get("text") or ""))
            elif op == "delete":
                res = self.remove_rule(str(prop.get("rule_id") or ""))
            else:
                res = {"ok": False, "code": "unknown_op"}
            if res.get("ok"):
                changes.append({"op": op, "proposal": prop})
            else:
                errors.append({"op": op, "code": res.get("code", "failed"),
                               "proposal": prop})
        return {"ok": not errors, "changed": len(changes),
                "changes": changes, "errors": errors}

    def apply_reflection(self, reflector: Callable[[list[dict], list[str]], list] | None
                         = None) -> dict:
        batch = self.wrong_samples(REFLECT_BATCH)
        if not batch:
            return {"ok": True, "changed": 0, "reason": "no_samples"}
        if reflector is None:
            reflector = self.reflector
        if reflector is None:
            return {"ok": True, "changed": 0, "reason": "no_reflector",
                    "samples": len(batch)}
        try:
            proposals = reflector(batch, self.render_rules())
        except Exception:
            return {"ok": False, "changed": 0, "reason": "reflector_failed"}
        evidence = [s.get("observation_id") for s in batch
                    if s.get("observation_id")][:20]
        enriched = []
        for prop in list(proposals or []):
            if isinstance(prop, dict) and str(prop.get("op", "")).lower() == "add" \
                    and not prop.get("evidence") and evidence:
                prop = {**prop, "evidence": evidence}
            enriched.append(prop)
        res = self.revise_rules(enriched)
        now = self._now()
        with self._lock:
            for s in self._state["samples"]:
                if not s.get("revised") and s.get("predicted") != s.get("expected"):
                    if any(b["id"] == s["id"] for b in batch):
                        s["revised"] = True
            self._state["last_reflect"] = now
            self._audit("reflect", changed=res["changed"], samples=len(batch))
            self._save()
        return {**res, "samples": len(batch), "ts": now}

    # ── 状态与重置 ───────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            obs = self._state["observations"]
            props = [p for p in self._state["propositions"]
                     if p["status"] == "active"]
            return {
                "observations": len(obs),
                "propositions": len(props),
                "rules": len(self._state["rules"]),
                "suggestions": len(self._state["suggestions"]),
                "pending_suggestions": len(self.pending_suggestions()),
                "feedback": self.feedback_stats(),
                "wrong_samples": len(self.wrong_samples()),
                "missed_candidates": len(self._state["missed"]),
                "last_reflect": self._state["last_reflect"],
                "model_judge": self.observer.judge is not None,
                "model_reflector": self.reflector is not None,
                "audit": list(self._state["audit"][-20:]),
            }

    def reset(self, what: str = "all") -> dict:
        target = str(what or "all").strip().lower()
        with self._lock:
            keys = {
                "rules": ["rules"],
                "graph": ["observations", "propositions"],
                "suggestions": ["suggestions", "samples", "suppress"],
                "all": ["observations", "propositions", "rules", "suggestions",
                        "samples", "missed", "suppress", "last_reflect"],
            }.get(target)
            if keys is None:
                return {"ok": False, "code": "unknown_target"}
            for k in keys:
                self._state[k] = [] if k != "last_reflect" else None
            self._audit("reset", what=target)
            self._save()
            return {"ok": True, "reset": target}


_ACTIVE: AssistStore | None = None


def get_active() -> AssistStore | None:
    return _ACTIVE


def set_active(store: AssistStore | None):
    global _ACTIVE
    _ACTIVE = store
