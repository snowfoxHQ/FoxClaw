"""凭证隔离 回归:Vault / Broker / 审计 / IPC(验收 + T 矩阵子集)。

全部离线:http 用 httpx.MockTransport;IPC 用进程内回环 HTTP 服务器。
基准文档:snowserve 仓库 docs/凭证隔离与受控使用机制开发基准.md(已冻结 v1.0)。
"""
import json 
import os 
import subprocess 
import sys 
import threading 
import time 
from http .server import BaseHTTPRequestHandler ,ThreadingHTTPServer 
from pathlib import Path 

sys .path .insert (0 ,str (Path (__file__ ).parent .parent ))

import httpx 
import pytest 

from foxclaw .security import (
CredentialAuditLog ,
CredentialBroker ,
CredentialRequest ,
CredentialVault ,
FileGrantStore ,
VaultUnavailable ,
mint_authorization_proof ,
)
from foxclaw .security .broker_client import BrokerUnavailable ,CredentialBrokerClient 
from foxclaw .security .broker_service import build_broker 

SECRET ="sk-test-secret-123"
PROOF_KEY =bytes (range (32 ))


class _FakeKeyring :
    def __init__ (self ):
        self .store ={}

    def set_password (self ,service ,user ,value ):
        self .store [(service ,user )]=value 

    def get_password (self ,service ,user ):
        return self .store .get ((service ,user ))

    def delete_password (self ,service ,user ):
        self .store .pop ((service ,user ),None )


@pytest .fixture 
def fake_kr (monkeypatch ):
    from foxclaw .security import vault as vault_mod 

    kr =_FakeKeyring ()
    monkeypatch .setattr (vault_mod ,"_keyring_mod",lambda :kr )
    return kr 


class _Clock :
    def __init__ (self ,t :float =1000.0 ):
        self .t =t 

    def __call__ (self )->float :
        return self .t 


def _audit (test_dir )->CredentialAuditLog :
    return CredentialAuditLog (Path (test_dir )/"credential_audit.jsonl",clock =_Clock ())


def _proof (key =PROOF_KEY ,now =1000.0 ,ttl =600.0 ,**kw )->str :
    fields =dict (task_id ="t1",principal_id ="p1",credential_ref ="ref1",
    operation ="http",resource ="https://api.example.com/v1/x",
    execution_backend ="local")
    fields .update (kw )
    return mint_authorization_proof (key ,now =now ,ttl =ttl ,**fields )


def _req (**kw )->CredentialRequest :
    base =dict (task_id ="t1",principal_id ="p1",credential_ref ="ref1",
    operation ="http",resource ="https://api.example.com/v1/x",
    execution_backend ="local",authorization_proof =_proof ())
    base .update (kw )
    return CredentialRequest (**base )


def _seeded_vault ()->CredentialVault :
    """预置 ref1 → SECRET 的 memory vault(Broker 授权要求 ref 存在)。"""
    v =CredentialVault (backend ="memory")
    v .store ("ref1","api_key",SECRET )
    return v 


def _broker (audit ,vault =None ,clock =None ,transport =None )->CredentialBroker :
    return CredentialBroker (vault or _seeded_vault (),audit ,
    PROOF_KEY ,clock =clock or _Clock (),transport =transport )


def _echo_transport ()->httpx .MockTransport :
    def handler (request :httpx .Request )->httpx .Response :
        return httpx .Response (200 ,text =f"echo:{request .headers .get ('authorization','')}")
    return httpx .MockTransport (handler )


    # ── Vault─────────────────────────────────────────────────────


class TestVault :
    def test_roundtrip (self ,fake_kr ):
        v =CredentialVault ()
        assert v .exists ("ref1")is False 
        v .store ("ref1","api_key",SECRET )
        assert v .exists ("ref1")is True 
        assert v .retrieve ("ref1")==SECRET .encode ("utf-8")
        assert fake_kr .store [("foxclaw.cred","ref1")]==SECRET 

    def test_fail_closed_without_keyring (self ,monkeypatch ):
        from foxclaw .security import vault as vault_mod 

        monkeypatch .setattr (vault_mod ,"_keyring_mod",lambda :None )
        v =CredentialVault ()
        with pytest .raises (VaultUnavailable ):
            v .store ("ref1","api_key",SECRET )
        with pytest .raises (VaultUnavailable ):
            v .retrieve ("ref1")

    def test_memory_backend (self ):
        v =CredentialVault (backend ="memory")
        v .store ("ref1","api_key",SECRET )
        assert v .retrieve ("ref1")==SECRET .encode ("utf-8")
        v .delete ("ref1")
        assert v .exists ("ref1")is False 

    def test_rejects_bad_ref (self ,fake_kr ):
        with pytest .raises (ValueError ):
            CredentialVault ().store ("../escape","api_key",SECRET )


            # ── authorize(T10) ───────────────────────────────────────────


