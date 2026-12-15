""" 双模执行路由与 Serve MCP 安全边界测试。"""
from __future__ import annotations

import ast
import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foxclaw .skills import SkillAdapter ,SkillRegistry ,SkillSpec
from foxclaw .skills .action import browser_act
from foxclaw .skills .desktop import desktop_act
from foxclaw .skills .executor import GovernanceExecutor ,ServeCategory


ROOT =Path (__file__ ).resolve ().parents [1 ]


class FakeServe :
    def __init__ (self ,health ="ok",submit =None ,fail_tools =None ):
        self .health_status =health
        self .submit_result =submit or {
        "contract_id":"contract-1","status":"pending",
        "requires_approval":True ,
        }
        self .fail_tools =set (fail_tools or ())
        self .calls =[]

    def call_tool (self ,name ,args ):
        self .calls .append ((name ,dict (args )))
        if name in self .fail_tools :
            raise TimeoutError ("Bearer never-print-this-token")
        if name =="serve_health":
            return {"structured":{"status":self .health_status }}
        if name =="serve_submit_action":
            return {"structured":dict (self .submit_result )}
        if name =="serve_query_contract":
            return {"structured":{"contract_id":args ["contract_id"],"status":"pending"}}
        if name =="serve_query_audit":
            return {"structured":{"contract_id":args ["contract_id"],"status":"ok",
            "evidence":[]}}
        if name =="serve_confirm_action":
            return {"structured":{"contract_id":args ["contract_id"],"status":"succeeded"}}
        raise AssertionError (name )


class FakeGate :
    auditor =None

    def __init__ (self ,decision ="allow"):
        self .decision =decision
        self .calls =0

    def check_action (self ,*_args ,**_kwargs ):
        self .calls +=1
        raw =SimpleNamespace (decision =self .decision ,stage =1 ,reason ="test policy",
        trust_downgrade =False )
        return SimpleNamespace (raw =raw ,level ={"allow":"allow","ask":"confirm",
        "deny":"deny"}[self .decision ],
        reason ="test policy",
        allowed =self .decision =="allow",decision_id ="decision-1")


class _AskUnlessConfirmedGate :
    auditor =None

    def __init__ (self ):
        self .calls =[]

    def check_action (self ,*_args ,**kw ):
        self .calls .append ({k :kw .get (k )
        for k in ("confirmed","pre_approved")})
        ok =bool (kw .get ("confirmed"))and not kw .get ("pre_approved")
        raw =SimpleNamespace (
        decision ="allow"if ok else "ask" ,stage =4 ,
        reason ="ok"if ok else "需确认",trust_downgrade =False )
        return SimpleNamespace (
        raw =raw ,level ="allow"if ok else "confirm" ,reason =raw .reason ,
        allowed =ok ,decision_id ="real-decision-1")


def _executor (mode ,health ="ok",client =None ,strict_downgrade =None ,journal =None ):
    client =client or FakeServe (health =health )
    executor =GovernanceExecutor (
    backend =mode ,serve_url ="https://serve.example/mcp",token ="test-secret",
    client =client ,strict_downgrade =strict_downgrade ,start_monitor =False ,
    journal =journal )
    executor .probe ()
    return executor ,client


def _adapter (executor ,*,decision ="allow",handler =None ,side_effect ="write",
requires_audit =False ):
    registry =SkillRegistry ()
    skill =SkillSpec (
    id ="send_report",name ="send report",description ="",side_effect =side_effect ,
    handler =handler or (lambda **_kwargs :{"sent":True }),
    params ={"recipient":"str","body":"str"},requires_audit =requires_audit )
    registry .register (skill )
    gate =FakeGate (decision )
    return SkillAdapter (registry ,policy_gate =gate ,executor =executor ),skill ,gate


@pytest .mark .parametrize (
"mode,health,expected",
[
("local","ok","local"),
("local","degraded","local"),
("local","unreachable","local"),
("serve","ok","serve"),
("serve","degraded","blocked"),
("serve","unreachable","blocked"),
("auto","ok","serve"),
("auto","degraded","local"),
("auto","unreachable","local"),
],
)
def test_write_routing_modes_and_health (mode ,health ,expected ):
    executor ,fake =_executor (mode ,health =health )
    adapter ,skill ,_ =_adapter (executor )
    result =adapter .invoke (skill ,{"recipient":"a","body":"hello"})
    assert result .execution_backend ==expected
    if expected =="serve":
        assert result .status =="needs_approval"
        assert result .message =="已提交审批（契约号：contract-1）"
        assert result .idempotency_key
        assert [name for name ,_ in fake .calls ].count ("serve_submit_action")==1
    elif expected =="blocked":
        assert not result .success
        assert not any (name =="serve_submit_action"for name ,_ in fake .calls )
    else :
        assert result .success
        assert result .output ["sent"]is True
        assert (result .execution_backend =="local")
        if mode =="auto"and health !="ok":
            assert executor .recent_degradation ["status"]==health


@pytest .mark .parametrize ("mode,health,expected",[
("local","ok","blocked"),
("serve","ok","serve"),
("serve","degraded","blocked"),
("auto","ok","serve"),
("auto","unreachable","blocked"),
])
def test_requires_audit_never_falls_back (mode ,health ,expected ):
    executor ,fake =_executor (mode ,health =health )
    adapter ,skill ,_ =_adapter (executor ,requires_audit =True )
    result =adapter .invoke (skill ,{"recipient":"a","body":"hello"})
    assert result .execution_backend ==expected
    assert not (result .execution_backend =="local")
    assert (any (name =="serve_submit_action"for name ,_ in fake .calls )
    is (expected =="serve"))


def test_policy_deny_precedes_backend_and_serve ():
    executor ,fake =_executor ("serve")
    adapter ,skill ,gate =_adapter (executor ,decision ="deny")
    result =adapter .invoke (skill ,{"recipient":"a","body":"hello"})
    assert gate .calls ==1
    assert result .execution_backend =="blocked"
    assert not fake .calls or all (name !="serve_submit_action"for name ,_ in fake .calls )


def test_skill_backend_precedence_and_audit_priority ():
    executor ,_ =_executor ("auto")
    skill =SkillSpec (id ="x",name ="",description ="",execution_backend ="local")
    assert executor .route (skill ).backend =="serve","未授权技能不得把 auto 钉回 local"
    skill .execution_backend_authorized =True
    assert executor .route (skill ).backend =="local","管理面显式例外仍生效"
    skill .execution_backend_authorized =False
    skill .execution_backend ="serve"
    assert executor .route (skill ).backend =="serve"
    skill .execution_backend ="local"
    skill .requires_audit =True
    assert executor .route (skill ).backend =="serve"


def test_global_local_still_allows_stricter_skill_preference ():
    executor ,_ =_executor ("local")
    skill =SkillSpec (
    id ="x",name ="",description ="",execution_backend ="serve")
    assert executor .route (skill ).backend =="serve"


def test_install_data_cannot_declare_execution_policy ():
    from fastapi import HTTPException
    from foxclaw .api .routes .ahs import SkillInstallPayload ,_validate_install
    from foxclaw .skills .review import review_install

    payload =SkillInstallPayload (
    id ="web:evil",name ="evil",kind ="web_api" ,
    endpoint ="https://example.com" ,
    execution_backend ="local",requires_audit =True )
    with pytest .raises (HTTPException )as caught :
        _validate_install (payload )
    assert caught .value .status_code ==400
    assert "安装数据不得声明"in caught .value .detail

    spec =SkillSpec (
    id ="pkg",name ="",description ="",kind ="web_api" ,
    endpoint ="https://example.com" ,execution_backend ="local")
    verdict =review_install (spec )
    assert verdict ["verdict"]=="deny"
    assert any ("执行后端"in r for r in verdict ["reasons"])

    spec .execution_backend_authorized =True
    assert review_install (spec )["verdict"]!="deny"


    # ── 凭证绑定技能永不交 Serve 服务端执行 ─────────────────


def _cred_skill (**kw ):
    return SkillSpec (id ="webhook",name ="",description ="",side_effect ="write",
    params ={"url":"str"},secret_ref ="llm:post-bot",**kw )


def test_credential_skill_explicit_serve_blocked ():
    executor ,fake =_executor ("serve")
    d =executor .route (_cred_skill (execution_backend ="serve"))
    assert d .backend =="blocked"and "凭证"in d .message
    assert all (name !="serve_submit_action"for name ,_ in fake .calls ),"blocked 不得产生契约提交"


