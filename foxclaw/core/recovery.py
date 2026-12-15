"""
Foxclaw Core — 崩溃/重启恢复 (Restart Recovery)

借鉴 OpenClaw 的原理,适配 Foxclaw。核心思想:
  系统跑长任务到一半崩溃/重启,那个任务不该凭空消失。
  启动时主动识别"上次还在进行、但现在没有活跃进程持有"的任务,
  诚实标记为"被中断",而不是装无事或留下半完成的脏状态。

这与 Foxclaw"可审计、可信"的定位高度契合——可信系统不该悄悄吞掉崩溃的任务。

机制:
  · 任务开始 → 落一条 in_progress 记录(带 pid + 启动时间)
  · 任务正常结束 → 标记 done(或从活跃集移除)
  · 启动时 → 扫描所有 in_progress 记录:
      - 若记录的 pid 不是当前进程、且那个 pid 已不存在 → 判定被中断
      - 标记为 interrupted,交给上层决定(通知用户 / 尝试恢复)

存储:JSONL 追加写(崩溃安全:写一条是原子 append,不会损坏整个文件)。
"""
from __future__ import annotations
import json
import os
import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field, asdict, replace
from .sqlite_conn import connection as _sqlite_conn, initialized_connection as _sqlite_init


def _pid_alive(pid: int) -> bool:
    """判断进程是否存活(只查询、绝不影响目标进程)。跨平台:

    · POSIX:os.kill(pid, 0) —— 发 0 号信号,内核只做权限/存在性检查,不真正投递。
    · Windows:**决不能**用 os.kill(pid, 0)。CPython 在 Windows 上把非 CTRL 信号
      翻译成 TerminateProcess(handle, sig),因此 os.kill(pid, 0) 会真的以退出码 0
      终止该 pid 时需确认进程身份，避免误杀被 OS 复用 pid 的其他进程：
      不抛异常,连"探测失败"都察觉不到)。改用 OpenProcess 只申请查询权限、绝不
      终止,再用 GetExitCodeProcess 看是否仍 STILL_ACTIVE(259)。

    非破坏性是硬约束:本函数只在启动恢复扫描里做诊断记录,任何情况下都不得
    对被探测进程产生副作用。
    """
    if pid <= 0:
        return False

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


@dataclass
class TaskRecord:
    task_id: str
    description: str
    pid: int
    started: float
    status: str = "in_progress"
    session_id: str = ""
    channel: str = ""
    finished: float = 0.0
    boot_id: str = ""
    retryable: bool = False
    start_count: int = 1
    subject: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ResumeClaim:
    task_id: str
    owner_id: str
    lease_token: str
    status: str
    expires_at: float
    created_at: float
    updated_at: float
    subject: str = ""

    def to_dict(self, include_token: bool = False) -> dict:
        out = {"task_id": self.task_id, "owner_id": self.owner_id,
               "status": self.status, "expires_at": self.expires_at,
               "created_at": self.created_at, "updated_at": self.updated_at,
               "subject": self.subject}
        if include_token:
            out["lease_token"] = self.lease_token
        return out


@dataclass
class ClaimResult:
    acquired: bool
    claim: ResumeClaim | None = None
    reason: str = ""