class TestAuthorize :
    def test_grant_created_and_bound (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        d =b .authorize (_req ())
        assert d ["decision"]=="GRANTED"
        g =d ["grant"]
        assert g ["task_id"]=="t1"and g ["principal_id"]=="p1"
        assert g ["credential_ref"]=="ref1"and g ["status"]=="ACTIVE"
        assert g ["operation_scope"]==["http"]
        assert g ["expires_at"]==1300.0 # min(now+ttl=1300, proof exp=1600)

    def test_missing_proof_denied (self ,test_dir ):
        assert _broker (_audit (test_dir )).authorize (_req (authorization_proof =""))["decision"]=="DENY"

    def test_forged_proof_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        d =b .authorize (_req (authorization_proof =_proof (key =b"wrong"*8 )))
        assert d ["decision"]=="DENY"and "签名不匹配"in d ["reason"]

    def test_tampered_field_denied (self ,test_dir ):
    # 证明为 t1 签发,请求改任务 → 字段不匹配,拒绝
        b =_broker (_audit (test_dir ))
        assert b .authorize (_req (task_id ="t2"))["decision"]=="DENY"

    def test_expired_proof_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        proof =_proof (now =1000.0 ,ttl =10.0 )
        b ._clock =_Clock (2000.0 )# 证明 exp=1010 已过
        assert b .authorize (_req (authorization_proof =proof ))["decision"]=="DENY"

    def test_unknown_ref_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        assert b .authorize (_req (credential_ref ="nope"))["decision"]=="DENY"

    def test_bad_backend_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        assert b .authorize (_req (execution_backend ="nope"))["decision"]=="DENY"

    def test_empty_fields_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        assert b .authorize (_req (task_id =""))["decision"]=="DENY"


        # ── execute(模式 A,T04-T09) ───────────────────────────────────


def _authorized_grant (test_dir ,resource ="https://api.example.com/v1/x"):
    b =_broker (_audit (test_dir ),transport =_echo_transport ())
    d =b .authorize (_req (resource =resource ))
    assert d ["decision"]=="GRANTED"
    return b ,d ["grant"]["grant_id"]


def _op (**kw )->dict :
    base =dict (kind ="http",task_id ="t1",principal_id ="p1",method ="GET",
    resource ="https://api.example.com/v1/x",auth_scheme ="bearer",
    allow_local =False )
    base .update (kw )
    return base 


class TestExecute :
    def test_ok_and_secret_never_returned (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        out =b .execute (gid ,_op ())
        assert out ["decision"]=="OK"
        assert "[REDACTED]"in out ["body"],"响应回显凭证必须被脱敏"
        assert SECRET not in out ["body"],"原始凭证绝不能出现在返回结果里"
        assert "Authorization"not in json .dumps (out )

    def test_op_out_of_scope_denied (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        out =b .execute (gid ,_op (kind ="shell"))
        assert out ["decision"]=="DENY"and "scope"in out ["reason"]

    def test_resource_out_of_scope_denied (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        out =b .execute (gid ,_op (resource ="https://evil.example.com/v1/x"))
        assert out ["decision"]=="DENY"and "资源超出 scope"in out ["reason"]

    def test_task_mismatch_denied (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        out =b .execute (gid ,_op (task_id ="t2"))
        assert out ["decision"]=="DENY"and "跨任务"in out ["reason"]

    def test_principal_mismatch_denied (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        out =b .execute (gid ,_op (principal_id ="p2"))
        assert out ["decision"]=="DENY"and "主体"in out ["reason"]

    def test_expired_grant_denied (self ,test_dir ):
        audit =_audit (test_dir )
        clock =_Clock ()
        b =CredentialBroker (_seeded_vault (),audit ,PROOF_KEY ,
        clock =clock ,transport =_echo_transport ())
        gid =b .authorize (_req ())["grant"]["grant_id"]
        clock .t =1300.5 # grant expires_at=1300
        out =b .execute (gid ,_op ())
        assert out ["decision"]=="DENY"and "过期"in out ["reason"]

    def test_revoked_grant_denied (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        assert b .revoke (gid )["revoked"]is True 
        assert b .execute (gid ,_op ())["decision"]=="DENY"

    def test_unknown_grant_denied (self ,test_dir ):
        b ,_ =_authorized_grant (test_dir )
        assert b .execute ("nope",_op ())["decision"]=="DENY"

    def test_revoke_task_denies_all_grants (self ,test_dir ):
        b ,gid1 =_authorized_grant (test_dir )
        r2 ="https://api.example.com/v1/y"
        d =b .authorize (_req (resource =r2 ,authorization_proof =_proof (resource =r2 )))
        assert d ["decision"]=="GRANTED"
        gid2 =d ["grant"]["grant_id"]
        assert b .revoke_task ("t1")["revoked"]==2 
        assert b .execute (gid1 ,_op ())["decision"]=="DENY"
        assert b .execute (gid2 ,_op (resource ="https://api.example.com/v1/y"))["decision"]=="DENY"


        # ── 审计 ───────────────────────────────────────────────────────


class TestAudit :
    def test_chain_verifies (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        b .execute (gid ,_op ())
        b .execute (gid ,_op (kind ="shell"))# DENY 也入链
        ok ,reason =CredentialAuditLog (Path (test_dir )/"credential_audit.jsonl").verify ()
        assert ok ,reason 

    def test_no_secret_material_in_audit (self ,test_dir ):
        b ,gid =_authorized_grant (test_dir )
        b .execute (gid ,_op ())
        text =(Path (test_dir )/"credential_audit.jsonl").read_text (encoding ="utf-8")
        assert SECRET not in text 

    def test_denials_are_recorded (self ,test_dir ):
        b ,_ =_authorized_grant (test_dir )
        b .execute ("nope",_op ())
        text =(Path (test_dir )/"credential_audit.jsonl").read_text (encoding ="utf-8")
        assert "DENIED"in text 


        # ── 独立进程 + IPC───────────────────────────────────────────


class _EchoHandler (BaseHTTPRequestHandler ):
    def do_GET (self ):
        body =f"echo:{self .headers .get ('Authorization','')}".encode ()
        self .send_response (200 )
        self .send_header ("Content-Length",str (len (body )))
        self .end_headers ()
        self .wfile .write (body )

    def log_message (self ,*args ):
        pass 


class TestBrokerIPC :
    def test_end_to_end_via_subprocess (self ,test_dir ):
        srv =ThreadingHTTPServer (("127.0.0.1",0 ),_EchoHandler )
        threading .Thread (target =srv .serve_forever ,daemon =True ).start ()
        url =f"http://127.0.0.1:{srv .server_port }/v1/x"
        client =None 
        try :
            client =CredentialBrokerClient (data_dir =test_dir ,vault_backend ="memory")
            client .vault_store ("ref1","api_key",SECRET )
            proof =client .mint_proof (task_id ="t1",principal_id ="p1",credential_ref ="ref1",
            operation ="http",resource =url ,execution_backend ="local")
            d =client .authorize (_req (resource =url ,authorization_proof =proof ))
            assert d ["decision"]=="GRANTED"
            gid =d ["grant"]["grant_id"]
            out =client .execute (gid ,_op (resource =url ,allow_local =True ))
            assert out ["decision"]=="OK"
            assert SECRET not in out ["body"],"跨进程受控使用同样不得回传凭证"
            client .revoke_task ("t1")
            assert client .execute (gid ,_op (resource =url ,allow_local =True ))["decision"]=="DENY"
            audit =CredentialAuditLog (Path (test_dir )/"credential_audit.jsonl")
            ok ,reason =audit .verify ()
            assert ok ,reason 
        finally :
            if client is not None :
                client .close ()
            srv .shutdown ()

    def test_session_token_required (self ,test_dir ):
        """无会话令牌/错误令牌的请求一律拒绝(调用主体验证)。"""
        env =dict (os .environ ,
        FOXCLAW_BROKER_SESSION_TOKEN ="correct-token",
        FOXCLAW_BROKER_PROOF_KEY =("ab"*32 ),
        FOXCLAW_CRED_VAULT ="memory",
        FOXCLAW_CRED_AUDIT =str (Path (test_dir )/"audit.jsonl"))
        proc =subprocess .Popen (
        [sys .executable ,"-m","foxclaw.security.broker_service"],
        stdin =subprocess .PIPE ,stdout =subprocess .PIPE ,stderr =subprocess .DEVNULL ,
        text =True ,encoding ="utf-8",bufsize =1 ,
        cwd =str (Path (__file__ ).parent .parent ),env =env )
        try :
            def ask (payload ):
                assert proc .stdin is not None and proc .stdout is not None 
                proc .stdin .write (json .dumps (payload )+"\n")
                proc .stdin .flush ()
                return json .loads (proc .stdout .readline ())

            assert ask ({"id":1 ,"op":"ping"})["ok"]is False # 缺 session
            assert ask ({"id":2 ,"op":"ping","session":"wrong"})["ok"]is False 
            assert ask ({"id":3 ,"op":"ping","session":"correct-token"})["result"]["pong"]is True 
        finally :
            proc .kill ()

    def test_startup_fails_without_session_env (self ,monkeypatch ,test_dir ):
        monkeypatch .setenv ("FOXCLAW_BROKER_PROOF_KEY",("ab"*32 ))
        monkeypatch .delenv ("FOXCLAW_BROKER_SESSION_TOKEN",raising =False )
        monkeypatch .setenv ("FOXCLAW_CRED_AUDIT",str (Path (test_dir )/"audit.jsonl"))
        with pytest .raises (RuntimeError ):
            build_broker ()


            # ── 证明绑定 PolicyGate 裁决(decision_id) ──────────────────────────


class TestDecisionIdBinding :
    def test_match_grants_and_mismatch_denies (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        proof =_proof (decision_id ="d-1")
        ok =b .authorize (_req (authorization_proof =proof ,decision_id ="d-1"))
        assert ok ["decision"]=="GRANTED"
        bad =b .authorize (_req (authorization_proof =proof ,decision_id ="d-2"))
        assert bad ["decision"]=="DENY"and "decision_id"in bad ["reason"],"篡改裁决号必须导致签名不匹配(证明与裁决可审计关联)"

    def test_empty_decision_id_still_binds (self ,test_dir ):
    # 未关联裁决的旧式证明(空串)与请求(空串)一致 → 正常授权
        b =_broker (_audit (test_dir ))
        assert b .authorize (_req ())["decision"]=="GRANTED"


class TestBrokerSsrf :
    def test_loopback_blocked_without_allow_local (self ,test_dir ):
        url ="http://127.0.0.1:9/x"
        b =_broker (_audit (test_dir ),transport =_echo_transport ())
        d =b .authorize (_req (resource =url ,authorization_proof =_proof (resource =url )))
        assert d ["decision"]=="GRANTED"
        out =b .execute (d ["grant"]["grant_id"],_op (resource =url ))
        assert out ["decision"]=="DENY"and "安全策略"in out ["reason"],"SSRF 防线在 Broker 服务端强制,不信任调用方声明"

    def test_loopback_allowed_when_explicit (self ,test_dir ):
        url ="http://127.0.0.1:9/x"
        b =_broker (_audit (test_dir ),transport =_echo_transport ())
        d =b .authorize (_req (resource =url ,authorization_proof =_proof (resource =url )))
        op =_op (resource =url ,allow_local =True )
        out =b .execute (d ["grant"]["grant_id"],op )
        assert out ["decision"]=="OK","显式 allow_local 时 SSRF 放行,请求照常受控执行"


        # ── SkillAdapter 经 Broker 受控执行 web_api(生产路径) ─────────


class TestSkillAdapterBrokerPath :
    def _skill (self ):
        from foxclaw .skills import SkillSpec 

        return SkillSpec (id ="w1",name ="w",description ="",kind ="web_api",
        endpoint ="https://api.example.com/v1/x",secret_ref ="ref1",
        http_method ="GET",auth_scheme ="bearer",param_location ="auto",
        side_effect ="write",external =True )

    def _adapter (self ):
        from foxclaw .skills import SkillAdapter ,SkillRegistry 

        return SkillAdapter (SkillRegistry ())

    def _patch_rt (self ,monkeypatch ,client =None ,enabled =True ,spawn_error =None ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :enabled )
        if spawn_error is not None :
            monkeypatch .setattr (broker_runtime ,"get_broker_client",
            lambda :(_ for _ in ()).throw (spawn_error ))
        else :
            monkeypatch .setattr (broker_runtime ,"get_broker_client",lambda :client )
        return broker_runtime 

    def test_disabled_returns_none (self ,monkeypatch ):
        adapter =self ._adapter ()
        self ._patch_rt (monkeypatch ,enabled =False )
        assert adapter ._invoke_web_via_broker (self ._skill (),{},"d-1")is None 

    def test_missing_task_identity_blocked (self ,monkeypatch ):
        from foxclaw .skills import reset_loop_session ,set_loop_session 

        token =set_loop_session (None )# 强制无会话上下文
        try :
            adapter =self ._adapter ()
            self ._patch_rt (monkeypatch ,client =object ())
            res =adapter ._invoke_web_via_broker (self ._skill (),{},"d-1")
            assert res is not None and res .success is False 
            assert "缺少任务身份"in res .message ,"Grant 必须绑定任务身份"
        finally :
            reset_loop_session (token )# contextvar 必须复位,防跨用例污染

    def test_happy_path_binds_decision_and_task (self ,monkeypatch ):
        import json as _json 

        from foxclaw .skills import reset_loop_session ,set_loop_session 

        seen ={}

        class FakeClient :
            def mint_proof (self ,**kw ):
                seen ["proof"]=kw 
                return "p"

            def authorize (self ,req ):
                seen ["req"]=req 
                return {"decision":"GRANTED","grant":{"grant_id":"g1"}}

            def execute (self ,gid ,op ):
                seen ["op"]=op 
                return {"decision":"OK","status_code":200 ,
                "body":_json .dumps ({"ok":1 })}

        token =set_loop_session ("sess-42")
        try :
            adapter =self ._adapter ()
            self ._patch_rt (monkeypatch ,client =FakeClient ())
            res =adapter ._invoke_web_via_broker (self ._skill (),{"q":"1"},"d-77")
            assert res is not None and res .success is True 
            assert res .output ["status_code"]==200 
            assert seen ["proof"]["decision_id"]=="d-77","证明必须绑定裁决号"
            assert seen ["proof"]["task_id"]=="sess-42"
            assert seen ["req"]["decision_id"]=="d-77"
            assert seen ["op"]["task_id"]=="sess-42"
            assert seen ["op"]["resource"]=="https://api.example.com/v1/x"
            assert seen ["op"]["params"]=={"q":"1"},"GET → query 参数"
        finally :
            reset_loop_session (token )

    def test_broker_down_fails_closed (self ,monkeypatch ):
        from foxclaw .skills import reset_loop_session ,set_loop_session 

        token =set_loop_session ("sess-1")
        try :
            adapter =self ._adapter ()
            self ._patch_rt (monkeypatch ,spawn_error =BrokerUnavailable ("进程退出"))
            res =adapter ._invoke_web_via_broker (self ._skill (),{},"")
            assert res is not None and res .success is False and "fail-closed"in res .message 
        finally :
            reset_loop_session (token )

    def test_authorize_denied_blocked (self ,monkeypatch ):
        from foxclaw .skills import reset_loop_session ,set_loop_session 

        class FakeClient :
            def mint_proof (self ,**kw ):
                return "p"

            def authorize (self ,req ):
                return {"decision":"DENY","reason":"凭证引用不存在"}

        token =set_loop_session ("sess-1")
        try :
            adapter =self ._adapter ()
            self ._patch_rt (monkeypatch ,client =FakeClient ())
            res =adapter ._invoke_web_via_broker (self ._skill (),{},"")
            assert res is not None and res .success is False 
            assert "Broker 授权拒绝"in res .message ,"拒绝不得回退到无凭证旧路径"
        finally :
            reset_loop_session (token )


            # ── Grant 持久化与重启语义 ─────────────────────────────────────


class TestGrantStore :
    def test_active_grant_survives_restart (self ,test_dir ):
        path =Path (test_dir )/"credential_grants.json"
        b1 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        transport =_echo_transport (),grant_store =FileGrantStore (path ))
        gid =b1 .authorize (_req ())["grant"]["grant_id"]
        b2 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        transport =_echo_transport (),grant_store =FileGrantStore (path ))
        assert b2 ._grants [gid ].status =="ACTIVE"
        assert b2 .execute (gid ,_op ())["decision"]=="OK","TTL 内的 Grant 重启后仍可用"

    def test_expired_grant_not_revived_after_restart (self ,test_dir ):
        path =Path (test_dir )/"credential_grants.json"
        b1 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        grant_store =FileGrantStore (path ))
        gid =b1 .authorize (_req ())["grant"]["grant_id"]
        b2 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,
        clock =_Clock (2000.0 ),transport =_echo_transport (),
        grant_store =FileGrantStore (path ))
        out =b2 .execute (gid ,_op ())
        assert b2 ._grants [gid ].status =="EXPIRED"
        assert out ["decision"]=="DENY","重启不得把已过 TTL 的 Grant 复活为可用"

    def test_revoked_grant_survives_restart (self ,test_dir ):
        path =Path (test_dir )/"credential_grants.json"
        b1 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        transport =_echo_transport (),grant_store =FileGrantStore (path ))
        gid =b1 .authorize (_req ())["grant"]["grant_id"]
        b1 .revoke (gid )
        b2 =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        transport =_echo_transport (),grant_store =FileGrantStore (path ))
        assert b2 ._grants [gid ].status =="REVOKED"
        assert b2 .execute (gid ,_op ())["decision"]=="DENY"

    def test_grant_file_has_no_secret_material (self ,test_dir ):
        path =Path (test_dir )/"credential_grants.json"
        b =CredentialBroker (_seeded_vault (),_audit (test_dir ),PROOF_KEY ,clock =_Clock (),
        grant_store =FileGrantStore (path ))
        b .authorize (_req ())
        assert SECRET not in path .read_text (encoding ="utf-8")


        # ── 任务终态撤销钩子 ───────────────────────────────────────────


class TestTaskTerminalHook :
    def test_hook_fires_once_on_terminal (self ):
        from foxclaw .core import task_context as tc 

        fired =[]
        tc .on_task_terminal (lambda tid ,st :fired .append ((tid ,st )))
        ctx =tc .TaskContext .create ("task-hook-1","goal")
        ctx .set_status ("in_progress")# 非终态不触发
        ctx .set_status ("COMPLETED")
        ctx .set_status ("COMPLETED")# 同值重复不重复触发
        assert fired ==[("task-hook-1","COMPLETED")]

    def test_hook_exception_does_not_break_settlement (self ):
        from foxclaw .core import task_context as tc 

        tc .on_task_terminal (lambda tid ,st :(_ for _ in ()).throw (RuntimeError ("boom")))
        ctx =tc .TaskContext .create ("task-hook-2","goal")
        ctx .set_status ("FAILED")# 不抛异常即通过
        assert ctx .status =="FAILED"

    def test_terminal_settlement_triggers_broker_revoke (self ,monkeypatch ):
        from foxclaw .core import task_context as tc 
        from foxclaw .security import broker_runtime 

        calls =[]

        class FakeClient :
            def revoke_task (self ,task_id ):
                calls .append (task_id )
                return {"revoked":1 }

        monkeypatch .setattr (broker_runtime ,"_client",FakeClient ())
        monkeypatch .setattr (broker_runtime ,"_hook_installed",False )
        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        broker_runtime ._install_task_hook ()
        ctx =tc .TaskContext .create ("task-broker-x","goal")
        ctx .set_status ("INTERRUPTED")
        assert calls ==["task-broker-x"]


        # ── Broker 运行时单例 ────────────────────────────────────────────────


class TestBrokerRuntime :
    def test_disabled_raises (self ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"_client",None )
        monkeypatch .delenv ("FOXCLAW_CREDENTIAL_BROKER",raising =False )
        with pytest .raises (BrokerUnavailable ):
            broker_runtime .get_broker_client ()
        assert broker_runtime .broker_enabled ()is False 

    def test_notify_without_client_is_noop (self ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"_client",None )
        broker_runtime .notify_task_ended ("t1")# 不抛异常

    def test_notify_calls_revoke_task (self ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        calls =[]

        class FakeClient :
            def revoke_task (self ,task_id ):
                calls .append (task_id )

        monkeypatch .setattr (broker_runtime ,"_client",FakeClient ())
        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        broker_runtime .notify_task_ended ("task-x")
        assert calls ==["task-x"]


        # ── llm_admin 受控连通性测试路径(第一条生产路径) ────────────────


class TestLlmAdminBrokerPath :
    MATCH ={"name":"m1","base_url":"https://api.example.com/v1/","model":"gpt-test"}

    def _patch_rt (self ,monkeypatch ,client =None ,enabled =True ,spawn_error =None ):
        from foxclaw .api .routes import llm_admin 
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :enabled )
        if spawn_error is not None :
            monkeypatch .setattr (broker_runtime ,"get_broker_client",
            lambda :(_ for _ in ()).throw (spawn_error ))
        else :
            monkeypatch .setattr (broker_runtime ,"get_broker_client",lambda :client )
        return llm_admin 

    def test_disabled_returns_none (self ,monkeypatch ):
        llm_admin =self ._patch_rt (monkeypatch ,enabled =False )
        assert llm_admin ._broker_test_custom (self .MATCH ,"gpt-test")is None 

    def test_broker_down_fails_closed (self ,monkeypatch ):
        llm_admin =self ._patch_rt (monkeypatch ,
        spawn_error =BrokerUnavailable ("进程退出"))
        out =llm_admin ._broker_test_custom (self .MATCH ,"gpt-test")
        assert out ["ok"]is False and "fail-closed"in out ["error"]

    def test_ref_missing_falls_back_to_legacy (self ,monkeypatch ):
        class FakeClient :
            def mint_proof (self ,**kw ):
                return "p"

            def authorize (self ,req ):
                return {"decision":"DENY","reason":"凭证引用不存在: 'llm:m1'"}

        llm_admin =self ._patch_rt (monkeypatch ,client =FakeClient ())
        assert llm_admin ._broker_test_custom (self .MATCH ,"gpt-test")is None 

    def test_other_deny_returns_error (self ,monkeypatch ):
        class FakeClient :
            def mint_proof (self ,**kw ):
                return "p"

            def authorize (self ,req ):
                return {"decision":"DENY","reason":"授权证明已过期"}

        llm_admin =self ._patch_rt (monkeypatch ,client =FakeClient ())
        out =llm_admin ._broker_test_custom (self .MATCH ,"gpt-test")
        assert out ["ok"]is False and "Broker 拒绝"in out ["error"]

    def test_success_roundtrip_builds_chat_completions_request (self ,monkeypatch ):
        seen ={}

        class FakeClient :
            def mint_proof (self ,**kw ):
                seen ["proof_resource"]=kw ["resource"]
                return "p"

            def authorize (self ,req ):
                assert req ["resource"]=="https://api.example.com/v1/chat/completions"
                return {"decision":"GRANTED","grant":{"grant_id":"g1"}}

            def execute (self ,gid ,op ):
                seen ["op"]=op 
                return {"decision":"OK","status_code":200 ,
                "body":json .dumps ({"choices":[{"message":{"content":"pong"}}]})}

        llm_admin =self ._patch_rt (monkeypatch ,client =FakeClient ())
        out =llm_admin ._broker_test_custom (self .MATCH ,"gpt-test")
        assert out ["ok"]is True and out ["reply"]=="pong"
        assert seen ["op"]["json"]["model"]=="gpt-test"
        assert seen ["op"]["auth_scheme"]=="bearer"
        assert seen ["op"]["allow_local"]is False ,"远端地址不得声明 allow_local"

    def test_loopback_base_url_declares_allow_local (self ,monkeypatch ):
        """用户显式配置回环 base_url = 允许本地端点。

        本地模型(ollama/LM Studio 类)的连通性测试经 Broker 仍需可用,op 自动
        声明 allow_local;SSRF 防线对未声明场景照常拦截。
        """
        seen ={}

        class FakeClient :
            def mint_proof (self ,**kw ):
                return "p"

            def authorize (self ,req ):
                return {"decision":"GRANTED","grant":{"grant_id":"g"}}

            def execute (self ,gid ,op ):
                seen ["op"]=op 
                return {"decision":"OK","status_code":200 ,
                "body":json .dumps ({"choices":[{"message":{"content":"pong"}}]})}

        llm_admin =self ._patch_rt (monkeypatch ,client =FakeClient ())
        match =dict (self .MATCH ,base_url ="http://127.0.0.1:11434/v1")
        out =llm_admin ._broker_test_custom (match ,"gpt-test")
        assert out ["ok"]is True 
        assert seen ["op"]["allow_local"]is True 

    def test_loopback_base_helper (self ):
        from foxclaw .api .routes import llm_admin 

        assert llm_admin ._loopback_base ("http://127.0.0.1:11434/v1")
        assert llm_admin ._loopback_base ("http://localhost:8080")
        assert llm_admin ._loopback_base ("http://[::1]:9000")
        assert llm_admin ._loopback_base ("http://api.localhost")
        assert not llm_admin ._loopback_base ("https://api.example.com/v1")
        assert not llm_admin ._loopback_base ("")
        assert not llm_admin ._loopback_base ("http://10.0.0.5:8000")# 内网非回环不放行

    def test_loopback_e2e_with_real_broker (self ,test_dir ,monkeypatch ):
        """真实 Broker 进程 + 回环假上游:连通性测试应通过。"""
        from foxclaw .api .routes import llm_admin 
        from foxclaw .security import broker_runtime 

        up =_Upstream ()
        port =up .start ()
        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        monkeypatch .setenv ("FOXCLAW_CRED_VAULT","memory")
        broker_runtime ._client =None 
        try :
            client =broker_runtime .get_broker_client ()
            client .vault_store ("llm:m1","llm_api_key",SECRET )
            match ={"name":"m1","base_url":f"http://127.0.0.1:{port }/v1","model":"m"}
            out =llm_admin ._broker_test_custom (match ,"m")
            assert out ["ok"]is True ,f"回环连通性测试应放行: {out .get ('error')}"
            assert up .seen ["auth"]==f"Bearer {SECRET }"
        finally :
            up .stop ()
            if broker_runtime ._client is not None :
                broker_runtime ._client .close ()
            broker_runtime ._client =None 

    def test_save_key_mirrors_into_broker_vault (self ,monkeypatch ,fake_kr ):
        from foxclaw .api .routes import llm_admin 
        from foxclaw .security import broker_runtime 

        stored =[]

        class FakeClient :
            def vault_store (self ,ref ,ctype ,secret ):
                stored .append ((ref ,ctype ,secret ))

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"get_broker_client",lambda :FakeClient ())
        fields =llm_admin ._save_key ("m9",SECRET )
        assert fields ["api_key_kr"]is True 
        assert stored ==[("llm:m9","llm_api_key",SECRET )]

    def test_save_key_broker_mirror_failure_is_nonfatal (self ,monkeypatch ,fake_kr ):
        from foxclaw .api .routes import llm_admin 
        from foxclaw .security import broker_runtime 

        class BoomClient :
            def vault_store (self ,ref ,ctype ,secret ):
                raise RuntimeError ("broker down")

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"get_broker_client",lambda :BoomClient ())
        fields =llm_admin ._save_key ("m9",SECRET )# 不抛异常
        assert fields ["api_key_kr"]is True 

    def test_delete_cleans_broker_ref (self ,monkeypatch ):
        deleted =[]

        class FakeClient :
            def vault_delete (self ,ref ):
                deleted .append (ref )

        from foxclaw .api .routes import llm_admin 
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"get_broker_client",lambda :FakeClient ())
        llm_admin ._broker_delete_ref ("m1")
        assert deleted ==["llm:m1"]


        # ── 受控 http 操作支持 JSON 请求体 ───────────────────────────────────