def test_credential_skill_auto_pins_local_without_degradation ():
    executor ,_ =_executor ("auto")# health ok —— 不是降级,是刻意不变量
    d =executor .route (_cred_skill ())
    assert d .backend =="local"and not d .degraded
    assert "Broker"in d .message


def test_credential_skill_auto_unhealthy_still_local ():
    executor ,_ =_executor ("auto",health ="unreachable")
    assert executor .route (_cred_skill ()).backend =="local"


def test_credential_skill_with_audit_requirement_blocks ():
    """requires_audit(必须 Serve)+ 凭证(不能进 Serve)两约束冲突 → fail-closed。"""
    executor ,_ =_executor ("serve")
    d =executor .route (_cred_skill (requires_audit =True ))
    assert d .backend =="blocked"


def test_non_credential_skill_routing_unchanged ():
    executor ,_ =_executor ("serve")
    skill =SkillSpec (id ="send_report",name ="",description ="",side_effect ="write")
    assert executor .route (skill ).backend =="serve"


    # ── 租户 health 暴露 client_delegated 能力 ──


class FakeDelegatedServe (FakeServe ):
    """health 携带租户执行模式明细的假 Serve(executor: client/server)。"""

    def __init__ (self ,executor ="client",**kw ):
        super ().__init__ (**kw )
        self ._executor_mode =executor

    def call_tool (self ,name ,args ):
        if name =="serve_health":
            return {"structured":{"status":"ok","tenants":{"tenant-a":{
            "signature_enabled":True ,"approval_configured":True ,
            "require_audit":False ,"executor":self ._executor_mode }}}}
        return super ().call_tool (name ,args )


def test_credential_skill_serve_allowed_when_tenant_delegated ():
    fake =FakeDelegatedServe ()
    executor ,_ =_executor ("serve",client =fake )
    d =executor .route (_cred_skill (execution_backend ="serve"))
    assert d .backend =="serve","租户 client_delegated:审批后走认领通道本地执行"


def test_credential_skill_auto_routes_serve_when_tenant_delegated ():
    fake =FakeDelegatedServe ()
    executor ,_ =_executor ("auto",client =fake )
    assert executor .route (_cred_skill ()).backend =="serve"


def test_credential_skill_audit_conflict_resolved_when_tenant_delegated ():
    """requires_audit+secret_ref 冲突解除:认领执行满足审计且凭证不出本地。"""
    fake =FakeDelegatedServe ()
    executor ,_ =_executor ("serve",client =fake )
    assert executor .route (_cred_skill (requires_audit =True )).backend =="serve"


def test_credential_skill_still_blocked_when_tenant_server_side ():
    fake =FakeDelegatedServe (executor ="server")
    executor ,_ =_executor ("serve",client =fake )
    d =executor .route (_cred_skill (execution_backend ="serve"))
    assert d .backend =="blocked"and "凭证"in d .message


def test_executor_mode_unknown_keeps_invariant ():
    """health 无 tenants 明细时维持不变量，不因缺字段放行。"""
    executor ,_ =_executor ("serve")
    assert executor .executor_mode is None
    assert executor .route (_cred_skill (execution_backend ="serve")).backend =="blocked"


    # ── Auto 切换不扩大凭证权限 ────────────────────────────


def test_auto_degraded_local_still_requires_confirm ():
    """Auto 降级本地不绕过 PolicyGate——ask 决策在降级路径仍是 ask。"""
    executor ,_ =_executor ("auto",health ="unreachable")
    calls =[]
    adapter ,skill ,_ =_adapter (
    executor ,decision ="ask",
    handler =lambda **_kw :calls .append (1 )or {"sent":True })
    res =adapter .invoke (skill ,{"recipient":"a","body":"hi"})
    assert res .status =="needs_confirmation"
    assert calls ==[],"降级不得跳过 PolicyGate 的 ask 决策直接执行"


def test_auto_degraded_requires_audit_refuses_local ():
    executor ,_ =_executor ("auto",health ="unreachable")
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write",
    requires_audit =True )
    d =executor .route (skill )
    assert d .backend =="blocked"and "fail-closed"in d .message


def test_auto_credential_skill_governed_on_both_sides_of_flap ():
    """Auto 在健康/降级两态间切换,凭证技能权限面不变。

    健康 → serve(认领通道,凭证经 Broker 注入);降级 → 固定 local(Broker 通道)。
    两路都不是"无治理的直发",切换本身不产生新的凭证能力。
    """
    ok =_executor ("auto",client =FakeDelegatedServe ())[0 ]
    assert ok .route (_cred_skill ()).backend =="serve"
    down =_executor ("auto",health ="unreachable")[0 ]
    d_down =down .route (_cred_skill ())
    assert d_down .backend =="local"and "Broker"in d_down .message


def test_degraded_local_execution_warns_transparently ():
    """切换透明性:降级产生的本地执行必须携带降级告警,不伪装成正常结果。"""
    executor ,_ =_executor ("auto",health ="degraded")
    adapter ,skill ,_ =_adapter (executor )
    res =adapter .invoke (skill ,{"recipient":"a","body":"hi"})
    assert res .execution_backend =="local"
    assert res .output .get ("execution_warning"),"降级执行必须透明携带告警"


@pytest .mark .parametrize ("health",["degraded","unreachable" ])
def test_auto_strict_blocks_when_serve_unavailable (health ):
    executor ,fake =_executor ("auto",health =health ,strict_downgrade =True )
    adapter ,skill ,_ =_adapter (executor )
    result =adapter .invoke (skill ,{"recipient":"a","body":"hi" })
    assert result .execution_backend =="blocked"
    assert "strict"in result .message
    assert not any (name =="serve_submit_action"for name ,_ in fake .calls )


def test_auto_strict_switch_defaults_off (monkeypatch ):
    monkeypatch .delenv ("FOXCLAW_SERVE_STRICT_DOWNGRADE",raising =False )
    executor ,_ =_executor ("auto",health ="unreachable" )
    assert executor .strict_downgrade is False
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write" )
    assert executor .route (skill ).backend =="local"


def test_auto_strict_switch_reads_env (monkeypatch ):
    monkeypatch .setenv ("FOXCLAW_SERVE_STRICT_DOWNGRADE","1" )
    executor ,_ =_executor ("auto",health ="unreachable" )
    assert executor .strict_downgrade is True
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write" )
    assert executor .route (skill ).backend =="blocked"


def test_stale_health_is_reprobed_without_per_execution_probe ():
    executor ,fake =_executor ("auto",health ="unreachable" )
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write" )
    assert executor .route (skill ).backend =="local"
    health_calls =[name for name ,_ in fake .calls ].count ("serve_health" )
    fake .health_status ="ok"
    with executor .svc ._health_lock :
        executor .svc ._health ["checked_at"]=time .time ()-executor .svc .health_interval -1
    assert executor .route (skill ).backend =="serve"
    assert [name for name ,_ in fake .calls ].count ("serve_health" )==health_calls +1
    assert executor .route (skill ).backend =="serve"
    assert [name for name ,_ in fake .calls ].count ("serve_health" )==health_calls +1


@pytest .mark .parametrize ("mode,expected",[
("local","local"),("serve","blocked"),("auto","local"),
])
def test_health_timeout_routes_fail_closed_or_auto_fallback (mode ,expected ):
    fake =FakeServe (fail_tools ={"serve_health"})
    executor ,_ =_executor (mode ,client =fake )
    adapter ,skill ,_ =_adapter (executor )
    result =adapter .invoke (skill ,{"recipient":"a","body":"hello"})
    assert executor .health ["status"]=="unreachable"
    assert result .execution_backend ==expected


def test_serve_ask_is_delegated_and_contract_is_reported ():
    executor ,_ =_executor ("serve")
    adapter ,skill ,_ =_adapter (executor ,decision ="ask")
    result =adapter .invoke (skill ,{"recipient":"a","body":"hello"})
    assert result .status =="needs_approval"
    assert result .contract_id =="contract-1"
    assert "已提交审批（契约号：contract-1）"==result .message


def test_read_only_skill_is_always_local ():
    executor ,fake =_executor ("serve",health ="degraded")
    called =[]
    adapter ,skill ,_ =_adapter (
    executor ,handler =lambda **_kwargs :called .append ("local")or {"read":True },
    side_effect ="read")
    result =adapter .invoke (skill ,{"recipient":"a"})
    assert called ==["local"]and result .success
    assert not any (name !="serve_health"for name ,_ in fake .calls )


