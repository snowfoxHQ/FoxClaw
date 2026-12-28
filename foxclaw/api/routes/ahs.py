"""AHS 执行链:技能安装/管理、MCP 接入、Markdown 指令技能、策略封杀、运行、断路器、钩子审计。

从 foxclaw/api.py 原样搬移(纯搬移,零行为变更)。共享 OS 实例经 `_api.current_os()`
晚绑定读取;路由用 `@app` 装饰器在 import 时注册。
"""

import asyncio
import uuid
from typing import Literal ,Optional ,cast

from fastapi import HTTPException ,Request
from pydantic import BaseModel

import foxclaw .api as _api
from ..import app
from ..import _idempotency as _api_idem
from ..middleware import request_subject


class AHSRunPayload (BaseModel ):
    task :str
    confirmed :bool =False
    resume_state :Optional [dict ]=None
    confirm_nonce :str =""
    idempotency_key :str =""


@app .get ("/api/ahs/skills")
async def ahs_list_skills ():
    """列出注册的 skill(含信任分级 trust + 封杀标记 blocked)。"""
    pol =_api .os_instance ().skill_policy
    out =_api .os_instance ().skill_registry .catalog ()
    for s in out :
        s ["blocked"]=pol .is_blocked (s .get ("id",""))
    return {"skills":out }


class PolicyDenyPayload (BaseModel ):
    id :str


@app .get ("/api/ahs/policy")
async def ahs_policy_get ():
    """全局封杀策略快照(deny/allow)。"""
    return _api .os_instance ().skill_policy .snapshot ()


@app .post ("/api/ahs/policy/deny")
async def ahs_policy_deny (p :PolicyDenyPayload ):
    """封杀一个技能 id(deny 压倒 enable,立即对所有执行/注入生效)。"""
    _api .os_instance ().skill_policy .deny (p .id )
    return {"ok":True ,"policy":_api .os_instance ().skill_policy .snapshot ()}


@app .delete ("/api/ahs/policy/deny/{skill_id}")
async def ahs_policy_undeny (skill_id :str ):
    """解封。被 policy 层(管理员 FOXCLAW_POLICY_DENY / policy.json)锁定的技能运行时无法解封,
    诚实返回 ok=False + 原因(不再假报成功);其余情况与改前一致(ok=True)。"""
    _api .os_instance ().skill_policy .undeny (skill_id )
    snap =_api .os_instance ().skill_policy .snapshot ()
    if skill_id in snap .get ("policy_deny",[]):
        return {"ok":False ,
        "reason":f"「{skill_id }」被管理员策略(policy 层)锁定,运行时无法解封","policy":snap }
    return {"ok":True ,"policy":snap }


class SkillInstallPayload (BaseModel ):
    id :str
    name :str
    description :str =""
    kind :str
    triggers :list =[]
    side_effect :str ="write"
    destructive :bool =False
    external :bool =True
    params :dict ={}
    endpoint :str =""
    http_method :str ="GET"
    http_headers :dict ={}
    param_location :str ="auto"
    allow_local :bool =False
    timeout :float =10.0
    mcp_server :str =""
    mcp_tool :str =""
    execution_backend :Literal ["local","serve","auto"]|None =None
    requires_audit :bool =False
    acknowledged :bool =False


class SkillPatchPayload (BaseModel ):
    enabled :bool


class SkillTestPayload (BaseModel ):
    args :dict ={}
    confirmed :bool =False
    mode :str ="strict"
    confirm_nonce :str =""
    idempotency_key :str =""


_SKILL_KINDS ={"web_api","mcp"}
_SIDE_EFFECTS ={"read","write","send","pay"}


def _validate_install (p :"SkillInstallPayload"):
    if ("execution_backend"in p .model_fields_set
    or "requires_audit"in p .model_fields_set ):
        raise HTTPException (400 ,
        "执行后端与审计要求由全局配置或管理面决定,安装数据不得声明")
    if p .kind not in _SKILL_KINDS :
        raise HTTPException (400 ,"kind 只能是 web_api 或 mcp(不支持从界面安装本地代码技能)")
    if p .side_effect not in _SIDE_EFFECTS :
        raise HTTPException (400 ,"side_effect 非法")
    if p .kind =="web_api":
        if not (p .endpoint .startswith ("http://")or p .endpoint .startswith ("https://")):
            raise HTTPException (400 ,"web_api 需合法 http(s) endpoint")
    if p .kind =="mcp"and not (p .mcp_server and p .mcp_tool ):
        raise HTTPException (400 ,"mcp 需同时提供 mcp_server 与 mcp_tool")