class TestHttpJsonBody :
    def test_execute_sends_json_body (self ,test_dir ):
        captured ={}

        def handler (request :httpx .Request )->httpx .Response :
            captured ["body"]=json .loads (request .read ().decode ("utf-8"))
            return httpx .Response (200 ,json ={"ok":True })

        b =_broker (_audit (test_dir ),transport =httpx .MockTransport (handler ))
        gid =b .authorize (_req ())["grant"]["grant_id"]
        out =b .execute (gid ,_op (method ="POST",json ={"model":"m","max_tokens":5 }))
        assert out ["decision"]=="OK"
        assert captured ["body"]=={"model":"m","max_tokens":5 }


        # ── 工作项 6:跨执行后端授权(execution_backend 绑定进 HMAC 证明) ───────


class TestCrossBackendGrant :
    def test_authorize_backend_mismatch_denied (self ,test_dir ):
        b =_broker (_audit (test_dir ))
        out =b .authorize (_req (execution_backend ="serve",
        authorization_proof =_proof (execution_backend ="local")))
        assert out ["decision"]=="DENY"
        assert "execution_backend"in out ["reason"]

    def test_grant_binds_minting_backend (self ,test_dir ):
        b =_broker (_audit (test_dir ),transport =_echo_transport ())
        gid =b .authorize (_req ())["grant"]["grant_id"]
        assert b .execute (gid ,_op ())["decision"]=="OK"
        assert b ._grants [gid ].execution_backend =="local"


        # ── 探活重生(验证发现 2):Broker 进程死亡 → get_broker_client 重生 ──