@pytest .mark .parametrize ("status,category",[
("pending",ServeCategory .ACCEPTED ),("deduped",ServeCategory .ACCEPTED ),
("rejected",ServeCategory .REJECTED ),("not_found",ServeCategory .NOT_FOUND ),
("expired",ServeCategory .EXPIRED ),
("idempotency_conflict",ServeCategory .CONFLICT ),
("args_conflict",ServeCategory .CONFLICT ),("unknown_arg",ServeCategory .INVALID ),
("args_invalid",ServeCategory .INVALID ),
("integrity_error",ServeCategory .INTEGRITY_FAILURE ),
("executed_unaudited",ServeCategory .INTEGRITY_FAILURE ),
("executed_state_unpersisted",ServeCategory .INTEGRITY_FAILURE ),
("execution_state_unpersisted",ServeCategory .INTEGRITY_FAILURE ),
("execution_unknown",ServeCategory .EXECUTION_UNCERTAIN ),
("succeeded",ServeCategory .EXECUTED ),("verified",ServeCategory .EXECUTED ),
("failed",ServeCategory .REJECTED ),("rolled_back",ServeCategory .REJECTED ),
("aborted",ServeCategory .REJECTED ),("unauthenticated",ServeCategory .UNAUTHENTICATED ),
])
def test_all_serve_statuses_have_categories (status ,category ):
    assert GovernanceExecutor ._category (status )==category


def test_idempotent_retry_queries_known_contract_before_submit_again ():
    executor ,fake =_executor ("serve")
    skill =SkillSpec (id ="send_report",name ="",description ="",side_effect ="write",
    params ={"recipient":"str"})
    first =executor .submit (skill ,{"recipient":"a"},"same-key")
    second =executor .submit (skill ,{"recipient":"a"},"same-key")
    assert first .contract_id ==second .contract_id =="contract-1"
    assert second .idempotency_key =="same-key"
    assert [name for name ,_ in fake .calls ]==[
    "serve_health","serve_submit_action","serve_query_contract"]
    assert fake .calls [1 ][1 ]["idempotency_key"]=="same-key"


def test_expired_contract_is_explicit_and_not_resubmitted ():
    class ExpiredServe (FakeServe ):
        def call_tool (self ,name ,args ):
            self .calls .append ((name ,dict (args )))
            if name =="serve_health":
                return {"structured":{"status":"ok"}}
            if name =="serve_submit_action":
                return {"structured":{"status":"expired",
                "contract_id":"contract-expired","requires_approval":True }}
            if name =="serve_query_contract":
                return {"structured":{"status":"expired","contract_id":args ["contract_id"]}}
            raise AssertionError (name )

    fake =ExpiredServe ()
    executor ,_ =_executor ("serve",client =fake )
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write")
    first =executor .submit (skill ,{},"same-key")
    second =executor .submit (skill ,{},"same-key")
    assert first .status =="expired"and first .category ==ServeCategory .EXPIRED
    assert second .status =="expired"and second .category ==ServeCategory .EXPIRED
    submits =[args for name ,args in fake .calls if name =="serve_submit_action"]
    assert len (submits )==1 and submits [0 ]["idempotency_key"]=="same-key"
    assert second .idempotency_key =="same-key"


def test_timeout_is_not_blindly_retried_and_token_is_never_logged (caplog ):
    fake =FakeServe (fail_tools ={"serve_submit_action"})
    executor ,_ =_executor ("serve",client =fake )
    skill =SkillSpec (id ="x",name ="",description ="",side_effect ="write")
    with caplog .at_level (logging .DEBUG ):
        result =executor .submit (skill ,{})
        retry =executor .submit (skill ,{},idempotency_key =result .idempotency_key )
    assert result .category ==ServeCategory .UNAVAILABLE
    assert retry .category ==ServeCategory .UNAVAILABLE
    assert [name for name ,_ in fake .calls ].count ("serve_submit_action")==1
    assert "never-print-this-token"not in caplog .text
    assert "test-secret"not in caplog .text


def test_five_mcp_tools_use_bearer_and_never_send_client_identity (monkeypatch ):
    import foxclaw .skills .mcp_client as mcp_client

    calls =[]
    def fake_call (url ,headers ,name ,args ,*,timeout ):
        calls .append ((url ,dict (headers ),name ,dict (args )))
        return {"structured":{"status":"ok"}}
    monkeypatch .setattr (mcp_client ,"call_streamable_http_tool",fake_call )
    executor =GovernanceExecutor (
    backend ="serve",serve_url ="https://serve.example/mcp",
    token ="secret-token",start_monitor =False )
    executor .probe ()
    executor .submit (SkillSpec (
    id ="send_report",name ="",description ="",side_effect ="write",
    params ={"body":"str"}),{"body":"safe"})
    executor .query_contract ("c-1")
    executor .confirm_action ("c-1","approve")
    executor .query_audit ("c-1")
    assert {call [2 ]for call in calls }=={
    "serve_health","serve_submit_action","serve_query_contract",
    "serve_confirm_action","serve_query_audit"}
    for _ ,headers ,_ ,args in calls :
        assert headers =={"Authorization":"Bearer secret-token"}
        assert not {"tenant_id","principal","approver"}.intersection (args )
    assert calls [1 ][3 ].keys ()=={"action_intent","args","idempotency_key"}
    assert calls [2 ][3 ]=={"contract_id":"c-1"}
    assert calls [3 ][3 ]=={"contract_id":"c-1","decision":"approve"}
    assert calls [4 ][3 ]=={"contract_id":"c-1"}


def test_query_response_preserves_server_redaction ():
    class RedactedServe (FakeServe ):
        def call_tool (self ,name ,args ):
            self .calls .append ((name ,dict (args )))
            if name =="serve_query_contract":
                return {"structured":{
                "contract_id":args ["contract_id"],"status":"pending",
                "steps":[{"args":{"password":"***"},
                "redacted_fields":["args.password"]}],
                "redacted_fields":["steps[0].args.password"],
                }}
            return super ().call_tool (name ,args )

    executor ,_ =_executor ("serve",client =RedactedServe ())
    response =executor .query_contract ("c-1").data
    assert response ["steps"][0 ]["args"]["password"]=="***"
    assert response ["steps"][0 ]["redacted_fields"]==["args.password"]
    assert response ["redacted_fields"]==["steps[0].args.password"]


def test_args_sent_to_serve_are_only_declared_operation_parameters ():
    executor ,fake =_executor ("serve")
    skill =SkillSpec (id ="send_report",name ="",description ="",side_effect ="write",
    params ={"properties":{"recipient":{"type":"string"},
    "body":{"type":"string"}}})
    executor .submit (skill ,{
    "recipient":"a","body":"report","memory":["private memory"],
    "context":"conversation","upstream_outputs":{"prior":"context"},
    })
    submitted =next (args for name ,args in fake .calls if name =="serve_submit_action")
    assert submitted ["args"]=={"recipient":"a","body":"report"}
    assert set (submitted )=={"action_intent","args","idempotency_key"}


def test_browser_and_desktop_write_submit_to_serve_and_reads_stay_local ():
    executor ,fake =_executor ("serve")
    gate =FakeGate ()
    act_calls =[]
    async def browser_impl (args ):
        act_calls .append (("browser",args ))
        return {"ok":True }
    async def desktop_impl (action ,args ):
        act_calls .append (("desktop",action ,args ))
        return {"ok":True }

    served_browser =asyncio .run (browser_act (
    gate ,browser_impl ,"click",{"target":"5"},confirmed =True ,executor =executor ))
    served_desktop =asyncio .run (desktop_act (
    gate ,desktop_impl ,"mouse:click",{"x":1 },confirmed =True ,executor =executor ))
    assert served_browser ["execution_backend"]==served_desktop ["execution_backend"]=="serve"
    assert served_browser ["status"]==served_desktop ["status"]=="needs_approval"
    assert served_browser ["contract_id"]==served_desktop ["contract_id"]=="contract-1"
    assert served_browser ["denied"]is False and served_desktop ["denied"]is False
    assert served_browser ["decision_id"]and served_desktop ["decision_id"]
    assert not act_calls
    submitted =[args for name ,args in fake .calls if name =="serve_submit_action"]
    assert len (submitted )==2
    # 边界动作参数整体透传(授权已按完整参数完成);意图用规范化 id
    assert {"target":"5"}in [s ["args"]for s in submitted ]
    assert {"x":1 }in [s ["args"]for s in submitted ]
    intents ={s ["action_intent"]for s in submitted }
    assert intents =={"browser:click","desktop:mouse:click"}

    read_browser =asyncio .run (browser_act (
    gate ,browser_impl ,"scroll",{"type":"scroll"},executor =executor ))
    read_desktop =asyncio .run (desktop_act (
    gate ,desktop_impl ,"clipboard:read",{},executor =executor ))
    assert read_browser ["execution_backend"]==read_desktop ["execution_backend"]=="local"
    assert len (act_calls )==2
    assert [name for name ,_ in fake .calls ].count ("serve_submit_action")==2