def _persistence_message (saved :dict )->str :
    """三态反馈:不因凭证未持久化而谎报完整成功,也不泄露凭证值。"""
    if not saved .get ("config_saved"):
        return "技能配置保存失败,凭证未写入安全存储"
    if not saved .get ("credentials_persisted"):
        return ("技能配置已保存,但凭证未能写入安全存储;"
        "凭证仅在当前进程可用,重启后需要重新提供")
    return "技能配置与凭证均已安全保存"


@app .post ("/api/ahs/skills")
async def ahs_install_skill (p :SkillInstallPayload ):
    """安装/注册一个 web_api|mcp 技能(过安装审核门 + 持久化)。同 id 覆盖更新。"""
    _validate_install (p )
    from foxclaw .skills import SideEffect ,SkillKind ,SkillSpec
    from foxclaw .skills .review import review_install
    reg =_api .os_instance ().skill_registry
    _existing =reg .get (p .id )
    if _existing is not None and _existing .source =="builtin":
        raise HTTPException (409 ,"该 id 属于内置技能,不能覆盖")
    existed =_existing is not None
    spec =SkillSpec (
    id =p .id ,name =p .name ,description =p .description ,
    kind =cast (SkillKind ,p .kind ),triggers =list (p .triggers ),
    side_effect =cast (SideEffect ,p .side_effect ),
    destructive =p .destructive ,external =p .external ,params =dict (p .params ),
    endpoint =p .endpoint ,http_method =p .http_method ,http_headers =dict (p .http_headers ),
    param_location =p .param_location ,allow_local =p .allow_local ,timeout =p .timeout ,
    mcp_server =p .mcp_server ,mcp_tool =p .mcp_tool ,source ="user",
    )
    verdict =review_install (spec )
    if verdict ["verdict"]=="deny":
        raise HTTPException (403 ,detail ={"error":"install_denied","reasons":verdict ["reasons"]})
    if verdict ["verdict"]=="warn"and not p .acknowledged :
        raise HTTPException (409 ,detail ={"needs_ack":True ,"warnings":verdict ["warnings"]})
    reg .register (spec )
    saved =_api .os_instance ().skill_store .save (reg )
    return {"ok":saved ["config_saved"] ,"skill":spec .to_dict (),
    "created":not existed ,"warnings":verdict ["warnings"],
    "persistence":saved ,"message":_persistence_message (saved )}


@app .patch ("/api/ahs/skills/{skill_id}")
async def ahs_patch_skill (skill_id :str ,p :SkillPatchPayload ):
    """启停一个技能(内置/用户均可,持久化)。"""
    reg =_api .os_instance ().skill_registry
    sp =reg .get (skill_id )
    if sp is None :
        raise HTTPException (404 ,"技能不存在")
    sp .enabled =bool (p .enabled )
    saved =_api .os_instance ().skill_store .save (reg )
    return {"ok":saved ["config_saved"] ,"skill":sp .to_dict (),
    "persistence":saved ,"message":_persistence_message (saved )}


@app .delete ("/api/ahs/skills/{skill_id}")
async def ahs_delete_skill (skill_id :str ):
    """删除用户安装的技能;内置技能不可删(只能停用)。"""
    reg =_api .os_instance ().skill_registry
    sp =reg .get (skill_id )
    if sp is None :
        raise HTTPException (404 ,"技能不存在")
    if sp .source =="builtin":
        raise HTTPException (409 ,"内置技能不可删除,只能停用")
    reg .unregister (skill_id )
    _api .os_instance ().skill_store .save (reg )
    return {"ok":True }


@app .post ("/api/ahs/skills/{skill_id}/test")
async def ahs_test_skill (skill_id :str ,p :SkillTestPayload ):
    """单技能测试调用:走真实权限管线/断路器/SSRF。副作用未确认 → needs_confirmation。"""
    reg =_api .os_instance ().skill_registry
    sp =reg .get (skill_id )
    if sp is None :
        raise HTTPException (404 ,"技能不存在")
    res =await asyncio .to_thread (_api .os_instance ().skill_adapter .invoke ,
    sp ,p .args ,p .confirmed ,p .mode ,
    confirm_nonce =p .confirm_nonce ,
    idempotency_key =p .idempotency_key )
    return res .to_dict ()