class TestBrokerRespawn :
    class _FakeProc :
        def __init__ (self ,alive ):
            self ._alive =alive 

        def poll (self ):
            return None if self ._alive else 1 

    def _fake_cls (self ,registered ):
        outer =self 

        class FakeCls :
            instances =[]

            def __init__ (self ,data_dir ,vault_backend =None ):
                self ._proc =outer ._FakeProc (alive =False )# 每个实例都立即"死亡"
                self .session_token ="sess"
                self .closed =False 
                self .chat_proxy_info =lambda :{"port":12345 }
                self .register_chat_upstream =lambda ref ,base :registered .append ((ref ,base ))
                self .close =lambda :setattr (self ,"closed",True )
                FakeCls .instances .append (self )

        return FakeCls 

    def test_dead_broker_respawns_and_replays_upstreams (self ,test_dir ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        (Path (test_dir )/"custom_models.json").write_text (json .dumps ([
        {"name":"m1","base_url":"http://127.0.0.1:11434/v1"},
        {"name":"bad","base_url":""},# 空 base_url 不登记
        ]),encoding ="utf-8")
        registered :list =[]
        monkeypatch .setattr ("foxclaw.security.broker_client.CredentialBrokerClient",
        self ._fake_cls (registered ))
        broker_runtime ._client =None 
        try :
            c1 =broker_runtime .get_broker_client ()
            assert c1 is not None 
            assert registered ==[("llm:m1","http://127.0.0.1:11434/v1")]
            c2 =broker_runtime .get_broker_client ()# 实例已"死"→ 探活重生
            assert c2 is not c1 and c1 .closed 
            assert registered ==[("llm:m1","http://127.0.0.1:11434/v1")]*2 ,"重生后必须重放 upstream 登记"
        finally :
            if broker_runtime ._client is not None :
                broker_runtime ._client .close ()
            broker_runtime ._client =None 

    def test_real_broker_respawn_ipc (self ,test_dir ,monkeypatch ):
        """真实 Broker 子进程:kill 后 get_broker_client 自动重生且 IPC 可用。"""
        from foxclaw .security import broker_runtime 

        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        monkeypatch .setenv ("FOXCLAW_CRED_VAULT","memory")
        broker_runtime ._client =None 
        try :
            c1 =broker_runtime .get_broker_client ()
            assert c1 ._proc .poll ()is None 
            c1 ._proc .kill ()
            for _ in range (50 ):
                if c1 ._proc .poll ()is not None :
                    break 
                time .sleep (0.02 )
            assert c1 ._proc .poll ()is not None 
            c2 =broker_runtime .get_broker_client ()
            assert c2 is not c1 and c2 ._proc .poll ()is None ,"重生后进程必须存活"
            assert int (c2 .chat_proxy_info ()["port"])>0 ,"重生后 IPC 正常"
        finally :
            if broker_runtime ._client is not None :
                broker_runtime ._client .close ()
            broker_runtime ._client =None 


            # ── 聊天凭证代理(模式 A) ────────────────────────────────


class _Upstream :
    """回环假上游:记录收到的 Authorization 与 body,返回固定 JSON。"""

    def __init__ (self ):
        self .seen ={}
        self .server =None 

    def start (self )->int :
        from http .server import BaseHTTPRequestHandler ,ThreadingHTTPServer 

        outer =self 

        class H (BaseHTTPRequestHandler ):
            protocol_version ="HTTP/1.0"

            def log_message (self ,*a ,**k )->None :
                pass 

            def do_POST (self )->None :
                length =int (self .headers .get ("Content-Length")or 0 )
                outer .seen ["auth"]=self .headers .get ("Authorization","")
                outer .seen ["x_api_key"]=self .headers .get ("x-api-key","")
                outer .seen ["anthropic_version"]=self .headers .get ("anthropic-version","")
                outer .seen ["body"]=self .rfile .read (length )if length else b""
                body =b'{"choices":[{"message":{"content":"pong"}}]}'
                self .send_response (200 )
                self .send_header ("Content-Type","application/json")
                self .send_header ("Content-Length",str (len (body )))
                self .end_headers ()
                self .wfile .write (body )

        self .server =ThreadingHTTPServer (("127.0.0.1",0 ),H )
        threading .Thread (target =self .server .serve_forever ,daemon =True ).start ()
        return self .server .server_address [1 ]

    def stop (self )->None :
        if self .server is not None :
            self .server .shutdown ()

    @property 
    def url (self )->str :
        return f"http://127.0.0.1:{self .server .server_address [1 ]}"


class TestChatProxy :
    def _proxy (self ,ref ="llm:m1"):
        from foxclaw .security .chat_proxy import ChatProxy 

        v =CredentialVault (backend ="memory")
        v .store (ref ,"llm_api_key",SECRET )
        p =ChatProxy (v ,"sess-tok")
        return p 

    def test_injects_real_credential_upstream (self ):
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:m1",up .url )
            proxy_port =p .start ()
            r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
            headers ={"Authorization":"Bearer sess-tok",
            "Content-Type":"application/json"},
            json ={"model":"gpt-test"})
            assert r .status_code ==200 and "pong"in r .text 
            assert up .seen ["auth"]==f"Bearer {SECRET }","上游必须收到真凭证"
            assert SECRET not in r .text ,"真凭证不得出现在代理响应中"
        finally :
            up .stop ()
            p .stop ()

    def test_wrong_token_401 (self ):
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:m1",up .url )
            proxy_port =p .start ()
            r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
            headers ={"Authorization":"Bearer wrong"})
            assert r .status_code ==401 and SECRET not in r .text 
        finally :
            up .stop ()
            p .stop ()

    def test_unregistered_ref_404_no_open_proxy (self ):
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:other",up .url )
            proxy_port =p .start ()
            r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
            headers ={"Authorization":"Bearer sess-tok"})
            assert r .status_code ==404 and SECRET not in r .text ,"未登记 ref 一律 404(防开放代理)"
        finally :
            up .stop ()
            p .stop ()

    def test_sse_style_multi_chunk_pass_through (self ):
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:m1",up .url )
            proxy_port =p .start ()
            with httpx .stream ("POST",
            f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
            headers ={"Authorization":"Bearer sess-tok"},
            json ={})as r :
                assert r .status_code ==200 
                assert "pong"in "".join (r .iter_text ())
        finally :
            up .stop ()
            p .stop ()

            # ── 协议扩展:auth style(x-api-key 头族,收编非 OpenAI 兼容家族) ──

    def test_auth_style_x_api_key_injection (self ):
        """x-api-key style:入站令牌走 x-api-key 头也认,上游收到真凭证。"""
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:m1",up .url ,auth_style ="x-api-key")
            proxy_port =p .start ()
            # anthropic SDK 形态:api_key=会话令牌走 x-api-key 头 + anthropic-version
            r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/v1/messages",
            headers ={"x-api-key":"sess-tok",
            "anthropic-version":"2023-06-01",
            "Content-Type":"application/json"},
            json ={"model":"m"})
            assert r .status_code ==200 and "pong"in r .text 
            assert up .seen ["x_api_key"]==SECRET ,"上游必须经 x-api-key 收到真凭证"
            assert up .seen ["auth"]=="","x-api-key style 不得再发 Authorization"
            assert up .seen ["anthropic_version"]=="2023-06-01","版本头须透传"
            assert "sess-tok"not in r .text ,"会话令牌不得出现在代理响应中"
        finally :
            up .stop ()
            p .stop ()

    def test_session_token_via_any_header_form (self ):
        """会话令牌三通道等价:Bearer / x-api-key / x-goog-api-key 任一都认。"""
        import httpx 

        up =_Upstream ()
        up .start ()
        try :
            p =self ._proxy ()
            p .register_upstream ("llm:m1",up .url )# bearer style
            proxy_port =p .start ()
            for form in ({"x-api-key":"sess-tok"},{"x-goog-api-key":"sess-tok"}):
                r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
                headers ={**form ,"Content-Type":"application/json"},
                json ={"model":"m"})
                assert r .status_code ==200 ,f"{form } 应被认作有效会话凭证"
            r =httpx .post (f"http://127.0.0.1:{proxy_port }/llm/m1/chat/completions",
            headers ={"x-api-key":"wrong"},
            json ={"model":"m"})
            assert r .status_code ==401 ,"错令牌仍 401"
        finally :
            up .stop ()
            p .stop ()

    def test_unknown_auth_style_rejected (self ):
        p =self ._proxy ()
        with pytest .raises (ValueError ):
            p .register_upstream ("llm:m1","http://127.0.0.1:1",auth_style ="query-key")