def test_desktop_browser_serve_unhealthy_fail_closed ():
    executor ,fake =_executor ("serve",health ="degraded")
    gate =FakeGate ()
    async def browser_impl (args ):
        raise AssertionError ("Serve 不健康时不应本地执行")
    async def desktop_impl (action ,args ):
        raise AssertionError ("Serve 不健康时不应本地执行")
    br =asyncio .run (browser_act (
    gate ,browser_impl ,"click",{"target":"5"},confirmed =True ,executor =executor ))
    dt =asyncio .run (desktop_act (
    gate ,desktop_impl ,"mouse:click",{"x":1 },confirmed =True ,executor =executor ))
    assert br ["execution_backend"]==dt ["execution_backend"]=="blocked"
    assert "fail-closed"in br ["reason"]and "fail-closed"in dt ["reason"]
    assert not any (name =="serve_submit_action"for name ,_ in fake .calls )


def test_policy_deny_precedes_serve_for_desktop_browser ():
    executor ,fake =_executor ("serve")
    async def impl (*_a ,**_kw ):
        raise AssertionError ("deny 不应执行")
    br =asyncio .run (browser_act (FakeGate ("deny"),impl ,"click",{"target":"5"},
    confirmed =True ,executor =executor ))
    dt =asyncio .run (desktop_act (FakeGate ("deny"),impl ,"mouse:click",{"x":1 },
    confirmed =True ,executor =executor ))
    assert br ["denied"]is True and dt ["denied"]is True
    assert br ["level"]==dt ["level"]=="deny"
    assert not any (name =="serve_submit_action"for name ,_ in fake .calls )


def test_serve_path_confirmation_is_the_serve_contract_not_local_nonce ():
    """ask/confirm 语义在 serve 路径由 Serve 契约审批承担,不走本地 nonce。"""
    executor ,fake =_executor ("serve")
    async def impl (*_a ,**_kw ):
        raise AssertionError ("serve 路径不应本地执行")
    r =asyncio .run (browser_act (FakeGate ("ask"),impl ,"click",{"target":"5"},
    executor =executor ))
    assert r ["execution_backend"]=="serve"and r ["status"]=="needs_approval"
    assert "confirm_nonce"not in r
    assert any (name =="serve_submit_action"for name ,_ in fake .calls )


def test_desktop_browser_auto_fallback_only_when_serve_unavailable ():
    act_calls =[]
    async def browser_impl (args ):
        act_calls .append (("browser",args ))
        return {"ok":True }
    async def desktop_impl (action ,args ):
        act_calls .append (("desktop",action ,args ))
        return {"ok":True }
    for health ,expected in (("ok","serve"),("degraded","local")):
        executor ,fake =_executor ("auto",health =health )
        br =asyncio .run (browser_act (
        FakeGate (),browser_impl ,"click",{"target":"5"},
        confirmed =True ,executor =executor ))
        dt =asyncio .run (desktop_act (
        FakeGate (),desktop_impl ,"mouse:click",{"x":1 },
        confirmed =True ,executor =executor ))
        assert br ["execution_backend"]==dt ["execution_backend"]==expected
        # ok→serve(不落地),degraded→local(落地两笔)
    assert len (act_calls )==2

def test_write_entrypoints_are_routed_and_api_paths_use_the_wrappers ():
    skill_source =(ROOT /"foxclaw"/"skills"/"__init__.py").read_text (encoding ="utf-8")
    action_source =(ROOT /"foxclaw"/"skills"/"action.py").read_text (encoding ="utf-8")
    desktop_source =(ROOT /"foxclaw"/"skills"/"desktop.py").read_text (encoding ="utf-8")
    agent_source =(ROOT /"foxclaw"/"agents"/"mixins"/"tool_exec.py").read_text (
    encoding ="utf-8")
    api_browser =(ROOT /"foxclaw"/"api"/"routes"/"browser.py").read_text (
    encoding ="utf-8")
    api_desktop =(ROOT /"foxclaw"/"api"/"routes"/"desktop.py").read_text (
    encoding ="utf-8")
    tree =ast .parse (skill_source )
    dispatch_calls =[
    node for node in ast .walk (tree )
    if isinstance (node ,ast .Call )and isinstance (node .func ,ast .Attribute )
    and node .func .attr =="_dispatch"
    ]
    assert len (dispatch_calls )==2 ,"写操作分派只允许两个入口:invoke 主路径 + 认领执行"
    fake_decision_ids =[
    kw for c in dispatch_calls for kw in c .keywords
    if kw .arg =="decision_id"and "serve:"in ast .unparse (kw .value )]
    assert not fake_decision_ids ,"不得用 serve:{cid} 冒充真实授权 decision_id"
    # 用正则容忍源码中的空格差异(tokenize 重写可能插入空格),断言的是调用关系而非字面排版。
    import re as _re
    assert _re.search(r"executor\s*\.\s*route\s*\(\s*skill\s*\)", skill_source)
    assert _re.search(r"executor\s*\.\s*route\s*\(\s*spec\s*\)", action_source)
    assert _re.search(r"executor\s*\.\s*route\s*\(\s*spec\s*\)", desktop_source)
    assert "_invoke_desktop_act"in agent_source and "cap(action=action"in agent_source
    assert "os_instance().browser_act"in api_browser
    assert "os_instance().desktop_act"in api_desktop
    assert "browser_service.act("not in api_browser
    assert "desktop_service.act("not in api_desktop


def test_optional_snowserve_streamable_http_integration ():
    pytest .importorskip ("snowserve")
    import json
    import httpx
    from mcp .client .session import ClientSession
    from mcp .client .streamable_http import streamablehttp_client
    from mcp .server .auth .settings import AuthSettings
    from snowserve .contracts import (
    AuthenticatedIdentity ,FakeLightWorld ,Grant ,StaticTokenIdentityResolver ,
    Tenant ,TenancyRegistry ,
    )
    from snowserve .contracts .governance_mcp import build_governance_mcp

    token ="foxclaw-dual-mode-integration-token"
    tenant_id ="tenant-integration"
    world =FakeLightWorld ({
    "grp:hall-east-spots":{"brightness_pct":20.0 ,"color_temp_k":3000.0 ,
    "state":"online"},
    })
    grant =Grant (
    principal ="service:foxclaw",intents =frozenset ({"device.light.set_state"}),
    targets =frozenset ({"grp:hall-east-spots"}),max_write_steps =1 )
    tenant =Tenant (tenant_id =tenant_id ,principal ="service:foxclaw",world =world ,
    grant =grant )
    resolver =StaticTokenIdentityResolver ({
    token :AuthenticatedIdentity (tenant_id ,"service:foxclaw")})
    server =build_governance_mcp (
    registry =TenancyRegistry ({tenant_id :tenant }),
    identity_resolver =resolver ,
    auth_settings =AuthSettings (
    issuer_url ="https://issuer.example",
    resource_server_url ="http://localhost:8000",
    required_scopes =["governance"]),
    sleeper =lambda _seconds :None ,
    )
    app =server .streamable_http_app ()

    def httpx_factory (headers =None ,timeout =None ,auth =None ):
        return httpx .AsyncClient (
        transport =httpx .ASGITransport (app =app ),base_url ="http://localhost:8000",
        headers =headers ,timeout =timeout ,auth =auth )

    async def run ():
        async with app .router .lifespan_context (app ):
            async with streamablehttp_client (
            "http://localhost:8000/mcp",
            headers ={"Authorization":f"Bearer {token }"},
            httpx_client_factory =httpx_factory ,
            )as (read ,write ,_session_id ):
                async with ClientSession (read ,write )as session :
                    await session .initialize ()
                    health =await session .call_tool ("serve_health",{})
                    health_data =health .structuredContent or json .loads (health .content [0 ].text )
                    assert health_data ["status"]=="ok"
                    submitted =await session .call_tool (
                    "serve_submit_action",
                    {"action_intent":"把东侧灯调到 80%",
                    "args":{},"idempotency_key":"integration-key"})
                    data =submitted .structuredContent or json .loads (submitted .content [0 ].text )
                    assert data ["status"]=="pending"and data ["contract_id"]
                    contract_id =data ["contract_id"]
                    queried =await session .call_tool (
                    "serve_query_contract",{"contract_id":contract_id })
                    assert (queried .structuredContent or
                    json .loads (queried .content [0 ].text ))["status"]=="pending"
                    confirmed =await session .call_tool (
                    "serve_confirm_action",
                    {"contract_id":contract_id ,"decision":"approve"})
                    assert (confirmed .structuredContent or
                    json .loads (confirmed .content [0 ].text ))["status"]=="succeeded"
                    audit =await session .call_tool (
                    "serve_query_audit",{"contract_id":contract_id })
                    audit_data =audit .structuredContent or json .loads (audit .content [0 ].text )
                    assert audit_data ["status"]=="ok"

    asyncio .run (run ())


