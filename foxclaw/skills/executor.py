"""Execution routing between FoxClaw's local tools and Serve governance MCP.

体积门拆分:传输/健康监控/五工具调用在 serve_client.py(ServeClient);
本模块负责路由决策、凭证隔离约束与提交归一化。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from .serve_client import ServeClient
from .serve_types import RouteDecision ,ServeCategory ,ServeResult # noqa: F401 (re-export)

__all__ =["GovernanceExecutor","RouteDecision","ServeClient","ServeCategory","ServeResult"]


class GovernanceExecutor :
    """Single routing point; delegates Serve transport to ServeClient."""

    def __init__ (self ,backend :str |None =None ,*,serve_url :str |None =None ,
    token :str |None =None ,token_file :str |None =None ,
    health_interval :float |None =None ,client =None ,
    strict_downgrade :bool |None =None ,start_monitor :bool =True ,journal =None ):
        selected =(backend or os .environ .get ("FOXCLAW_EXECUTION_BACKEND","local")).strip ().lower ()
        if selected not in {"local","serve","auto"}:
            raise ValueError ("FOXCLAW_EXECUTION_BACKEND 只能是 local、serve 或 auto")
        if strict_downgrade is None :
            raw_strict =os .environ .get ("FOXCLAW_SERVE_STRICT_DOWNGRADE","" ).strip ().lower ()
            strict_downgrade =raw_strict in {"1","true","yes"}
        self .strict_downgrade =bool (strict_downgrade )
        self .execution_backend :Literal ["local","serve","auto"]=selected
        # 运行时模式覆盖只影响新的 route() 决策；in-flight 契约状态不受影响。
        self ._runtime_mode :str |None =None
        self ._runtime_updated_at :str |None =None
        self ._runtime_lock =threading .RLock ()
        self ._runtime_audit :list [dict ]=[]
        self .svc =ServeClient (serve_url =serve_url ,token =token ,token_file =token_file ,
        health_interval =health_interval ,client =client ,
        start_monitor =start_monitor ,journal =journal )

        # ── ServeClient 委托(公共 API 零变化) ────────────────────────────────

    @staticmethod
    def _category (status :str ):
        return ServeClient ._category (status )

    @property
    def serve_url (self )->str :
        return self .svc .serve_url

    @property
    def health (self )->dict :
        return self .svc .health

    @property
    def executor_mode (self )->str |None :
        return self .svc .executor_mode

    @property
    def recent_degradation (self )->dict |None :
        return self .svc .recent_degradation

    def probe (self )->dict :
        return self .svc .probe ()

    def close (self )->None :
        self .svc .close ()

    # ── 运行时执行模式（§8.3 / §8.11 拍板 3）────────────────────────────

    @staticmethod
    def _allowed_modes ()->list [str ]:
        return ["local","serve","auto"]

    def execution_mode (self )->dict :
        """当前生效模式；source 区分运行时覆盖与启动期 env。"""
        with self ._runtime_lock :
            mode =self ._runtime_mode or self .execution_backend
            source ="runtime"if self ._runtime_mode else "environment"
            updated_at =self ._runtime_updated_at
        return {"mode":mode ,"source":source ,
        "allowed_modes":self ._allowed_modes (),"updated_at":updated_at }

    def switch_execution_mode (self ,*,mode :str ,reason :str ,
    actor :str ,confirm_actor :str )->dict :
        """双人确认后切换；失败保持原模式，不产生半切状态。

        允许切回 local：`requires_audit` 技能在 local 下仍由 route() fail-closed。
        """
        if mode not in self ._allowed_modes ():
            raise ValueError ("mode 只能是 local、serve 或 auto")
        if not actor .strip ()or not confirm_actor .strip ():
            raise ValueError ("actor 与 confirm_actor 均不得为空")
        if actor ==confirm_actor :
            raise ValueError ("运行时切换必须由两个不同主体确认")
        with self ._runtime_lock :
            previous =self ._runtime_mode or self .execution_backend
            effective_at =datetime .now (timezone .utc ).isoformat ()
            entry ={"actor":actor ,"confirm_actor":confirm_actor ,
            "previous":previous ,"mode":mode ,"reason":reason ,
            "effective_at":effective_at }
            self ._runtime_audit .append (entry )
            audit_path =os .environ .get ("FOXCLAW_DATA_DIR","" ).strip ()
            if audit_path :
                try :
                    with open (Path (audit_path )/"execution_mode_audit.jsonl" ,
                    "a" ,encoding ="utf-8")as stream :
                        stream .write (json .dumps (entry ,ensure_ascii =False )+"\n")
                except OSError as exc :
                    # 本地审计写失败不改变业务切换，但保留进程内留痕并向上报告。
                    entry ["audit_write_error"]=str (exc )
            self ._runtime_mode =mode
            self ._runtime_updated_at =effective_at
        return {"mode":mode ,"previous":previous ,
        "effective_at":effective_at ,"restart_required":False }

    def execution_mode_audit (self )->list [dict ]:
        with self ._runtime_lock :
            return [dict (entry )for entry in self ._runtime_audit ]

    def submit (self ,skill ,args :dict ,idempotency_key :str |None =None ):
        return self .svc .submit (skill ,args ,idempotency_key )

    def query_contract (self ,contract_id :str ):
        return self .svc .query_contract (contract_id )

    def query_by_idempotency_key (self ,key :str ):
        return self .svc .query_by_idempotency_key (key )

    def confirm_action (self ,contract_id :str ,decision :str ):
        return self .svc .confirm_action (contract_id ,decision )

    def query_audit (self ,contract_id :str ):
        return self .svc .query_audit (contract_id )

    def claim_execution (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str =""):
        return self .svc .claim_execution (
        contract_id ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )

    def report_execution (self ,contract_id :str ,grant :str ,outcome :str ,
    evidence :dict ):
        return self .svc .report_execution (contract_id ,grant ,outcome ,evidence )

    def journal_entry (self ,contract_id :str ):
        return self .svc .journal_entry (contract_id )

    def journal_binding_matches (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str =""):
        return self .svc .journal .binding_matches (
        contract_id ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )

    def journal_bind_pending (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str =""):
        return self .svc .journal .bind_pending (
        contract_id ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )

    def journal_pending_binding_matches (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str =""):
        return self .svc .journal .pending_binding_matches (
        contract_id ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )

    def mark_executing (self ,contract_id :str ):
        return self .svc .journal .mark_executing (contract_id )

    def mark_uncertain (self ,contract_id :str ,reason :str ):
        return self .svc .journal .mark_uncertain (contract_id ,reason )

        # ── 路由决策 ────────────────────────────────────────────────────────

    def route (self ,skill )->RouteDecision :
        """Resolve requires_audit > authorized skill override > global policy.

        未授权的 skill 声明不得改变用户全局执行策略,尤其不能把 serve/auto 钉回 local。
        """
        with self ._runtime_lock :
            global_mode =self ._runtime_mode or self .execution_backend
        skill_backend =getattr (skill ,"execution_backend",None )
        authorized =bool (getattr (skill ,"execution_backend_authorized",False ))
        if (skill_backend and not authorized
        and global_mode in {"serve","auto"}):
            configured =global_mode
        else :
            configured =skill_backend or global_mode
        if configured not in {"local","serve","auto"}:
            return RouteDecision ("blocked","技能 execution_backend 配置无效")
        if getattr (skill ,"requires_audit",False ):
            if global_mode =="local":
                return RouteDecision ("blocked","此操作要求企业审计；当前为 local 模式，请切换到 serve")
            configured ="serve"
            # 凭证隔离：凭证绑定技能(secret_ref)永不交 Serve
            # 服务端执行——本地长期凭证不进企业边界。仅当租户 health 明确暴露
            # client_delegated 执行能力时放行提交:审批后由认领通道本地精确执行
            # (claim_and_execute),凭证经 Broker 注入,Serve 全链路只见证据。
            # 能力未知/服务端执行 → 维持不变量(serve→blocked / auto→固定本地)。
        if configured !="local":
            self .svc .probe_if_stale ()
        if getattr (skill ,"secret_ref","")and self .svc .executor_mode !="client":
            if configured =="serve":
                return RouteDecision (
                "blocked",
                "凭证绑定技能不可交 Serve 服务端执行(本地长期凭证"
                "不进企业边界);改用 local 后端将经 Broker 受控执行")
            if configured =="auto":
                return RouteDecision (
                "local",
                "凭证绑定技能固定本地执行(经 Broker 受控通道),不走 Serve 服务端")
        if configured =="local":
            return RouteDecision ("local")
        health =self .health ["status"]
        if configured =="serve":
            if health !="ok":
                return RouteDecision ("blocked",f"Serve 健康状态为 {health }，受治理写操作已 fail-closed")
            return RouteDecision ("serve")
        if health =="ok":
            return RouteDecision ("serve")
        if self .strict_downgrade :
            return RouteDecision (
            "blocked",
            f"Serve 健康状态为 {health }；strict 降级保护开启，auto 模式拒绝本地降级")
        if getattr (skill ,"requires_audit",False ):
            return RouteDecision ("blocked",f"此操作要求企业审计；Serve 状态为 {health }，拒绝本地降级")
        self .svc ._record_degradation (getattr (skill ,"id",""),health )
        return RouteDecision ("local",f"Serve 状态为 {health }，已按 auto 规则降级本地执行",True )

    def submit_action (self ,spec ,args :dict ,decision_id :str ="")->dict :
        """desktop/browser 边界共用的 Serve 提交归一化。

        与 SkillAdapter 的 serve 分支同一语义:accepted+requires_approval → needs_approval
        (确认由 Serve 契约审批承担,不走本地 nonce);accepted → submitted;其余一律 blocked。
        授权语义不随执行去处改变;decision_id 随响应回传以便审计关联。
        """
        submitted =self .submit (spec ,args )
        if submitted .category .value =="accepted":
            requires_approval =bool (submitted .data .get ("requires_approval"))
            status ="needs_approval"if requires_approval else "submitted"
            message =(f"已提交审批（契约号：{submitted .contract_id }）"if requires_approval
            else f"已提交 Serve 契约（契约号：{submitted .contract_id }），等待服务端确认")
            return {"ok":False ,"denied":False ,"status":status ,"level":status ,
            "message":message ,"execution_backend":"serve",
            "contract_id":submitted .contract_id ,
            "idempotency_key":submitted .idempotency_key ,
            "decision_id":decision_id ,"data":submitted .data }
        return {"ok":False ,"denied":True ,
        "reason":submitted .message or f"Serve 契约状态：{submitted .status }",
        "level":"blocked","execution_backend":"blocked",
        "contract_id":submitted .contract_id ,
        "idempotency_key":submitted .idempotency_key ,
        "decision_id":decision_id }