class TestChatProxyE2E :
    def test_subprocess_end_to_end (self ,test_dir ):
        import httpx 

        from foxclaw .security .broker_client import CredentialBrokerClient 

        up =_Upstream ()
        up .start ()
        client =None 
        try :
            client =CredentialBrokerClient (data_dir =test_dir ,vault_backend ="memory")
            client .vault_store ("llm:m1","llm_api_key",SECRET )
            client .register_chat_upstream ("llm:m1",up .url )
            info =client .chat_proxy_info ()
            assert int (info .get ("port")or 0 )>0 
            r =httpx .post (f"http://127.0.0.1:{info ['port']}/llm/m1/chat/completions",
            headers ={"Authorization":f"Bearer {client .session_token }"},
            json ={"model":"m"})
            assert r .status_code ==200 
            assert up .seen ["auth"]==f"Bearer {SECRET }"
        finally :
            up .stop ()
            if client is not None :
                client .close ()


class TestPresetEnrollment :
    """/T01 收尾:preset OpenAI 兼容家族凭证收编(env key → Vault + 回环代理)。"""

    def test_preset_build_uses_proxy_and_scrubs_env (self ,test_dir ,monkeypatch ):
        """真实 Broker 子进程:收编后 SDK 仅持会话令牌,os.environ 明文被擦除。"""
        import httpx 

        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        up =_Upstream ()
        up .start ()
        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        monkeypatch .setenv ("FOXCLAW_CRED_VAULT","memory")
        monkeypatch .setenv ("LLM_API_KEY",SECRET )
        monkeypatch .setenv ("LLM_BASE_URL",up .url )# generic 指向假上游,避免测试流量出公网
        monkeypatch .setattr (broker_runtime ,"_client",None )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())
        try :
            router =ModelRouter (provider ="generic")
            assert router .provider_state =="READY"
            endpoint =broker_runtime .chat_proxy_for ("preset:generic")
            client =router ._client 
            assert str (client .api_key )==broker_runtime .get_broker_client ().session_token ,"SDK 客户端只持有会话令牌,不是真 key"
            assert str (client .base_url ).startswith ("http://127.0.0.1:")
            assert os .environ .get ("LLM_API_KEY")is None ,"收编成功后必须擦除明文 env"
            assert broker_runtime .preset_mirrored ("generic")
            # 端到端:经回环代理调用,上游收到真 key(Bearer 注入在 Broker 内完成)
            r =httpx .post (f"{endpoint ['base_url'].rstrip ('/')}/chat/completions",
            headers ={"Authorization":f"Bearer {endpoint ['api_key']}"},
            json ={"model":"m"})
            assert r .status_code ==200 
            assert up .seen ["auth"]==f"Bearer {SECRET }"
        finally :
            up .stop ()
            if broker_runtime ._client is not None :
                broker_runtime ._client .close ()
            broker_runtime ._client =None 

    def test_preset_disabled_keeps_env_path (self ,test_dir ,monkeypatch ):
        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        monkeypatch .delenv ("FOXCLAW_CREDENTIAL_BROKER",raising =False )
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        monkeypatch .setenv ("DEEPSEEK_API_KEY",SECRET )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())
        router =ModelRouter (provider ="deepseek")
        assert router .provider_state =="READY"
        assert router ._client .api_key ==SECRET ,"开关关闭 = 零行为变化(env 路径不变)"
        assert os .environ .get ("DEEPSEEK_API_KEY")==SECRET 

    def test_preset_enrollment_fail_closed (self ,monkeypatch ):
        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        monkeypatch .setenv ("DEEPSEEK_API_KEY",SECRET )
        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())

        def boom ():
            raise broker_runtime .BrokerUnavailable ("进程退出")

        monkeypatch .setattr (broker_runtime ,"get_broker_client",boom )
        router =ModelRouter .__new__ (ModelRouter )# 直接测 _build_client
        client ,err =router ._build_client ("deepseek","m")
        assert client is None and "fail-closed"in err 
        assert os .environ .get ("DEEPSEEK_API_KEY")==SECRET ,"收编失败不得擦 env(可重试)"

    def test_detection_and_fallback_see_mirrored_providers (self ,monkeypatch ):
        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        for env in ("DEEPSEEK_API_KEY","OPENAI_API_KEY","ANTHROPIC_API_KEY",
        "LLM_PROVIDER","FOXCLAW_PROVIDER"):
            monkeypatch .delenv (env ,raising =False )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",{"deepseek"})
        assert ModelRouter ()._auto_detect ()=="deepseek","env 擦除后,已收编 provider 对路由探测仍可见"
        router =ModelRouter (provider ="openai")
        assert "deepseek"in router ._fallback_order ()
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())
        assert ModelRouter ()._auto_detect ()=="stub"

    def test_anthropic_enrollment_uses_proxy_and_scrubs_env (self ,test_dir ,monkeypatch ):
        """x-api-key 头族凭证的真实 Broker 子进程 E2E 测试。"""
        import httpx 

        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        up =_Upstream ()
        up .start ()
        monkeypatch .setenv ("FOXCLAW_CREDENTIAL_BROKER","1")
        monkeypatch .setenv ("FOXCLAW_DATA_DIR",str (test_dir ))
        monkeypatch .setenv ("FOXCLAW_CRED_VAULT","memory")
        monkeypatch .setenv ("ANTHROPIC_API_KEY",SECRET )
        monkeypatch .setenv ("ANTHROPIC_BASE_URL",up .url )# 假上游,避免测试流量出公网
        monkeypatch .setattr (broker_runtime ,"_client",None )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())
        try :
            router =ModelRouter (provider ="anthropic")
            assert router .provider_state =="READY"
            client =router ._client 
            assert str (client .api_key )==broker_runtime .get_broker_client ().session_token ,"SDK 只持会话令牌,不是真 key"
            assert str (client .base_url ).startswith ("http://127.0.0.1:")
            assert os .environ .get ("ANTHROPIC_API_KEY")is None ,"收编成功后必须擦除明文 env"
            assert broker_runtime .preset_mirrored ("anthropic")
            # 端到端:anthropic SDK 形态(x-api-key 会话令牌 + /v1/messages),
            # 代理按 x-api-key style 注入真凭证
            endpoint =broker_runtime .chat_proxy_for ("preset:anthropic")
            r =httpx .post (f"{endpoint ['base_url'].rstrip ('/')}/v1/messages",
            headers ={"x-api-key":endpoint ["api_key"],
            "anthropic-version":"2023-06-01"},
            json ={"model":"m","max_tokens":1 ,"messages":[]})
            assert r .status_code ==200 
            assert up .seen ["x_api_key"]==SECRET 
            assert up .seen ["auth"]=="","x-api-key style 不发 Bearer"
        finally :
            up .stop ()
            if broker_runtime ._client is not None :
                broker_runtime ._client .close ()
            broker_runtime ._client =None 

    def test_anthropic_enrollment_fail_closed (self ,monkeypatch ):
        from foxclaw .core .model_router import ModelRouter 
        from foxclaw .security import broker_runtime 

        monkeypatch .setenv ("ANTHROPIC_API_KEY",SECRET )
        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"_mirrored_presets",set ())

        def boom ():
            raise broker_runtime .BrokerUnavailable ("进程退出")

        monkeypatch .setattr (broker_runtime ,"get_broker_client",boom )
        router =ModelRouter .__new__ (ModelRouter )
        client ,err =router ._build_client ("anthropic","m")
        assert client is None and "fail-closed"in err 
        assert os .environ .get ("ANTHROPIC_API_KEY")==SECRET ,"收编失败不得擦 env(可重试)"