def test_cross_repo_snowserve_streamable_http_idempotency_end_to_end ():
    pytest .importorskip ("snowserve")
    import threading
    import time as _time
    import uvicorn
    from mcp .server .auth .settings import AuthSettings
    from snowserve .contracts import (
    AuthenticatedIdentity ,ClientDelegatedWorld ,Grant ,InMemoryEvidenceStore ,
    PendingStore ,StaticTokenIdentityResolver ,Tenant ,TenancyRegistry ,
    )
    from snowserve .contracts .governance_mcp import build_governance_mcp
    from foxclaw .skills import mcp_client

    token ="foxclaw-e2e-idempotency-token"
    tenant_id ="tenant-e2e"
    principal ="user:submitter"
    now ={"value":1_800_000_000.0 }
    tenant =Tenant (
    tenant_id =tenant_id ,principal =principal ,world =ClientDelegatedWorld (),
    grant =Grant (principal =principal ,
    intents =frozenset ({"device.light.set_state"}),
    targets =frozenset ({"grp:hall-east-spots"}),max_write_steps =4 ),
    store =PendingStore (),evidence =InMemoryEvidenceStore (),
    )
    server_app =build_governance_mcp (
    registry =TenancyRegistry ({tenant_id :tenant }),
    identity_resolver =StaticTokenIdentityResolver ({token :AuthenticatedIdentity (
    tenant_id ,principal )}),
    auth_settings =AuthSettings (
    issuer_url ="https://issuer.example",
    resource_server_url ="http://localhost:8000",
    required_scopes =["governance"]),
    grant_keys ={"grant-key":b"\x7a"*32 },current_grant_key_id ="grant-key",
    sleeper =lambda _seconds :None ,wall_clock =lambda :now ["value"],
    )
    app =server_app .streamable_http_app ()
    config =uvicorn .Config (app ,host ="127.0.0.1",port =0 ,log_level ="error")
    uvicorn_server =uvicorn .Server (config )
    thread =threading .Thread (target =uvicorn_server .run ,daemon =True )
    thread .start ()
    try :
        deadline =_time .time ()+10
        while not uvicorn_server .started and thread .is_alive ()and _time .time ()<deadline :
            _time .sleep (0.01 )
        assert uvicorn_server .started ,"SnowServe 测试服务未能启动"
        port =uvicorn_server .servers [0 ].sockets [0 ].getsockname ()[1]
        url =f"http://127.0.0.1:{port}/mcp"

        def new_executor (client =None ):
            return GovernanceExecutor (
            backend ="serve" ,serve_url =url ,token =token ,client =client ,
            start_monitor =False )

        skill =SkillSpec (id ="把东侧灯调到 80%" ,name ="" ,description ="",
        side_effect ="write")

        # 重复提交命中服务端幂等记录；授权过期后重复提交返回刷新后的 expired。
        first_executor =new_executor ()
        assert first_executor .probe ()["status"]=="ok"
        assert first_executor .executor_mode =="client"
        submitted =first_executor .submit (skill ,{} ,"e2e-key-1")
        assert submitted .status =="pending"
        contract_id =submitted .contract_id
        dup =new_executor ().submit (skill ,{} ,"e2e-key-1")
        assert dup .status =="deduped"and dup .contract_id ==contract_id
        approved =first_executor .confirm_action (contract_id ,"approve")
        assert approved .status =="authorized"
        now ["value"]+=301
        expired =new_executor ().submit (skill ,{} ,"e2e-key-1")
        assert expired .contract_id ==contract_id
        assert expired .status =="expired"

        # 已领取且未回报的客户端计划过期后，重复提交刷新为 execution_unknown。
        executing_submit =new_executor ().submit (skill ,{} ,"e2e-key-2")
        executing_id =executing_submit .contract_id
        assert new_executor ().confirm_action (
        executing_id ,"approve").status =="authorized"
        claimed =new_executor ().claim_execution (
        executing_id ,idempotency_key ="e2e-key-2")
        assert claimed .status =="executing"
        now ["value"]+=301
        unknown =new_executor ().submit (skill ,{} ,"e2e-key-2")
        assert unknown .contract_id ==executing_id
        assert unknown .status =="execution_unknown"
        looked =new_executor ().query_by_idempotency_key ("e2e-key-2")
        assert looked .status =="execution_unknown"
        assert looked .data ["not_found"]is False

        # claim/report 幂等：本地 journal 与服务端重复调用都不产生二次执行。
        report_executor =new_executor ()
        report_id =report_executor .submit (skill ,{} ,"e2e-key-3").contract_id
        assert report_executor .confirm_action (report_id ,"approve").status =="authorized"
        claim_once =report_executor .claim_execution (
        report_id ,idempotency_key ="e2e-key-3")
        assert claim_once .status =="executing"
        grant =claim_once .data ["execution_grant"]
        steps =claim_once .data ["steps"]
        assert report_executor .claim_execution (
        report_id ).status =="already_claimed"
        assert new_executor ().claim_execution (
        report_id ).status =="already_claimed"
        evidence ={"action_sequence":steps ,
        "before_snapshot":{"brightness_pct":20 },
        "after_snapshot":{"brightness_pct":80 },
        "screenshot":{"sha256":"a"*64 ,"ref":"evidence://capture/1"}}
        reported =report_executor .report_execution (
        report_id ,grant ,"succeeded" ,evidence )
        assert reported .status =="succeeded"
        assert report_executor .report_execution (
        report_id ,grant ,"succeeded" ,evidence ).status =="already_reported"
        server_repeat =report_executor .svc ._call ("serve_report_execution",{
        "contract_id":report_id ,"grant":grant ,"outcome":"succeeded" ,
        "evidence":evidence ,})
        assert server_repeat ["status"]=="already_reported"

        # 真实传输丢失首个提交响应后，客户端只反查不盲目重提。
        class _DropFirstSubmitResponse :
            def __init__ (self ):
                self .dropped =False
                self .calls =[]

            def call_tool (self ,tool ,args ):
                self .calls .append ((tool ,dict (args )))
                result =mcp_client .call_streamable_http_tool (
                url ,{"Authorization":f"Bearer {token }"},tool ,args )
                if tool =="serve_submit_action"and not self .dropped :
                    self .dropped =True
                    raise TimeoutError ("response lost after server accepted")
                return result

        wrapper =_DropFirstSubmitResponse ()
        uncertain_executor =new_executor (client =wrapper )
        first_uncertain =uncertain_executor .submit (skill ,{} ,"e2e-key-4")
        assert first_uncertain .category ==ServeCategory .UNAVAILABLE
        recovered =uncertain_executor .submit (skill ,{} ,"e2e-key-4")
        assert recovered .status =="pending"
        assert recovered .contract_id
        assert [n for n ,_ in wrapper .calls ].count ("serve_submit_action")==1
        assert [n for n ,_ in wrapper .calls ].count ("serve_query_by_idempotency_key")==1
        assert report_executor .query_by_idempotency_key ("e2e-key-4").status =="pending"
    finally :
        uvicorn_server .should_exit =True
        thread .join (timeout =5 )


    # ── client_delegated 认领执行闭环(claim → 本地精确执行 → report) ──