class McpServerPayload (BaseModel ):
    id :str
    name :str =""
    url :str
    headers :dict ={}
    transport :str ="streamable_http"
    acknowledged :bool =False


@app .post ("/api/ahs/mcp/servers")
async def mcp_add_server (p :McpServerPayload ):
    """接入一个远程 MCP server:审核→连接拉工具→批量注册 mcp 技能→持久化。"""
    from foxclaw .skills .review import review_mcp_server
    from foxclaw .skills .mcp_client import tool_to_spec
    if p .transport not in ("streamable_http","sse"):
        raise HTTPException (400 ,"transport 只能是 streamable_http 或 sse")
    if not (p .url .startswith ("http://")or p .url .startswith ("https://")):
        raise HTTPException (400 ,"url 需为 http(s)")
    verdict =review_mcp_server (p .url )
    if verdict ["verdict"]=="deny":
        raise HTTPException (403 ,detail ={"error":"install_denied","reasons":verdict ["reasons"]})
    if verdict ["verdict"]=="warn"and not p .acknowledged :
        raise HTTPException (409 ,detail ={"needs_ack":True ,"warnings":verdict ["warnings"]})
    cfg ={"id":p .id ,"name":p .name or p .id ,"url":p .url ,
    "headers":dict (p .headers ),"transport":p .transport }
    sentinel =getattr (_api .current_os (),"sentinel",None )
    if sentinel is None and cfg ["headers"]:
        raise HTTPException (403 ,detail ={"error":"guardian_required",
        "reason":"MCP 凭证须由守门人持有:未启用守门人时不得由主进程解密并注入 headers"})
    try :
        if sentinel is not None :
            tools =await asyncio .to_thread (_api .os_instance ().mcp_add_server_guardian ,cfg )
        else :
            tools =await asyncio .to_thread (_api .os_instance ().mcp_manager .add_server ,cfg )
            _api .os_instance ().mcp_store .save (_api .os_instance ().mcp_manager .servers ())
    except Exception as e :
        raise HTTPException (502 ,f"连接 MCP server 失败: {e }")
    reg =_api .os_instance ().skill_registry
    n =0
    for tool in tools :
        reg .register (tool_to_spec (p .id ,tool ));n +=1
    _api .os_instance ().skill_store .save (reg )
    _api .os_instance ().sync_mcp_servers_to_sentinel ()
    return {"ok":True ,"server":{k :cfg [k ]for k in ("id","name","url","transport")},
    "tools_registered":n ,"warnings":verdict ["warnings"]}


@app .get ("/api/ahs/mcp/servers")
async def mcp_list_servers ():
    """列出已接入 MCP server(工具数由注册表派生,无需连接)。"""
    reg =_api .os_instance ().skill_registry
    all_sk =reg .all_including_disabled ()
    out =[]
    for c in _api .os_instance ().mcp_manager .servers ():
        tc =sum (1 for s in all_sk if s .kind =="mcp"and s .mcp_server ==c ["id"])
        out .append ({"id":c ["id"],"name":c ["name"],"url":c ["url"],
        "transport":c ["transport"],"tool_count":tc })
    return {"servers":out }


@app .delete ("/api/ahs/mcp/servers/{server_id}")
async def mcp_remove_server (server_id :str ):
    """移除 server + 其注册的所有 mcp 技能。"""
    mgr =_api .os_instance ().mcp_manager
    if not mgr .remove_server (server_id ):
        raise HTTPException (404 ,"server 不存在")
    reg =_api .os_instance ().skill_registry
    removed =[s .id for s in reg .all_including_disabled ()
    if s .kind =="mcp"and s .mcp_server ==server_id ]
    for sid in removed :
        reg .unregister (sid )
    _api .os_instance ().skill_store .save (reg )
    _api .os_instance ().mcp_store .save (mgr .servers ())
    _api .os_instance ().sync_mcp_servers_to_sentinel ()
    return {"ok":True ,"removed_skills":len (removed )}