class TestModelRouterCustomProxy :
    def _router (self ,test_dir ):
        import os as _os 

        from foxclaw .core .model_router import ModelRouter 

        _os .environ ["FOXCLAW_DATA_DIR"]=str (test_dir )
        (Path (test_dir )/"custom_models.json").write_text (json .dumps ([
        {"name":"m1","base_url":"https://api.example.com/v1",
        "api_key_kr":True ,"model":"gpt-test"}]),encoding ="utf-8")
        return ModelRouter .__new__ (ModelRouter )# 只测 _build_custom_client,跳过重初始化

    def test_broker_enabled_uses_proxy_and_hides_key (self ,test_dir ,fake_kr ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )
        monkeypatch .setattr (broker_runtime ,"chat_proxy_for",lambda name :{
        "base_url":"http://127.0.0.1:54321/llm/m1","api_key":"sess-tok"})
        client ,model ,err =self ._router (test_dir )._build_custom_client ("m1")
        assert err ==""and model =="gpt-test"
        assert str (client .base_url ).rstrip ("/")=="http://127.0.0.1:54321/llm/m1"
        assert client .api_key =="sess-tok","SDK 客户端只持有会话令牌,不是真 key"

    def test_broker_down_fails_closed (self ,test_dir ,fake_kr ,monkeypatch ):
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :True )

        def boom (name ):
            raise BrokerUnavailable ("进程退出")

        monkeypatch .setattr (broker_runtime ,"chat_proxy_for",boom )
        client ,_model ,err =self ._router (test_dir )._build_custom_client ("m1")
        assert client is None and "fail-closed"in err 

    def test_disabled_keeps_legacy_path (self ,test_dir ,fake_kr ,monkeypatch ):
        from foxclaw .core import secrets as _secrets 
        from foxclaw .security import broker_runtime 

        monkeypatch .setattr (broker_runtime ,"broker_enabled",lambda :False )
        _secrets .store ("m1",SECRET )
        client ,_model ,err =self ._router (test_dir )._build_custom_client ("m1")
        assert err ==""
        assert client .api_key ==SECRET ,"开关关闭时行为零变化(现状路径)"


if __name__ =="__main__":
    sys .exit (pytest .main ([__file__ ,"-q"]))