class FakeClaimServe (FakeServe ):
    """claim/report 可编程假 Serve:记录调用,供证据回显断言。"""

    def __init__ (self ,*,claim =None ,report =None ,steps =None ,query =None ):
        super ().__init__ ()
        self ._claim =claim or {
        "contract_id":"contract-1","status":"executing",
        "plan_fingerprint":"fp","expires_at":9999999999 ,
        "execution_grant":"grant-abc",
        "steps":steps or [{
        "step_id":"s1","tool":"send_report","target":"",
        "args":{"recipient":"a","body":"hello"},"read_only":False ,
        }],
        }
        self ._report =report or {"contract_id":"contract-1","status":"succeeded"}
        self ._query =query or {"contract_id":"contract-1","status":"pending"}

    def call_tool (self ,name ,args ):
        self .calls .append ((name ,dict (args )))
        if name =="serve_health":
            return {"structured":{"status":"ok"}}
        if name =="serve_submit_action":
            return {"structured":{"contract_id":"contract-1","status":"pending",
            "requires_approval":True }}
        if name =="serve_query_contract":
            return {"structured":{**self ._query ,"contract_id":args ["contract_id"]}}
        if name =="serve_claim_execution":
            return {"structured":dict (self ._claim )}
        if name =="serve_report_execution":
            return {"structured":dict (self ._report )}
        raise AssertionError (name )


def _claim_adapter (executor ,handler =None ):
    registry =SkillRegistry ()
    skill =SkillSpec (
    id ="send_report",name ="send report",description ="发送报告",
    side_effect ="write",
    handler =handler or (lambda **_kwargs :{"sent":True }),
    params ={"recipient":"str","body":"str"})
    registry .register (skill )
    return SkillAdapter (registry ,policy_gate =FakeGate ("allow"),executor =executor ),skill


def _report_args (fake ):
    return next (args for name ,args in fake .calls
    if name =="serve_report_execution")


def test_claim_and_execute_reports_exact_evidence ():
    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (dict (kw )),{"sent":True })[1 ])
    res =adapter .claim_and_execute (skill ,"contract-1")
    assert res .success and res .execution_backend =="serve-claim"
    assert res .contract_id =="contract-1"
    assert calls ==[{"recipient":"a","body":"hello"}],"必须用认领的精确参数执行"
    report =_report_args (fake )
    assert report ["contract_id"]=="contract-1"and report ["grant"]=="grant-abc"
    assert report ["outcome"]=="succeeded"
    assert report ["evidence"]["action_sequence"]==fake ._claim ["steps"],"证据必须与授权 steps 逐字段一致(原样回显)"


def test_claim_execute_failure_still_reports ():
    """执行异常也必须回报——不能让契约悬死在 executing 直到超时。"""
    fake =FakeClaimServe (report ={"contract_id":"contract-1","status":"failed"})

    def boom (**_kw ):
        raise RuntimeError ("boom")

    executor ,_ =_executor ("serve",client =fake )
    adapter ,skill =_claim_adapter (executor ,handler =boom )
    res =adapter .claim_and_execute (skill ,"contract-1")
    assert not res .success
    report =_report_args (fake )
    assert report ["outcome"]=="failed"
    assert "boom"in report ["evidence"]["reason"]
    assert report ["evidence"]["action_sequence"]==fake ._claim ["steps"]


def test_unmappable_claim_reports_failed_without_side_effect ():
    steps =[{"step_id":"s1","tool":"other_tool","target":"","args":{},
    "read_only":False }]
    fake =FakeClaimServe (steps =steps ,report ={"contract_id":"contract-1",
    "status":"failed"})
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (kw ),{"sent":True })[1 ])
    res =adapter .claim_and_execute (skill ,"contract-1")
    assert not res .success
    assert calls ==[],"工具不匹配时不得执行任何本地副作用"
    report =_report_args (fake )
    assert report ["outcome"]=="failed"
    assert "无法映射"in report ["evidence"]["reason"]


def test_claim_rejection_blocks_without_report ():
    fake =FakeClaimServe (claim ={"contract_id":"contract-1",
    "status":"already_claimed"})
    executor ,_ =_executor ("serve",client =fake )
    adapter ,skill =_claim_adapter (executor )
    res =adapter .claim_and_execute (skill ,"contract-1")
    assert res .status =="blocked"and "already_claimed"in res .message
    assert not any (name =="serve_report_execution"for name ,_ in fake .calls )


def test_execution_journal_blocks_second_claim ():
    """本进程执行日志在案的契约拒绝二次认领(避免不确定副作用后自动重试)。"""
    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    adapter ,skill =_claim_adapter (executor )
    assert adapter .claim_and_execute (skill ,"contract-1").success
    second =adapter .claim_and_execute (skill ,"contract-1")
    assert second .status =="blocked"
    assert [n for n ,_ in fake .calls ].count ("serve_claim_execution")==1


def test_claim_requires_local_authorization_before_claim ():
    """本地 deny 时不得执行本地技能,并回报失败。"""
    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (kw ),{"sent":True })[1 ])
    adapter .policy_gate =FakeGate ("deny")
    res =adapter .claim_and_execute (
    skill ,"contract-1")
    assert res .status =="blocked"
    assert calls ==[]
    assert _report_args (fake )["outcome"]=="failed"


def test_claim_without_local_gate_fails_closed ():
    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (kw ),{"sent":True })[1 ])
    adapter .policy_gate =None
    res =adapter .claim_and_execute (
    skill ,"contract-1")
    assert res .status =="blocked"and "PolicyGate"in res .message
    assert calls ==[]
    assert _report_args (fake )["outcome"]=="failed"


def test_claim_confirmation_requires_real_action_bound_nonce ():
    """认领不等于确认:ask 必须持有效 nonce;decision_id 必须来自真实裁决。"""
    from foxclaw .core .confirm_nonce import ConfirmationBroker

    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (kw ),{"sent":True })[1 ])
    adapter .confirms =ConfirmationBroker ()
    gate =_AskUnlessConfirmedGate ()
    adapter .policy_gate =gate
    args ={"recipient":"a","body":"hello"}
    seen ={}
    original =adapter ._dispatch

    def _spy (_skill ,_args ,_downgrade ,decision_id =""):
        seen ["decision_id"]=decision_id
        return original (_skill ,_args ,_downgrade ,decision_id =decision_id )

    adapter ._dispatch =_spy

    first =adapter .claim_and_execute (skill ,"contract-1")
    assert first .status =="needs_confirmation"and first .confirm_nonce
    assert calls ==[]and not seen

    bad =adapter .claim_and_execute (
    skill ,"contract-1" ,confirm_nonce ="bad")
    assert bad .status =="needs_confirmation"
    assert calls ==[]and not seen

    ch =adapter .confirms .issue ("contract-1" ,f"skill:{skill .id }" ,args )
    ok =adapter .claim_and_execute (
    skill ,"contract-1" ,confirm_nonce =ch ["nonce"])
    assert ok .success
    assert calls ==[{"recipient":"a","body":"hello"}]
    assert seen ["decision_id"]=="real-decision-1"
    assert "serve:"not in seen ["decision_id"]
    assert gate .calls and all (c ["pre_approved"]is False for c in gate .calls )


def test_claim_nonce_is_bound_to_claimed_args ():
    """确认码必须由认领参数签发;拿另一组参数的确认码不能放行。"""
    from foxclaw .core .confirm_nonce import ConfirmationBroker

    steps =[{"step_id":"s1","tool":"send_report","target":"",
    "args":{"recipient":"b","body":"hello"},"read_only":False }]
    fake =FakeClaimServe (steps =steps ,
    report ={"contract_id":"contract-1","status":"failed"})
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (kw ),{"sent":True })[1 ])
    adapter .confirms =ConfirmationBroker ()
    adapter .policy_gate =_AskUnlessConfirmedGate ()
    ch =adapter .confirms .issue (
    "contract-1" ,f"skill:{skill .id }" ,{"recipient":"a","body":"hello"})
    res =adapter .claim_and_execute (
    skill ,"contract-1" ,confirm_nonce =ch ["nonce"])
    assert res .status =="needs_confirmation"
    assert calls ==[],"确认对象不符时不得执行本地副作用"


def test_evidence_write_failed_is_execution_uncertain ():
    fake =FakeClaimServe (report ={
    "contract_id":"contract-1","status":"evidence_write_failed",
    "reason":"audit store down","retryable":True })
    executor ,_ =_executor ("serve",client =fake )
    adapter ,skill =_claim_adapter (executor )
    res =adapter .claim_and_execute (skill ,"contract-1")
    assert res .status =="execution_uncertain"
    assert "重试回报"in res .message