class ResumeClaimStore:
    """恢复所有权租约:SQLite 单条原子 UPSERT 裁决,token 绑定全部操作。"""

    def __init__(self, db_path: str, default_ttl: float = 300.0):
        self.db_path = str(db_path)
        self.default_ttl = float(default_ttl)
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._init_db()

    def _conn(self):
        return _sqlite_conn(self.db_path, timeout=5.0)

    def _init_db(self):
        with _sqlite_init(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS resume_claims (
                    task_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    subject TEXT NOT NULL DEFAULT ''
                )
            """)
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(resume_claims)").fetchall()}
            if "subject" not in cols:
                conn.execute("ALTER TABLE resume_claims ADD COLUMN "
                             "subject TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _row_to_claim(row) -> ResumeClaim:
        return ResumeClaim(task_id=row[0], owner_id=row[1], lease_token=row[2],
                           status=row[3], expires_at=row[4],
                           created_at=row[5], updated_at=row[6],
                           subject=row[7] if len(row) > 7 else "")

    def claim(self, task_id: str, owner_id: str,
              ttl: float | None = None, subject: str = "") -> ClaimResult:
        """原子认领。仅当无 active 租约或旧租约已过期且主体一致时写入成功。

        数据库繁忙/事务异常一律抛出,由调用方 fail-closed,不降级为无 claim 执行。
        """
        tid = str(task_id or "").strip()
        owner = str(owner_id or "").strip()
        subj = str(subject or "").strip()
        if not tid or not owner:
            return ClaimResult(False, reason="missing task_id or owner_id")
        ttl_value = float(ttl if ttl is not None else self.default_ttl)
        now = time.time()
        expires = now + ttl_value
        token = secrets.token_urlsafe(24)
        sql = """
            INSERT INTO resume_claims
                (task_id, owner_id, lease_token, status,
                 expires_at, created_at, updated_at, subject)
            VALUES (?, ?, ?, 'active', ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                owner_id=excluded.owner_id,
                lease_token=excluded.lease_token,
                status='active',
                expires_at=excluded.expires_at,
                created_at=excluded.created_at,
                updated_at=excluded.updated_at,
                subject=excluded.subject
            WHERE resume_claims.subject = excluded.subject
              AND (resume_claims.status != 'active'
                   OR resume_claims.expires_at <= ?)
        """
        with self._conn() as conn:
            cur = conn.execute(sql, (tid, owner, token, expires, now, now, subj, now))
            if cur.rowcount == 1:
                return ClaimResult(True, ResumeClaim(
                    task_id=tid, owner_id=owner, lease_token=token,
                    status="active", expires_at=expires,
                    created_at=now, updated_at=now, subject=subj))
            row = conn.execute(
                "SELECT task_id, owner_id, lease_token, status, expires_at, "
                "created_at, updated_at, subject FROM resume_claims WHERE task_id=?",
                (tid,)).fetchone()
        if row is None:
            return ClaimResult(False, reason="claim_not_available")
        claim = self._row_to_claim(row)
        if claim.subject != subj:
            return ClaimResult(False, reason="subject_mismatch")
        active = claim.status == "active" and claim.expires_at > now
        reason = ("active_claim_owned_by_other" if active
                  else "claim_not_available")
        return ClaimResult(False, reason=reason)

    def verify(self, task_id: str, lease_token: str, subject: str = "") -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM resume_claims WHERE task_id=? AND lease_token=? "
                "AND status='active' AND expires_at > ? AND subject=?",
                (str(task_id or ""), str(lease_token or ""), time.time(),
                 str(subject or "").strip())).fetchone()
        return row is not None

    def heartbeat(self, task_id: str, lease_token: str,
                  ttl: float | None = None, subject: str = "") -> bool:
        now = time.time()
        expires = now + float(ttl if ttl is not None else self.default_ttl)
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE resume_claims SET expires_at=?, updated_at=? "
                "WHERE task_id=? AND lease_token=? AND status='active' "
                "AND expires_at > ? AND subject=?",
                (expires, now, str(task_id or ""), str(lease_token or ""), now,
                 str(subject or "").strip()))
        return cur.rowcount == 1

    def release(self, task_id: str, lease_token: str, outcome: str,
                subject: str = "") -> bool:
        status = outcome if outcome in ("released", "failed", "expired") else "released"
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE resume_claims SET status=?, updated_at=?, expires_at=0 "
                "WHERE task_id=? AND lease_token=? AND status='active' "
                "AND expires_at > ? AND subject=?",
                (status, time.time(), str(task_id or ""),
                 str(lease_token or ""), time.time(), str(subject or "").strip()))
        return cur.rowcount == 1

    def active_claims(self) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT task_id, owner_id, lease_token, status, expires_at, "
                "created_at, updated_at, subject FROM resume_claims "
                "WHERE status='active' AND expires_at > ? ORDER BY task_id",
                (time.time(),)).fetchall()
        return [self._row_to_claim(r).to_dict() for r in rows]


@dataclass
class RecoveryPlan:
    """恢复计划:把中断任务分类,调用方(API 层/前端)据此决定动作。"""
    retryable: list = field(default_factory=list)
    notify_user: list = field(default_factory=list)
    needs_manual: list = field(default_factory=list)
    details: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class RestartRecovery:
    """任务生命周期日志 + 启动恢复扫描。"""

    def __init__(self, log_path: str, current_pid: int | None = None, boot_id: str | None = None,
                 spine=None, fsync: bool = True,
                 claim_db_path: str | None = None, claim_ttl: float = 300.0):
        self.log_path = log_path
        self.current_pid = current_pid or os.getpid()
        import uuid
        self.boot_id = boot_id or uuid.uuid4().hex[:16]
        self._active: dict[str, TaskRecord] = {}
        self._spine = spine
        self._fsync = fsync
        self._events: deque = deque(maxlen=100)
        self._event_lock = threading.Lock()
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        self.claim_store = ResumeClaimStore(
            claim_db_path or str(log_path) + ".claims.db", default_ttl=claim_ttl)

    def task_started(self, task_id: str, description: str,
                     session_id: str = "", channel: str = "",
                     retryable: bool = False, subject: str = "") -> TaskRecord:
        rec = TaskRecord(
            task_id=task_id, description=description[:200],
            pid=self.current_pid, started=time.time(),
            session_id=session_id, channel=channel, boot_id=self.boot_id,
            retryable=retryable, subject=str(subject or "").strip()[:128])
        self._active[task_id] = rec
        self._append({"event": "start", **rec.to_dict()})
        return rec

    def task_finished(self, task_id: str, status: str = "done"):
        rec = self._active.pop(task_id, None)
        if rec:
            rec.status = status
            rec.finished = time.time()
        self._append({"event": "finish", "task_id": task_id,
                      "status": status, "pid": self.current_pid,
                      "finished": time.time()})

    def record_step(self, task_id: str, step: dict) -> None:
        """记一条「已完成的步骤」。管线每完成一个 stage、工具轮每完成一个工具调用各落一条,
        崩溃/断连后 `steps_of()` 能回答「跑到哪一步」,也让续跑知道哪些步骤不必重做。

        fail-safe:写日志失败绝不影响任务执行(与任务生命周期记账同一定位)。
        """
        if not task_id or not isinstance(step, dict):
            return
        self._append({"event": "step", "task_id": task_id,
                      "ts": time.time(), **step})

    def steps_of(self, task_id: str, limit: int = 200) -> list:
        """回放日志,取该 task 已记录的步骤(写入顺序;只留最近 limit 条)。

        只读、容错:文件不存在/行损坏/中途写一半都跳过,不抛异常。
        """
        out: list = []
        if not task_id or not os.path.exists(self.log_path):
            return out
        try:
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("event") == "step" and ev.get("task_id") == task_id:
                        out.append({k: v for k, v in ev.items()
                                    if k not in ("event", "task_id")})
        except Exception:
            return out
        return out[-limit:] if limit else out

    def record_task_state(self, task_id: str, state: dict) -> None:
        """追加一份 TaskContext 快照(event=task_state)。

        TaskContext 对象是内存中的任务状态,本日志只是它的持久化通道——与 step 事件
        同一定位:fail-safe,写失败绝不影响任务执行。恢复用 `task_state_of()`。
        """
        if not task_id or not isinstance(state, dict):
            return
        self._append({"event": "task_state", "task_id": task_id,
                      "ts": time.time(), "state": state})

    def task_state_of(self, task_id: str) -> dict:
        """回放日志,取该 task **最新一份** TaskContext 快照(无快照返回空 dict)。

        只读、容错:文件不存在/行损坏/中途写一半都跳过,不抛异常。
        """
        latest: dict = {}
        if not task_id or not os.path.exists(self.log_path):
            return latest
        try:
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if (ev.get("event") == "task_state" and ev.get("task_id") == task_id
                            and isinstance(ev.get("state"), dict)):
                        latest = ev["state"]
        except Exception:
            return latest
        return latest

    def scan_interrupted(self) -> list[TaskRecord]:
        """启动时调用:重建日志状态,找出被中断的任务。

        判定(双重,避免 pid 复用误判):
          1. 任务仍是 in_progress
          2. 它的 boot_id 不是本次启动(即属于上一次运行)
        boot_id 随机不复用,所以"非本次启动的进行中任务"必然是被中断的。
        """
        records = self._replay()
        interrupted = []
        for task_id, rec in records.items():
            if rec.status != "in_progress":
                continue
            if rec.boot_id == self.boot_id:
                continue
            rec.status = "interrupted"
            interrupted.append(rec)
            self._append({"event": "interrupted", "task_id": task_id,
                          "pid": rec.pid, "prev_boot_id": rec.boot_id,
                          "pid_still_alive": _pid_alive(rec.pid),
                          "detected_by": self.boot_id,
                          "detected_at": time.time()})
        return interrupted

    def _replay(self) -> dict[str, TaskRecord]:
        """回放日志,重建每个 task 的最终状态。"""
        records: dict[str, TaskRecord] = {}
        if not os.path.exists(self.log_path):
            return records
        try:
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    self._apply_event(records, ev)
        except Exception:
            pass
        return records

    @staticmethod
    def _apply_event(records: dict, ev: dict):
        tid = ev.get("task_id")
        if not tid:
            return
        kind = ev.get("event")
        if kind == "start":
            existing = records.get(tid)
            start_count = (existing.start_count + 1) if existing else 1
            records[tid] = TaskRecord(
                task_id=tid, description=ev.get("description", ""),
                pid=ev.get("pid", 0), started=ev.get("started", 0),
                status="in_progress", session_id=ev.get("session_id", ""),
                channel=ev.get("channel", ""), boot_id=ev.get("boot_id", ""),
                retryable=ev.get("retryable", False),
                start_count=start_count, subject=ev.get("subject", ""))
        elif kind in ("finish", "interrupted") and tid in records:
            records[tid].status = ("interrupted" if kind == "interrupted"
                                   else ev.get("status", "done"))
            if kind == "finish":
                records[tid].finished = ev.get("finished", 0)

    def plan_recovery(self, interrupted: list | None = None, emit: bool = True) -> RecoveryPlan:
        """给中断任务分类,返回恢复计划(不改 scan_interrupted 的返回,兼容)。

        分类规则:
          · retryable=True → retryable(调用方标记过可安全重试)
          · channel 非空   → notify_user(任务来自某个渠道,应通知该渠道用户)
          · 其他           → needs_manual(保守:人工处理)
        每个分类决定都发 recovery.plan 审计事件(有 spine 时)。
        """
        if interrupted is None:
            interrupted = self.scan_interrupted()
        plan = RecoveryPlan()
        for rec in interrupted:
            if rec.retryable:
                plan.retryable.append(rec.task_id)
                action = "retry"
            elif rec.channel:
                plan.notify_user.append(rec.task_id)
                action = "notify_user"
            else:
                plan.needs_manual.append(rec.task_id)
                action = "manual"
            plan.details.append({
                "task_id": rec.task_id,
                "description": rec.description,
                "channel": rec.channel,
                "session_id": rec.session_id,
                "start_count": rec.start_count,
                "reason": "crash_or_restart",
                "action": action,
            })
            if emit:
                self._emit_recovery_event(rec, action)
        return plan

    def _emit_recovery_event(self, rec: TaskRecord, action: str):
        self.emit_event("recovery.plan", {
            "task_id": rec.task_id,
            "action": action,
            "channel": rec.channel,
            "boot_id": self.boot_id,
        })

    def _append(self, entry: dict):
        """追加一条日志(崩溃安全:单行 append)。fsync 可配:默认开(崩溃安全),
        高频场景可关(牺牲最后一条的持久性换吞吐)。"""
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                f.flush()
                if self._fsync:
                    os.fsync(f.fileno())
        except Exception as e:
            self.emit_event("recovery.checkpoint_failed", {
                "log_event": str(entry.get("event") or ""),
                "task_id": str(entry.get("task_id") or ""),
                "error_type": type(e).__name__,
                "error": str(e)[:200],
            })

    def compact_log(self, keep_recent_days: float = 7):
        """压实日志:丢弃已完成且超过 N 天的记录,防文件无限膨胀。
        保留判据用 max(started, finished):旧逻辑只看 started,
        会丢"开始得早但刚完成"的记录(其 finish 审计线索一并丢失)。
        步骤级 checkpoint(step 事件)属于被保留的任务 → 一并搬运,否则压实即丢断点。"""
        records = self._replay()
        cutoff = time.time() - keep_recent_days * 86400
        keep = []
        for rec in records.values():
            last_activity = max(rec.started, rec.finished or 0)
            if rec.status == "in_progress" or last_activity >= cutoff:
                keep.append({"event": "start", **rec.to_dict()})
                if rec.status != "in_progress":
                    keep.append({"event": "finish", "task_id": rec.task_id,
                                 "status": rec.status, "finished": rec.finished})
        keep_ids = {e["task_id"] for e in keep if e.get("event") == "start"}
        steps = self._raw_steps(keep_ids)
        states = self._latest_task_states(keep_ids)
        try:
            tmp = self.log_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for e in keep:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                for e in steps:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                for e in states:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            os.replace(tmp, self.log_path)
        except Exception:
            pass

    def _raw_steps(self, task_ids: set) -> list:
        """扫原始日志取指定任务的 step 事件(compact 用;task_ids 为空直接返回)。"""
        out: list = []
        if not task_ids or not os.path.exists(self.log_path):
            return out
        try:
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("event") == "step" and ev.get("task_id") in task_ids:
                        out.append(ev)
        except Exception:
            return out
        return out

    def _latest_task_states(self, task_ids: set) -> list:
        """扫原始日志取指定任务各自**最新一份** task_state 快照(compact 用;
        每任务只留最后一份,防止压实后快照无限堆积)。"""
        latest: dict[str, dict] = {}
        if not task_ids or not os.path.exists(self.log_path):
            return []
        try:
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    tid = ev.get("task_id")
                    if (ev.get("event") == "task_state" and tid in task_ids
                            and isinstance(ev.get("state"), dict)):
                        latest[tid] = ev
        except Exception:
            return []
        return list(latest.values())

    def emit_event(self, topic: str, payload: dict | None = None,
                   source: str = "recovery") -> dict:
        """记录一条恢复过程事件(内存环 + EventSpine),不写恢复日志。

        写失败诊断也走这里,避免“日志写失败后再写日志”的递归。
        """
        evt = {"topic": topic, "payload": dict(payload or {}),
               "source": source, "ts": time.time()}
        with self._event_lock:
            self._events.append(evt)
        if self._spine is not None:
            try:
                self._spine.publish(topic, evt["payload"], source=source)
            except Exception:
                pass
        return evt

    def recent_events(self, limit: int = 50) -> list:
        with self._event_lock:
            items = list(self._events)
        return items[-limit:] if limit else items

    def recent_write_failures(self, limit: int = 20) -> list:
        items = [e for e in self.recent_events(limit=0)
                 if e.get("topic") == "recovery.checkpoint_failed"]
        return items[-limit:] if limit else items

    def interrupted_snapshot(self) -> list[TaskRecord]:
        """只读实时回放:返回当前仍中断的任务,不追加任何事件。

        与 `scan_interrupted()` 的区别:后者是启动期扫描,会把判定结果写回日志;
        本方法仅供查询端点使用,避免“查一次状态就多一条 interrupted 事件”。
        """
        out: list[TaskRecord] = []
        for rec in self._replay().values():
            if rec.status not in ("in_progress", "interrupted"):
                continue
            if rec.boot_id == self.boot_id:
                continue
            out.append(replace(rec, status="interrupted"))
        return out

    def has_task(self, task_id: str) -> bool:
        """该 task_id 是否有真实的任务开始记录(防伪造恢复)。"""
        tid = str(task_id or "").strip()
        return bool(tid) and tid in self._replay()

    def task_subject_of(self, task_id: str) -> str:
        """回放日志取该任务记录的主体归属;不存在或旧记录无主体返回空串。"""
        rec = self._replay().get(str(task_id or "").strip())
        return str(getattr(rec, "subject", "") or "") if rec is not None else ""

    def claim_resume(self, task_id: str, owner_id: str,
                     ttl: float | None = None, subject: str = "") -> ClaimResult:
        return self.claim_store.claim(task_id, owner_id, ttl, subject=subject)

    def verify_resume_claim(self, task_id: str, lease_token: str,
                            subject: str = "") -> bool:
        return self.claim_store.verify(task_id, lease_token, subject=subject)

    def heartbeat_resume_claim(self, task_id: str, lease_token: str,
                               ttl: float | None = None,
                               subject: str = "") -> bool:
        return self.claim_store.heartbeat(task_id, lease_token, ttl, subject=subject)

    def release_resume_claim(self, task_id: str, lease_token: str,
                             outcome: str, subject: str = "") -> bool:
        return self.claim_store.release(task_id, lease_token, outcome,
                                        subject=subject)

    def active_claims(self) -> list:
        return self.claim_store.active_claims()

    def active_count(self) -> int:
        return len(self._active)