@app .post ("/api/ahs/mcp/servers/{server_id}/refresh")
async def mcp_refresh_server (server_id :str ):
    """重连拉工具:新增/更新技能,删除已消失的工具技能。"""
    from foxclaw .skills .mcp_client import tool_to_spec
    mgr =_api .os_instance ().mcp_manager
    if not any (s ["id"]==server_id for s in mgr .servers ()):
        raise HTTPException (404 ,"server 不存在")
    sentinel =getattr (_api .current_os (),"sentinel",None )
    try :
        if sentinel is not None :
            tools =await asyncio .to_thread (sentinel .mcp_list_tools ,server_id )
        else :
            tools =await asyncio .to_thread (mgr .list_tools ,server_id )
    except Exception as e :
        raise HTTPException (502 ,f"刷新失败: {e }")
    reg =_api .os_instance ().skill_registry
    fresh =set ()
    for tool in tools :
        spec =tool_to_spec (server_id ,tool );reg .register (spec );fresh .add (spec .id )
    for s in [s for s in reg .all_including_disabled ()
    if s .kind =="mcp"and s .mcp_server ==server_id and s .id not in fresh ]:
        reg .unregister (s .id )
    _api .os_instance ().skill_store .save (reg )
    return {"ok":True ,"tools":len (fresh )}


class MdSkillPayload (BaseModel ):
    content :str =""
    package_b64 :str =""
    id :str =""
    acknowledged :bool =False


class MdSkillPatchPayload (BaseModel ):
    enabled :bool |None =None
    triggers :list |None =None


@app .post ("/api/ahs/md-skills")
async def md_install (p :MdSkillPayload ):
    """上传/注册一个 SKILL.md 指令技能(单 .md 文本 或 OpenClaw zip 包)。解析→审核→持久化。"""
    from foxclaw .skills .markdown_skill import parse_skill_md ,extract_skill_package
    content ,want_id ,want_version =p .content ,(p .id or None ),""
    if p .package_b64 :
        import base64 as _b64
        try :
            content ,meta =extract_skill_package (_b64 .b64decode (p .package_b64 ))
        except ValueError as e :
            raise HTTPException (400 ,f"OpenClaw 包解析失败: {e }")
        except Exception as e :
            raise HTTPException (400 ,f"包解码失败: {e }")
        want_id =want_id or (meta .get ("slug")or None )
        want_version =str (meta .get ("version")or "")
    try :
        skill =parse_skill_md (content ,id =want_id )
    except ValueError as e :
        raise HTTPException (400 ,f"SKILL.md 解析失败: {e }")
    if want_version and not skill .version :
        skill .version =want_version
    if not p .acknowledged :
        raise HTTPException (409 ,detail ={"needs_ack":True ,"warnings":[
        "此技能会把内容注入你 AI 的提示词、影响其行为,仅从可信来源安装"]})
    from foxclaw .skills .validation import (
        SkillValidationGate ,get_active as _get_evidence ,skill_content_hash ,
    )
    report =SkillValidationGate ().validate (content ,skill_id =skill .id )
    if not report .ok :
        raise HTTPException (422 ,detail ={"validation":report .to_dict ()})
    skill .content_hash =skill_content_hash (skill )
    reg =_api .os_instance ().md_skills
    existed =reg .get (skill .id )is not None
    reg .register (skill )
    _api .os_instance ().md_store .save (reg )
    _ledger =_get_evidence ()
    if _ledger is not None :
        _ledger .record (report ,source ="api",version =skill .version )
    return {"ok":True ,"skill":skill .to_meta (),"created":not existed ,
    "validation":report .to_dict ()}


@app .get ("/api/ahs/md-skills")
async def md_list ():
    pol =_api .os_instance ().skill_policy
    out =_api .os_instance ().md_skills .catalog ()
    for s in out :
        s ["blocked"]=pol .is_blocked (s .get ("id",""))
    return {"skills":out }


@app .get ("/api/ahs/md-skills/{skill_id}")
async def md_get (skill_id :str ):
    s =_api .os_instance ().md_skills .get (skill_id )
    if s is None :
        raise HTTPException (404 ,"指令技能不存在")
    return s .to_dict ()