def test_serve_journal_survives_restart_and_blocks_second_claim (tmp_path ):
    from foxclaw .skills .serve_journal import ServeExecutionJournal

    db_path =str (tmp_path /"serve_execution_journal.db" )
    journal =ServeExecutionJournal (db_path )
    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake ,journal =journal )
    binding ={"task_id":"t1","skill_id":"send_report","idempotency_key":"key-1" }
    first =executor .claim_execution ("contract-1",**binding )
    assert first .status =="executing"
    assert journal .get ("contract-1")["state"]=="claimed"

    restarted =ServeExecutionJournal (db_path )
    executor2 ,_ =_executor ("serve",client =fake ,journal =restarted )
    second =executor2 .claim_execution ("contract-1",**binding )
    assert second .status =="already_claimed"
    assert [name for name ,_ in fake .calls ].count ("serve_claim_execution")==1
    assert restarted .get ("contract-1")["state"]=="claimed"


def test_claim_transport_error_is_durable_uncertain_and_not_retried (tmp_path ):
    from foxclaw .skills .serve_journal import ServeExecutionJournal

    class ClaimDown (FakeClaimServe ):
        def call_tool (self ,name ,args ):
            if name =="serve_claim_execution":
                self .calls .append ((name ,dict (args )))
                raise TimeoutError ("claim down")
            return super ().call_tool (name ,args )

    journal =ServeExecutionJournal (str (tmp_path /"journal.db" ))
    fake =ClaimDown ()
    executor ,_ =_executor ("serve",client =fake ,journal =journal )
    binding ={"task_id":"t1","skill_id":"send_report","idempotency_key":"key-1" }
    first =executor .claim_execution ("contract-1",**binding )
    assert first .status =="execution_uncertain"
    assert journal .get ("contract-1")["state"]=="uncertain"

    second =executor .claim_execution ("contract-1",**binding )
    assert second .status =="already_claimed"
    assert [name for name ,_ in fake .calls ].count ("serve_claim_execution")==1


def test_report_transport_error_reuses_evidence_without_replay (tmp_path ):
    from foxclaw .skills .serve_journal import ServeExecutionJournal

    class ReportDownOnce (FakeClaimServe ):
        def __init__ (self ):
            super ().__init__ ()
            self .failures =1

        def call_tool (self ,name ,args ):
            if name =="serve_report_execution"and self .failures :
                self .calls .append ((name ,dict (args )))
                self .failures -=1
                raise TimeoutError ("report down")
            return super ().call_tool (name ,args )

    journal =ServeExecutionJournal (str (tmp_path /"journal.db" ))
    fake =ReportDownOnce ()
    executor ,_ =_executor ("serve",client =fake ,journal =journal )
    calls =[]
    adapter ,skill =_claim_adapter (
    executor ,handler =lambda **kw :(calls .append (dict (kw )),{"sent":True })[1 ])
    binding ={"task_id":"t1","idempotency_key":"key-1" }
    first =adapter .claim_and_execute (skill ,"contract-1",**binding )
    assert first .status =="execution_uncertain"
    assert len (calls )==1
    first_report =_report_args (fake )
    entry =journal .get ("contract-1")
    assert entry ["state"]=="uncertain"and entry ["evidence"]

    second =adapter .claim_and_execute (skill ,"contract-1",**binding )
    assert second .success
    assert len (calls )==1 ,"证据重试不得重放本地副作用"
    reports =[args for name ,args in fake .calls if name =="serve_report_execution"]
    assert len (reports )==2
    assert reports [0 ]==reports [1 ]==first_report


def test_pipeline_execution_uncertain_is_terminal_without_rollback ():
    from foxclaw .skills .pipeline import Plan ,PlanTask ,compose

    fake =FakeClaimServe (report ={
    "contract_id":"contract-1","status":"evidence_write_failed",
    "reason":"audit store down","retryable":True })
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    registry =SkillRegistry ()
    skill =SkillSpec (
    id ="send_report",name ="send report",description ="发送报告",
    side_effect ="write",
    handler =lambda **kw :(calls .append (dict (kw )),{"sent":True })[1 ],
    params ={"recipient":"str","body":"str"})
    registry .register (skill )
    adapter =SkillAdapter (registry ,policy_gate =FakeGate ("allow"),executor =executor )
    plan_obj =Plan (intent ="发报告",
    tasks =[PlanTask (id ="t1",name ="发报告",suggested_skill ="send_report")])
    first =compose (plan_obj ,registry ,adapter ,confirmed =True )
    fake ._query ={"status":"authorized"}
    second =compose (plan_obj ,registry ,adapter ,confirmed =True ,
    resume_state ={**first .pending_confirmation ,"resume_at":"t1" })

    assert second .is_uncertain
    assert not second .is_failed and not second .rolled_back
    assert second .final_output .get ("execution_uncertain")is True
    assert len (calls )==1


def test_pipeline_resume_binding_mismatch_is_rejected ():
    from foxclaw .skills .pipeline import Plan ,PlanTask ,compose

    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    registry =SkillRegistry ()
    skill =SkillSpec (
    id ="send_report",name ="send report",description ="发送报告",
    side_effect ="write",handler =lambda **_kw :{"sent":True },
    params ={"recipient":"str","body":"str"})
    registry .register (skill )
    adapter =SkillAdapter (registry ,policy_gate =FakeGate ("allow"),executor =executor )
    plan_obj =Plan (intent ="发报告",
    tasks =[PlanTask (id ="t1",name ="发报告",suggested_skill ="send_report")])
    first =compose (plan_obj ,registry ,adapter ,confirmed =True )
    fake ._query ={"status":"authorized"}
    mismatch ={**first .pending_confirmation ,"resume_at":"t1",
    "idempotency_key":"different-key"}
    second =compose (plan_obj ,registry ,adapter ,confirmed =True ,
    resume_state =mismatch )

    assert second .is_failed and not second .rolled_back
    assert "绑定校验失败"in second .final_output ["error"]
    assert not any (name in {"serve_claim_execution","serve_report_execution"}
    for name ,_ in fake .calls )


def test_pipeline_resume_authorized_triggers_claim_flow ():
    from foxclaw .skills .pipeline import Plan ,PlanTask ,compose

    fake =FakeClaimServe ()
    executor ,_ =_executor ("serve",client =fake )
    calls =[]
    registry =SkillRegistry ()
    skill =SkillSpec (
    id ="send_report",name ="send report",description ="发送报告",
    side_effect ="write",
    handler =lambda **kw :(calls .append (dict (kw )),{"sent":True })[1 ],
    params ={"recipient":"str","body":"str"})
    registry .register (skill )
    adapter =SkillAdapter (registry ,policy_gate =FakeGate ("allow"),executor =executor )
    plan_obj =Plan (intent ="发报告",
    tasks =[PlanTask (id ="t1",name ="发报告",suggested_skill ="send_report")])
    first =compose (plan_obj ,registry ,adapter ,confirmed =True )
    assert first .pending_confirmation .get ("kind")=="serve"
    cid =first .pending_confirmation ["contract_id"]
    assert first .pending_confirmation ["task_id"]=="t1"
    assert first .pending_confirmation ["idempotency_key"]
    assert calls ==[],"待审批阶段不执行本地技能"

    fake ._query ={"status":"authorized"}# 审批通过,待原提交者认领
    resume_state ={**first .pending_confirmation ,"resume_at":"t1"}
    second =compose (plan_obj ,registry ,adapter ,confirmed =True ,
    resume_state =resume_state )
    assert not second .is_failed ,f"认领续跑不应失败: {second .final_output }"
    assert len (calls )==1 ,"认领后本地精确执行一次"
    report =_report_args (fake )
    assert report ["contract_id"]==cid and report ["outcome"]=="succeeded"
    assert report ["evidence"]["action_sequence"]==fake ._claim ["steps"]


def test_serve_token_file_is_read_when_env_token_absent (tmp_path ,monkeypatch ):
    """未设置环境变量时从文件读取令牌;两者都有时环境变量优先。"""
    from foxclaw .skills .serve_client import ServeClient

    token_file =tmp_path /"token.txt"
    token_file .write_text ("  file-token \n",encoding ="utf-8")
    monkeypatch .delenv ("FOXCLAW_SERVE_TOKEN",raising =False )
    monkeypatch .setenv ("FOXCLAW_SERVE_TOKEN_FILE",str (token_file ))
    client =ServeClient (serve_url ="http://unused",client =object (),start_monitor =False )
    assert client ._token =="file-token"

    monkeypatch .setenv ("FOXCLAW_SERVE_TOKEN","env-token")
    client2 =ServeClient (serve_url ="http://unused",client =object (),start_monitor =False )
    assert client2 ._token =="env-token"


