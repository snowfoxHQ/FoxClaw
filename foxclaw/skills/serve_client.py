"""Serve governance MCP 薄客户端:传输、健康监控与不确定性处理。

从 executor.py 拆出(体积门)。路由决策与提交归一化见 executor.py;
本模块只负责「和 Serve 说上话」:五工具调用、健康探针、降级告警、
不确定结果(网络异常后受理状态未知)的记忆与幂等重查。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from urllib .parse import urlparse

from .serve_execution import ServeExecutionClient
from .serve_journal import ServeExecutionJournal
from .serve_types import (
_STATUS_CATEGORIES ,
ServeCategory ,
ServeResult ,
)

__all__ =["ServeClient"]


class ServeClient :
    """Single thin client for the five Serve governance tools."""

    def __init__ (self ,*,serve_url :str |None =None ,
    token :str |None =None ,token_file :str |None =None ,
    health_interval :float |None =None ,client =None ,
    start_monitor :bool =True ,journal =None ):
        self .serve_url =(serve_url if serve_url is not None else
        os .environ .get ("FOXCLAW_SERVE_URL","")).strip ()
        raw_token =token if token is not None else os .environ .get ("FOXCLAW_SERVE_TOKEN","")
        self ._token_file =(token_file if token_file is not None else
        os .environ .get ("FOXCLAW_SERVE_TOKEN_FILE","")).strip ()
        if not raw_token and self ._token_file :
            raw_token =Path (self ._token_file ).expanduser ().read_text (encoding ="utf-8").strip ()
        self ._token =raw_token .strip ()
        self ._client =client
        interval =health_interval if health_interval is not None else float (
        os .environ .get ("FOXCLAW_SERVE_HEALTH_INTERVAL","").strip ()or "30")
        if interval <=0 :
            raise ValueError ("FOXCLAW_SERVE_HEALTH_INTERVAL 必须大于 0")
        self .health_interval =interval
        parsed =urlparse (self .serve_url )
        if self .serve_url and (parsed .scheme not in ("http","https")or not parsed .hostname
        or parsed .username or parsed .password ):
            raise ValueError ("FOXCLAW_SERVE_URL 必须是无内嵌凭证的 http(s) URL")
        self ._health_lock =threading .RLock ()
        self ._health ={"status":"unreachable","checked_at":None ,"reason":"未探测"}
        self ._alert =None
        self ._stop =threading .Event ()
        self ._thread =None
        self ._known_contracts :dict [str ,str ]={}
        self ._uncertain_keys :set [str ]=set ()
        self ._known_lock =threading .Lock ()
        # 认领/执行/回报状态落在可注入的持久 journal(默认仅 standalone 进程内)。
        self .journal =journal if journal is not None else ServeExecutionJournal ()
        self ._execution =ServeExecutionClient (self ._call ,self ._category ,self .journal )
        if start_monitor and self .serve_url and self ._token :
            self ._thread =threading .Thread (target =self ._health_loop ,daemon =True ,
            name ="serve-health")
            self ._thread .start ()
        elif not self .serve_url :
            self ._health ["reason"]="未配置 FOXCLAW_SERVE_URL"
        elif not self ._token :
            self ._health ["reason"]="未配置 Serve bearer token"

    @staticmethod
    def _category (status :str )->ServeCategory :
        return _STATUS_CATEGORIES .get (status ,ServeCategory .UNKNOWN )

    @property
    def health (self )->dict :
        with self ._health_lock :
            return dict (self ._health )

    def health_stale (self )->bool :
        with self ._health_lock :
            checked_at =self ._health .get ("checked_at")
        if checked_at is None :
            return True
        try :
            age =time .time ()-float (checked_at )
        except (TypeError ,ValueError ):
            return True
        return age >=self .health_interval

    def probe_if_stale (self )->bool :
        if not self .health_stale ():
            return False
        self .probe ()
        return True

    @property
    def executor_mode (self )->str |None :
        """租户执行模式(health 能力明细): 'client'=client_delegated / 'server' / None=未知。

        tenant-scoped health 只返回本租户条目;未探测时无该字段 → None。
        """
        with self ._health_lock :
            tenants =dict (self ._health .get ("tenants")or {})
        for info in tenants .values ():
            mode =str ((info or {}).get ("executor")or "").strip ().lower ()
            if mode :
                return mode
        return None

    @property
    def recent_degradation (self )->dict |None :
        with self ._health_lock :
            return dict (self ._alert )if self ._alert else None

    def close (self )->None :
        self ._stop .set ()

    def _headers (self )->dict :
        return {"Authorization":f"Bearer {self ._token }"}

    def _call (self ,tool :str ,args :dict )->dict :
        if self ._client is not None :
            out =self ._client .call_tool (tool ,args )
        else :
            from .mcp_client import call_streamable_http_tool
            out =call_streamable_http_tool (self .serve_url ,self ._headers (),tool ,args ,
            timeout =10.0 )
        if out .get ("isError"):
            raise RuntimeError ("MCP tool returned an error")
        structured =out .get ("structured")
        if isinstance (structured ,dict ):
            return structured
        content =out .get ("content","")
        try :
            decoded =json .loads (content )
        except (TypeError ,ValueError ):
            raise RuntimeError ("MCP tool response was not a structured object")from None
        if not isinstance (decoded ,dict ):
            raise RuntimeError ("MCP tool response was not an object")
        return decoded

    def probe (self )->dict :
        if not self .serve_url or not self ._token :
            state ="unreachable"
            reason ="Serve 地址或 bearer token 未配置"
        else :
            try :
                data =self ._call ("serve_health",{})
                state =data .get ("status")
                if state not in ("ok","degraded"):
                    state ="unreachable"
                    reason ="Serve health 返回未知状态"
                else :
                    reason =""
            except Exception as exc :
                state ="unreachable"
                reason =type (exc ).__name__
        snapshot ={"status":state ,"checked_at":time .time (),"reason":reason }
        if state in ("ok","degraded"):
        # 保留租户能力明细(执行模式等),供路由决策
            try :
                snapshot ["tenants"]=data .get ("tenants")or {}
            except Exception :
                pass
        with self ._health_lock :
            previous =self ._health .get ("status")
            self ._health =snapshot
            if state !="ok":
                self ._alert ={"at":snapshot ["checked_at"],"status":state ,
                "reason":reason or "Serve health degraded"}
            elif previous in ("degraded","unreachable"):
                self ._alert ={"at":snapshot ["checked_at"],"status":"recovered",
                "reason":"Serve health recovered"}
        return dict (snapshot )

    def _health_loop (self )->None :
        while not self ._stop .is_set ():
            self .probe ()
            self ._stop .wait (self .health_interval )

    def _record_degradation (self ,skill_id :str ,status :str )->None :
        alert ={"at":time .time (),"status":status ,"skill_id":skill_id ,
        "message":"auto 模式因 Serve 不可用而降级到本地执行"}
        with self ._health_lock :
            self ._alert =alert

    @staticmethod
    def _operation_args (skill ,args :dict )->dict :
        """Allow only declared operation parameters; exclude task/memory/context payloads."""
        if getattr (skill ,"arg_passthrough",False ):
        # desktop/browser 等边界动作:参数即操作本体,且已按完整参数在本地边界完成授权;
        # Serve 契约必须携带同一参数。声明式白名单只用于技能参数(剥离 context 载荷)。
            return dict (args or {})
        params =getattr (skill ,"params",None )or {}
        properties =params .get ("properties")if isinstance (params ,dict )else None
        allowed =set (properties if isinstance (properties ,dict )else params )
        return {key :value for key ,value in (args or {}).items ()if key in allowed }

    def submit (self ,skill ,args :dict ,idempotency_key :str |None =None )->ServeResult :
        key =idempotency_key or uuid .uuid4 ().hex
        intent =str (getattr (skill ,"id",""))
        operation_args =self ._operation_args (skill ,args )
        with self ._known_lock :
            known_contract_id =self ._known_contracts .get (key )
            previously_uncertain =key in self ._uncertain_keys
        if previously_uncertain and not known_contract_id :
            # 重提前先用第 8 Tool 反查，避免 idempotency_conflict；
            # not_found 是正常结果，允许继续提交。
            try :
                existing =self .query_by_idempotency_key (key )
                contract_id =str (existing .data .get ("contract_id")or "")
                if existing .data .get ("not_found")is True :
                    pass
                elif contract_id :
                    with self ._known_lock :
                        self ._known_contracts [key ]=contract_id
                        self ._uncertain_keys .discard (key )
                    return ServeResult (existing .status ,existing .category ,
                    existing .data ,existing .message ,key )
                else :
                    return ServeResult (existing .status ,existing .category ,
                    existing .data ,existing .message or "幂等键反查结果不确定；未盲目重提" ,
                    key )
            except Exception as exc :
                return ServeResult (
                "unknown_outcome",ServeCategory .UNAVAILABLE ,
                message =f"幂等键反查失败({type (exc ).__name__ })；未盲目重提",
                idempotency_key =key )
            # 只有服务端明确返回 not_found：允许正常提交，不当成错误阻断。
            with self ._known_lock :
                self ._uncertain_keys .discard (key )
        if known_contract_id :
            try :
                previous =self .query_contract (known_contract_id )
                if previous .status =="expired":
                    return ServeResult (
                    "expired",ServeCategory .EXPIRED ,previous .data ,
                    "Serve 契约已过期；未自动换 key 重提，需调用方显式发起新请求",key )
                return ServeResult (previous .status ,previous .category ,previous .data ,
                previous .message ,key )
            except Exception as exc :
                with self ._known_lock :
                    self ._uncertain_keys .add (key )
                return ServeResult (
                "unknown_outcome",ServeCategory .UNAVAILABLE ,
                message =f"Serve 契约查询失败({type (exc ).__name__ })；未重试提交",
                idempotency_key =key )
        try :
            data =self ._call ("serve_submit_action",{
            "action_intent":intent ,
            "args":operation_args ,
            "idempotency_key":key ,
            })
        except Exception as exc :
            with self ._known_lock :
                contract_id =self ._known_contracts .get (key )
            if contract_id :
                try :
                    queried =self .query_contract (contract_id )
                    return ServeResult (queried .status ,queried .category ,queried .data ,
                    queried .message ,key )
                except Exception :
                    pass
            else :
                with self ._known_lock :
                    self ._uncertain_keys .add (key )
            return ServeResult ("unknown_outcome",ServeCategory .UNAVAILABLE ,
            message =f"Serve 请求结果不确定({type (exc ).__name__ })；未自动重试",
            idempotency_key =key )
        status =str (data .get ("status")or "unknown")
        contract_id =str (data .get ("contract_id")or "")
        with self ._known_lock :
            self ._uncertain_keys .discard (key )
            if contract_id :
                self ._known_contracts [key ]=contract_id
        if status =="expired":
            return ServeResult (
            "expired",ServeCategory .EXPIRED ,data ,
            "Serve 契约已过期；未自动换 key 重提，需调用方显式发起新请求",key )
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""),key )

    def query_contract (self ,contract_id :str )->ServeResult :
        data =self ._call ("serve_query_contract",{"contract_id":contract_id })
        status =str (data .get ("status")or "unknown")
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""))

    def query_by_idempotency_key (self ,key :str )->ServeResult :
        """第 8 Tool：重提前反查幂等键。

        仅服务端明确返回 not_found 才标记为可重提；unauthenticated / rejected
        等不能证明键不存在，不得据此盲目重提。
        """
        data =self ._call ("serve_query_by_idempotency_key",
        {"idempotency_key":key })
        status =str (data .get ("status")or "unknown")
        normalized =dict (data )
        normalized .pop ("request_fingerprint",None )
        normalized ["contract_id"]=data .get ("contract_id")or None
        normalized ["status"]=status
        normalized ["request_fingerprint_truncated"]=data .get ("request_fingerprint")or None
        normalized ["not_found"]=status == "not_found"
        return ServeResult (status ,self ._category (status ),normalized ,
        str (data .get ("reason")or ""),key )

    def confirm_action (self ,contract_id :str ,decision :str )->ServeResult :
        data =self ._call ("serve_confirm_action",{
        "contract_id":contract_id ,"decision":decision ,
        })
        status =str (data .get ("status")or "unknown")
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""))

    def query_audit (self ,contract_id :str )->ServeResult :
        data =self ._call ("serve_query_audit",{"contract_id":contract_id })
        status =str (data .get ("status")or "unknown")
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""))

        # ── 客户端委派：认领/回报 ─────────────────────────────────────────

    def journal_entry (self ,contract_id :str )->dict |None :
        return self ._execution .journal_entry (contract_id )

    def claim_execution (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str ="")->ServeResult :
        return self ._execution .claim_execution (
        contract_id ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )

    def report_execution (self ,contract_id :str ,grant :str ,outcome :str ,
    evidence :dict )->ServeResult :
        return self ._execution .report_execution (
        contract_id ,grant ,outcome ,evidence )