@app .patch ("/api/ahs/md-skills/{skill_id}")
async def md_patch (skill_id :str ,p :MdSkillPatchPayload ):
    reg =_api .os_instance ().md_skills
    s =reg .get (skill_id )
    if s is None :
        raise HTTPException (404 ,"指令技能不存在")
    if p .enabled is not None :
        s .enabled =bool (p .enabled )
    if p .triggers is not None :
        old_triggers =list (s .triggers or [])
        s .triggers =[str (t ).strip ()for t in p .triggers if str (t ).strip ()]
        from foxclaw .skills .validation import (
            SkillValidationGate ,render_skill_md ,skill_content_hash ,
        )
        report =SkillValidationGate ().validate (render_skill_md (s ),skill_id =s .id )
        if not report .ok :
            s .triggers =old_triggers
            raise HTTPException (422 ,detail ={"validation":report .to_dict ()})
        s .content_hash =skill_content_hash (s )
    _api .os_instance ().md_store .save (reg )
    return {"ok":True ,"skill":s .to_meta ()}


@app .delete ("/api/ahs/md-skills/{skill_id}")
async def md_delete (skill_id :str ):
    reg =_api .os_instance ().md_skills
    if reg .get (skill_id )is None :
        raise HTTPException (404 ,"指令技能不存在")
    reg .unregister (skill_id )
    _api .os_instance ().md_store .save (reg )
    return {"ok":True }


@app .post ("/api/ahs/run")
async def ahs_run (payload :AHSRunPayload ,request :Request ):
    """跑一遍 AHS 执行链:router→planner→composition,全程过 guard+breaker+hooks。
    用 run_async 把同步 compose 放到线程池,避免阻塞事件循环。
    暴露 pending_confirmation/is_pending,供前端识别"待确认"并断点续跑
    (确认后带 confirmed=True + resume_state 重发本接口)。
    关键操作还需带 confirm_nonce(响应里的 pending_confirmation.confirm_nonce);
    缺/错/过期 → 仍返回 pending_confirmation 并换发新码,不会执行。"""
    async def _execute ():
        from foxclaw .skills import set_loop_session ,reset_loop_session
        from foxclaw .skills .pipeline import verified_resume_state
        subject =request_subject (request )
        verified_state =(verified_resume_state (payload .resume_state ,subject )
        if payload .resume_state else None )
        verified_tid =str ((verified_state or {}).get ("task_id")or "")
        sid =(str ((verified_state or {}).get ("session_id")or "")
        or verified_tid or f"ahs_{uuid .uuid4 ().hex [:8 ]}")
        token =set_loop_session (sid )
        try :
            res =await _api .os_instance ().ahs_pipeline .run_async (
            payload .task ,confirmed =payload .confirmed ,
            resume_state =payload .resume_state ,
            confirm_nonce =payload .confirm_nonce ,
            request_subject =subject )
            return {
            "task":res .task ,"route":res .route ,"plan":res .plan ,
            "composition":res .composition ,"success":res .success ,
            "summary":res .summary ,
            "pending_confirmation":res .pending_confirmation ,
            "is_pending":res .is_pending ,
            },200
        except Exception as e :
            return {"success":False ,"summary":f"执行链异常: {e }"},200
        finally :
            reset_loop_session (token )

    return await _api_idem .run (
        guard =_api .os_instance ().api_idempotency ,
        request =request ,
        endpoint ="/api/ahs/run" ,
        client_key =payload .idempotency_key ,
        payload ={"target":"ahs_pipeline" ,
                  **payload .model_dump (mode ="json",exclude ={"idempotency_key"})} ,
        executor =_execute ,
        )


@app .get ("/api/serve/contracts/{contract_id}")
async def serve_query_contract (contract_id :str ):
    """查询 Serve 契约状态；steps.args 保留服务端的 redacted_fields 与 *** 脱敏值。"""
    executor =_api .os_instance ().execution_executor
    try :
        result =await asyncio .to_thread (executor .query_contract ,contract_id )
    except Exception as exc :
        raise HTTPException (503 ,f"Serve 契约查询失败({type (exc ).__name__ })")from None
    return {"status":result .status ,"category":result .category .value ,
    "contract":result .data ,"execution_backend":"serve"}


@app .get ("/api/ahs/breaker")
async def ahs_breaker_status ():
    """断路器状态:各 skill 的失败计数与开闸情况。"""
    br =_api .os_instance ().skill_adapter .breaker
    return {"breakers":{sid :br .status (sid )for sid in br ._entries }}


@app .get ("/api/ahs/hooks/audit")
async def ahs_hooks_audit ():
    """钩子审计日志(最近 20 条)。"""
    return {"audit":_api .os_instance ().skill_adapter .hooks .recent_audit (20 )}