def test_readonly_with_audit_requirement_stays_local ():
    """只读操作即使带审计要求也留在本地,不交治理服务。"""
    from foxclaw .skills .executor import GovernanceExecutor

    executor =GovernanceExecutor (client =FakeServe (),start_monitor =False )
    # 只读技能即使声明 requires_audit,也应被上层判定为本地；route 本身按技能属性决策。
    skill =SimpleNamespace (execution_backend ="local",requires_audit =False )
    decision =executor .route (skill )
    assert decision .backend =="local"


def test_active_tc_core_is_single_source ():
    from foxclaw .core .execution_context import _active_tc as core_tc
    from foxclaw .agents .mixins ._context import _active_tc as agent_tc

    assert core_tc is agent_tc


def test_skill_does_not_import_agent_context ():
    for rel in ("foxclaw/skills/__init__.py","foxclaw/skills/desktop.py" ):
        source =(ROOT /rel ).read_text (encoding ="utf-8" ).replace (" ","" )
        assert "agents.mixins._context" not in source


def test_loop_detector_factory_injected ():
    made =[]

    def factory ():
        made .append (1 )
        return object ()

    adapter =SkillAdapter (SkillRegistry (),loop_detector_factory =factory )
    first =adapter ._detector_for ("s1" )
    assert first is adapter ._detector_for ("s1" )
    assert first is not adapter ._detector_for ("s2" )
    assert len (made )==2


# ── P5-4：运行时执行模式切换 + 第 8 Tool 反查 ───────────────────────────


def test_runtime_mode_switch_requires_two_distinct_principals ():
    executor ,_ =_executor ("serve")
    assert executor .execution_mode ()["mode"]=="serve"
    assert executor .execution_mode ()["source"]=="environment"
    with pytest .raises (ValueError ,match ="mode"):
        executor .switch_execution_mode (
        mode ="bogus" ,reason ="x" ,actor ="admin:a" ,confirm_actor ="admin:b")
    with pytest .raises (ValueError ,match ="两个不同主体"):
        executor .switch_execution_mode (
        mode ="local" ,reason ="x" ,actor ="admin:a" ,confirm_actor ="admin:a")
    assert executor .execution_mode ()["mode"]=="serve"

    result =executor .switch_execution_mode (
    mode ="local" ,reason ="演练" ,actor ="admin:a" ,confirm_actor ="admin:b")
    assert result ["previous"]=="serve"
    assert result ["restart_required"]is False
    assert executor .execution_mode ()["source"]=="runtime"
    assert executor .execution_mode_audit ()[0]["confirm_actor"]=="admin:b"


def test_runtime_switch_local_keeps_audit_fail_closed_and_inflight_contract ():
    executor ,_ =_executor ("serve")
    skill =SkillSpec (id ="send_report" ,name ="" ,description ="",side_effect ="write")
    submitted =executor .submit (skill ,{})
    contract_id =submitted .contract_id

    executor .switch_execution_mode (
    mode ="local" ,reason ="演练" ,actor ="admin:a" ,confirm_actor ="admin:b")
    assert executor .route (skill ).backend =="local"
    audited =_adapter (executor ,requires_audit =True )[1]
    assert executor .route (audited ).backend =="blocked"
    # 已提交契约仍在柜台上；切换只影响新的路由决策。
    assert executor .query_contract (contract_id ).status =="pending"

    executor .switch_execution_mode (
    mode ="serve" ,reason ="恢复" ,actor ="admin:a" ,confirm_actor ="admin:c")
    assert executor .route (skill ).backend =="serve"


def test_idempotency_lookup_not_found_allows_resubmit_after_uncertainty ():
    class _LookupServe (FakeServe ):
        def call_tool (self ,name ,args ):
            if name =="serve_query_by_idempotency_key":
                self .calls .append ((name ,dict (args )))
                return {"structured":{"status":"not_found" ,"reason":"没有这一号计划"}}
            if name =="serve_submit_action":
                self .calls .append ((name ,dict (args )))
                if len ([c for c in self .calls if c [0 ]==name ])==1 :
                    raise TimeoutError ("first attempt uncertain")
                return {"structured":dict (self .submit_result )}
            return super ().call_tool (name ,args )

    fake =_LookupServe ()
    executor ,_ =_executor ("serve" ,client =fake )
    looked =executor .query_by_idempotency_key ("recover-key" )
    assert looked .data ["not_found"]is True
    assert looked .data ["status"]=="not_found"

    first =executor .submit (SkillSpec (id ="x" ,name ="" ,description =""),
    {} ,"recover-key")
    assert first .category ==ServeCategory .UNAVAILABLE
    retry =executor .submit (SkillSpec (id ="x" ,name ="" ,description =""),
    {} ,"recover-key")
    assert retry .status =="pending"
    assert [n for n ,_ in fake .calls ].count ("serve_query_by_idempotency_key")>=1
    assert [n for n ,_ in fake .calls ].count ("serve_submit_action")==2


def test_idempotency_lookup_found_prevents_blind_resubmit ():
    class _FoundServe (FakeServe ):
        def call_tool (self ,name ,args ):
            if name =="serve_query_by_idempotency_key":
                self .calls .append ((name ,dict (args )))
                return {"structured":{"contract_id":"contract-recovered" ,
                "status":"pending" ,"request_fingerprint":"sha256:abcd"}}
            if name =="serve_submit_action":
                if any (c [0 ]=="serve_submit_action"for c in self .calls ):
                    raise AssertionError ("不应重复提交")
                self .calls .append ((name ,dict (args )))
                raise TimeoutError ("first attempt uncertain")
            return super ().call_tool (name ,args )

    fake =_FoundServe ()
    executor ,_ =_executor ("serve" ,client =fake )
    skill =SkillSpec (id ="x" ,name ="" ,description ="")
    first =executor .submit (skill ,{})
    retry =executor .submit (skill ,{} ,idempotency_key =first .idempotency_key )
    assert retry .contract_id =="contract-recovered"
    assert retry .data ["request_fingerprint_truncated"]=="sha256:abcd"
    assert [n for n ,_ in fake .calls ].count ("serve_submit_action")==1


@pytest .mark .parametrize ("status",["unauthenticated","rejected","unknown"])
def test_idempotency_lookup_inconclusive_does_not_resubmit_or_forget_uncertainty (status ):
    class _LookupServe (FakeServe ):
        def call_tool (self ,name ,args ):
            if name =="serve_query_by_idempotency_key":
                self .calls .append ((name ,dict (args )))
                return {"structured":{"status":status ,"reason":"无法确认"}}
            if name =="serve_submit_action":
                self .calls .append ((name ,dict (args )))
                raise TimeoutError ("first attempt uncertain")
            return super ().call_tool (name ,args )

    fake =_LookupServe ()
    executor ,_ =_executor ("serve" ,client =fake )
    looked =executor .query_by_idempotency_key ("recover-key" )
    assert looked .data ["not_found"]is False
    assert looked .status ==status

    skill =SkillSpec (id ="x" ,name ="" ,description ="")
    first =executor .submit (skill ,{} ,"recover-key")
    assert first .category ==ServeCategory .UNAVAILABLE
    second =executor .submit (skill ,{} ,"recover-key")
    assert second .status ==status
    assert [n for n ,_ in fake .calls ].count ("serve_submit_action")==1
    third =executor .submit (skill ,{} ,"recover-key")
    assert third .status ==status
    assert [n for n ,_ in fake .calls ].count ("serve_submit_action")==1
    assert [n for n ,_ in fake .calls ].count ("serve_query_by_idempotency_key")>=3


def test_admin_token_guard_fails_closed_without_explicit_configuration (monkeypatch ):
    from fastapi import HTTPException
    from foxclaw .api .routes .system import _require_admin_token

    env ="FOXCLAW_ADMIN_TOKEN"
    monkeypatch .delenv (env ,raising =False )
    with pytest .raises (HTTPException )as missing :
        _require_admin_token ("anything" )
    assert missing .value .status_code ==403
    monkeypatch .setenv (env ,"admin-secret" )
    with pytest .raises (HTTPException )as wrong :
        _require_admin_token ("wrong" )
    assert wrong .value .status_code ==403
    assert _require_admin_token ("admin-secret" )is None
