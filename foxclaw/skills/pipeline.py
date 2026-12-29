"""
AHS 执行链 (Execution Pipeline) —— Agent Harness Skills 标准的全面落地。

把 6 个元 skill 串成一条可运行的执行链:

  task → [router 选主skill] → 复杂? → [planner 拆解]
                                    → [composition 编排多skill]
       每步 skill 执行都过 [guard 权限] + [breaker 断路] + [hooks 钩子]
       全程 IO 遵循 [execution-contract],结果可审计

router / planner / composition 在这里实现;guard / breaker / hooks 复用
permission.py + lifecycle.py;contract 复用 SkillResult。
"""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import inspect
import json
import re
import secrets
from dataclasses import dataclass ,field
from typing import Optional

from ..planning import planner as P

_RESUME_SIGN_KEY =secrets .token_bytes (32 )


def _binding_subject (value )->str :
    return str (value or "").strip ()or "local"


def _resume_mac (state :dict ,request_subject ="" )->str :
    body ={k :v for k ,v in (state or {}).items ()if k !="_resume_binding"}
    payload =json .dumps ({"subject":_binding_subject (request_subject ),"state":body },
    sort_keys =True ,separators =(",",":"),ensure_ascii =False ,default =str )
    return hmac .new (_RESUME_SIGN_KEY ,payload .encode ("utf-8"),hashlib .sha256 ).hexdigest ()


def attach_resume_binding (state :dict ,request_subject ="" )->dict :
    """给待确认状态附服务端签名,绑定请求主体与全部字段(防伪造/篡改)。"""
    out ={k :v for k ,v in dict (state ).items ()if k !="_resume_binding"}
    out ["_resume_binding"]=_resume_mac (out ,request_subject )
    return out


def resume_binding_error (state ,request_subject ="" )->str :
    if not isinstance (state ,dict ):
        return "恢复状态格式无效"
    mac =state .get ("_resume_binding")
    if not isinstance (mac ,str )or not mac :
        return "缺少服务端恢复签名(可能为伪造或过期)"
    if not hmac .compare_digest (mac ,_resume_mac (state ,request_subject )):
        return "恢复签名不匹配(主体或内容被改动)"
    return ""


def verified_resume_task_id (state ,request_subject ="" )->str :
    if not isinstance (state ,dict )or resume_binding_error (state ,request_subject ):
        return ""
    return str (state .get ("task_id")or "")


def verified_resume_state (state ,request_subject ="" )->dict |None :
    if not isinstance (state ,dict )or resume_binding_error (state ,request_subject ):
        return None
    return dict (state )


@dataclass
class RouteResult :
    primary :Optional [str ]=None
    confidence :float =0.0
    candidates :list =field (default_factory =list )
    fallback :Optional [str ]=None
    needs_composition :bool =False
    reason :str =""


def route (task :str ,registry ,fallback_id :str |None =None )->RouteResult :
    """skill-router:把 skill 适配成通用候选,交统一引擎 trigger_route 打分选择。
    算法(否定过滤触发命中 0.8 + 描述领域匹配 0.2)现由 foxclaw.planning 单一真源提供。"""
    skills =registry .all ()
    if not skills :
        return RouteResult (reason ="注册表为空")
    cands =[P .ScoredCandidate (
    id =s .id ,
    triggers =getattr (s ,"triggers",[])or [],
    description =getattr (s ,"description","")or "")
    for s in skills ]
    r =P .trigger_route (task ,cands ,fallback_id =fallback_id )
    return RouteResult (primary =r .primary ,confidence =r .confidence ,
    candidates =r .candidates ,fallback =r .fallback ,
    needs_composition =r .needs_composition ,reason =r .reason )


@dataclass
class PlanTask :
    id :str
    name :str
    suggested_skill :Optional [str ]=None
    dependencies :list =field (default_factory =list )


@dataclass
class Plan :
    intent :str
    tasks :list =field (default_factory =list )
    flow_type :str ="sequential"
    steps :list =field (default_factory =list )
    needs_input :bool =False
    missing :list =field (default_factory =list )


def plan (task :str ,registry )->Plan :
    """planner:把任务拆成结构化计划。拆分/并行标记与算法由 foxclaw.planning 单一真源提供。

    - 含并行连接词(同时/分别/并行)→ 拆成**无依赖**子任务,flow_type=parallel;
    - 含顺序连接词(然后/接着…)→ 拆成**线性依赖链**,flow_type=sequential;
    - 都没有 → 单步。
    依赖关系决定能否并行:parallel 的子任务 dependencies 为空,sequential 的链式依赖前一步。
    """
    task =(task or "").strip ()
    if not task :
        return Plan (intent ="",needs_input =True ,missing =["task"])

    if any (k in task for k in P .PARALLEL_TRIGGERS ):
        parts =P .split_on (task ,P .PARALLEL_TRIGGERS +P .LIST_SEPS )
        flow ="parallel"if len (parts )>1 else "sequential"
    else :
        parts =P .split_on (task ,P .SPLIT_MARKERS )
        flow ="sequential"
    if len (parts )<=1 :
        parts ,flow =[task ],"sequential"

    tasks ,steps =[],[]
    for i ,p in enumerate (parts ,1 ):
        r =route (p ,registry )
        tid =f"T{i }"
        deps =[f"T{i -1 }"]if (i >1 and flow =="sequential")else []
        tasks .append (PlanTask (id =tid ,name =p ,suggested_skill =r .primary ,
        dependencies =deps ))
        steps .append (tid )

    return Plan (intent =task ,tasks =tasks ,flow_type =flow ,steps =steps )


@dataclass
class StageResult :
    stage :int
    skill_id :str
    result :dict


@dataclass
class CompositionResult :
    mode :str
    stages :list =field (default_factory =list )
    final_output :dict =field (default_factory =dict )
    failed :list =field (default_factory =list )
    rolled_back :bool =False
    rollback_clean :bool =True
    rollback_log :list =field (default_factory =list )
    needs_manual :list =field (default_factory =list )
    pending_confirmation :Optional [dict ]=None
    completed_steps :list =field (default_factory =list )
    execution_uncertain :list =field (default_factory =list )
    expired :list =field (default_factory =list )

    @property
    def is_pending (self )->bool :
        """是否处于待确认暂停态。"""
        return self .pending_confirmation is not None

    @property
    def is_failed (self )->bool :
        return bool (self .failed )

    @property
    def is_uncertain (self )->bool :
        return bool (self .execution_uncertain )

    @property
    def is_expired (self )->bool :
        return bool (self .expired )


def _build_args (skill ,task_text :str ,upstream :dict )->dict :
    """把任务文本映射到 skill 声明的参数。

    简化策略:单参数 skill → 把任务文本(或提取的算式)塞给那个参数;
    多参数 skill → 交给 skill 自己解析(传 task + upstream)。
    真实系统里这一步由 LLM 做参数抽取;此处做轻量映射保证可运行。
    """
    params =skill .params or {}
    if not params :
        return {}
    if "expression"in params :
        m =re .search (r"[-+*/().\d\s]+",task_text )
        expr =(m .group (0 ).strip ()if m else task_text )
        return {"expression":expr or task_text }
    if len (params )==1 :
        only =next (iter (params ))
        return {only :task_text }
    return {"task":task_text ,"upstream_outputs":dict (upstream )}


def _rollback (executed ,registry ,res :CompositionResult ,adapter =None ):
    """逆序回滚已执行且有副作用的步骤。

    executed: [(skill_id, output)] 按执行顺序。
    只回滚有副作用(非只读)的;有 compensate 的调用补偿,无的标记需人工处理。
    """
    res .rolled_back =True
    for sid ,output in reversed (executed ):
        skill =registry .get (sid )
        if skill is None :
            continue
        side_effect =getattr (skill ,"side_effect","read")
        if side_effect =="read":
            continue
        comp =getattr (skill ,"compensate",None )
        if comp is not None :
            try :
                if adapter is not None :
                    executor =getattr (adapter ,"executor",None )
                    route =executor .route (skill )if executor is not None else None
                    if route is not None and route .backend =="blocked":
                        raise RuntimeError (route .message or "补偿操作未获准本地执行")
                    gate =getattr (adapter ,"policy_gate",None )
                    if gate is not None :
                        verdict =gate .check_action (
                        skill ,{"output":output },rules =adapter .rules ,
                        confirmed =True )
                        if verdict .level !="allow":
                            raise RuntimeError (
                            f"补偿操作权限裁决为 {verdict .level }: {verdict .reason }")
                comp (output )
                res .rollback_log .append ({"skill":sid ,"status":"compensated",
                "detail":"已调用补偿动作撤销副作用"})
            except Exception as e :
                res .rollback_log .append ({"skill":sid ,"status":"compensate_failed",
                "detail":f"补偿失败: {e }"})
                res .rollback_clean =False
                res .needs_manual .append (sid )
        else :
            res .rollback_log .append ({"skill":sid ,"status":"manual_required",
            "detail":f"{side_effect } 操作无补偿动作,需人工处理"})
            res .rollback_clean =False
            res .needs_manual .append (sid )


def _invoke (adapter ,skill ,args :dict ,confirmed :bool ,confirm_nonce :str ):
    """调 `adapter.invoke`,老 adapter 自动降级为 4 参旧签名。

    测试/第三方 adapter 常只实现 `invoke(skill, args, confirmed=, mode=)`;用签名探测
    而不是 try/except TypeError —— 后者会把 invoke 内部真正的 TypeError 当"签名不兼容"吞掉。
    """
    fn =adapter .invoke
    try :
        params =inspect .signature (fn ).parameters
        accepts =("confirm_nonce"in params
        or any (p .kind is p .VAR_KEYWORD for p in params .values ()))
    except (TypeError ,ValueError ):
        accepts =False
    if accepts :
        return fn (skill ,args ,confirmed =confirmed ,confirm_nonce =confirm_nonce )
    return fn (skill ,args ,confirmed =confirmed )


UNCERTAIN_STATUSES ={
"execution_uncertain","execution_unknown","executing",
"pending_missing","execution_state_unpersisted","evidence_write_failed",
}


def _resume_binding_error (resume_state :dict |None ,task_id :str ,skill_id :str ,
adapter =None )->str :
    """Serve 续跑必须同时绑定任务、幂等键和技能,禁止换契约/换任务复用。"""
    state =resume_state or {}
    if state .get ("kind")!="serve"or not state .get ("contract_id"):
        return ""
    bound_task =str (state .get ("task_id")or "")
    if not bound_task :
        return "待确认状态缺少 task_id"
    if bound_task !=task_id :
        return f"待确认 task_id 不匹配({ bound_task }!={ task_id })"
    if not state .get ("idempotency_key"):
        return "待确认状态缺少 idempotency_key"
    bound_skill =str (state .get ("skill_id")or "")
    if bound_skill and bound_skill !=skill_id :
        return f"待确认 skill_id 不匹配({ bound_skill }!={ skill_id })"
    if adapter is not None :
        try :
            bound =adapter .executor .journal_pending_binding_matches (
            str (state ["contract_id"]) ,task_id =task_id ,skill_id =skill_id ,
            idempotency_key =str (state ["idempotency_key"]) )
        except Exception :
            bound =False
        if not bound :
            return "待确认三元组与已记录绑定不一致"
    return ""


def compose (plan_obj :Plan ,registry ,adapter ,confirmed :bool =False ,
resume_state :dict |None =None ,request_subject :str ="")->CompositionResult :
    """skill-composition:按计划顺序执行各 skill。

    结束态三种:
      · success —— 全部成功
      · pending —— 遇到 needs_confirmation,**暂停(不回滚)**,待用户确认后续跑
      · failed  —— 遇到 blocked/circuit_open/error/timeout,逆序回滚补偿

    needs_confirmation 不再当失败处理:暂停而非回滚,避免撤销已完成的
    有效步骤(反例:创建日程已成功、发邮件待确认,旧逻辑会把日程回滚掉)。
    可选 resume_state(上次 compose 的 pending_confirmation)用于从断点续跑:
    恢复已完成步骤的 upstream/executed 现场,跳过 resume_at 之前的步骤。
    """
    res =CompositionResult (mode =plan_obj .flow_type )
    upstream ={}
    executed =[]

    if resume_state :
        _bind_error =resume_binding_error (resume_state ,request_subject )
        if _bind_error :
            _at =str ((resume_state or {}).get ("resume_at")or "resume ")
            res .failed .append (_at )
            res .final_output ={"error":f"恢复绑定校验失败: {_bind_error }",
            "failed_at":_at }
            return res

    resume_at =None
    resume_task_id =resume_state .get ("resume_at")if resume_state else None
    resume_pending =resume_state or {}
    if resume_state :
        for tid ,sid ,output in resume_state .get ("completed_steps",[]):
            upstream [sid ]=output
            executed .append ((sid ,output ))
            res .completed_steps .append ((tid ,sid ,output ))
        resume_at =resume_task_id

    for i ,t in enumerate (plan_obj .tasks ,1 ):
        is_resume_step =False
        if resume_at :
            if t .id !=resume_at :
                continue
            resume_at =None
            is_resume_step =True
        sid =t .suggested_skill
        if not sid or not registry .get (sid ):
            res .failed .append (t .id );continue
        skill =registry .get (sid )
        call_args =_build_args (skill ,t .name ,upstream )
        # 恢复确认态只覆盖待确认那一步，不得扩展到其余步骤。
        _step_confirmed =confirmed if (not resume_state or is_resume_step )else False
        _nonce =((resume_state or {}).get ("confirm_nonce","")or "")if is_resume_step else ""
        binding_error =""
        if t .id ==resume_task_id :
            binding_error =_resume_binding_error (resume_state ,t .id ,sid ,adapter =adapter )
        if binding_error :
            from .import SkillResult
            out =SkillResult (
            skill .id ,False ,status ="blocked" ,
            message =f"Serve 恢复绑定校验失败: {binding_error }" ,
            execution_backend ="blocked" ,
            contract_id =str ((resume_state or {}).get ("contract_id")or "") ,
            idempotency_key =str ((resume_state or {}).get ("idempotency_key")or "") )
            res .stages .append (StageResult (stage =i ,skill_id =sid ,result =out .to_dict ()))
            res .failed .append (t .id )
            res .final_output ={"error":out .message ,"failed_at":t .id ,
            "contract_id":out .contract_id ,"idempotency_key":out .idempotency_key }
            return res
        if (t .id ==(resume_state or {}).get ("resume_at")
        and (resume_state or {}).get ("kind")=="serve"
        and (resume_state or {}).get ("contract_id")):
            try :
                status =adapter .executor .query_contract (
                (resume_state or {})["contract_id"]).status
            except Exception :
                status ="unknown"
            if status in {"pending","executing","approved","unknown"}:
                res .pending_confirmation =dict (resume_pending )
                res .final_output ={"pending":True ,"at":t .id ,
                "contract_id":resume_pending ["contract_id"]}
                return res
            from .import SkillResult
            if status in UNCERTAIN_STATUSES :
                out =SkillResult (
                skill .id ,False ,status =status ,
                message =f"Serve 契约 {resume_pending ['contract_id']} 状态不确定({status });不重复执行",
                execution_backend ="serve-claim" ,
                contract_id =resume_pending ["contract_id"] ,
                idempotency_key =str (resume_pending .get ("idempotency_key")or "") )
            elif status =="expired":
                out =SkillResult (
                skill .id ,False ,status ="expired" ,
                message =f"Serve 契约 {resume_pending ['contract_id']} 已过期；未自动换 key 重提",
                execution_backend ="serve" ,
                contract_id =resume_pending ["contract_id"] ,
                idempotency_key =str (resume_pending .get ("idempotency_key")or "") )
            elif status =="authorized":
            # 客户端委派：审批通过 → 原提交者认领并本地精确执行
                out =adapter .claim_and_execute (
                skill ,resume_pending ["contract_id"] ,confirm_nonce =_nonce ,
                task_id =str (resume_pending .get ("task_id")or t .id) ,
                idempotency_key =str (resume_pending .get ("idempotency_key")or "") )
            elif status not in {"succeeded","verified"}:
                out =SkillResult (
                skill .id ,False ,status ="blocked",
                message =f"Serve 契约 {resume_pending ['contract_id']} 终态为 {status }",
                execution_backend ="blocked",
                contract_id =resume_pending ["contract_id"] ,
                idempotency_key =str (resume_pending .get ("idempotency_key")or "") )
            else :
                out =SkillResult (
                skill .id ,True ,
                output ={"contract_id":resume_pending ["contract_id"],
                "status":status },
                message =f"Serve 契约已完成（{resume_pending ['contract_id']}）",
                execution_backend ="serve",
                contract_id =resume_pending ["contract_id"] ,
                idempotency_key =str (resume_pending .get ("idempotency_key")or "") )
        else :
            out =_invoke (adapter ,skill ,call_args ,_step_confirmed ,_nonce )
        res .stages .append (StageResult (stage =i ,skill_id =sid ,result =out .to_dict ()))
        if out .status =="expired":
            res .expired .append (t .id )
            res .final_output ={"expired":True ,"at":t .id ,
            "message":out .message ,"contract_id":out .contract_id ,
            "idempotency_key":out .idempotency_key }
            return res
        if out .status in UNCERTAIN_STATUSES :
            res .execution_uncertain .append (t .id )
            res .final_output ={"execution_uncertain":True ,"at":t .id ,
            "message":out .message ,"contract_id":out .contract_id ,
            "idempotency_key":out .idempotency_key }
            return res
        if out .success :
            upstream [sid ]=out .output
            executed .append ((sid ,out .output ))
            res .completed_steps .append ((t .id ,sid ,out .output ))
        elif out .status in ("needs_confirmation","needs_approval"):
            try :
                from . import _loop_session as _ls
                _pending_session =str (_ls .get ()or "")
            except Exception :
                _pending_session =""
            pending ={
            "task_id":t .id ,
            "skill_id":sid ,
            "stage":i ,
            "session_id":_pending_session ,
            "message":out .message ,
            "args":call_args ,
            "completed_steps":list (res .completed_steps ),
            "resume_at":t .id ,
            "confirm_nonce":getattr (out ,"confirm_nonce","")or "",
            "confirm_expires_at":getattr (out ,"confirm_expires_at",0.0 )or 0.0 ,
            }
            if out .contract_id :
                pending .update ({
                "kind":"serve","contract_id":out .contract_id ,
                "execution_backend":out .execution_backend ,
                "idempotency_key":out .idempotency_key ,
                })
                try :
                    bound =adapter .executor .journal_bind_pending (
                    out .contract_id ,task_id =t .id ,skill_id =sid ,
                    idempotency_key =out .idempotency_key )
                except Exception :
                    bound =False
                if not bound :
                    res .pending_confirmation =attach_resume_binding (
                    pending ,request_subject )
                    res .failed .append (t .id )
                    res .final_output ={"error":"Serve 待确认三元组落盘失败,拒绝续跑",
                    "failed_at":t .id ,"contract_id":out .contract_id }
                    return res
            res .pending_confirmation =attach_resume_binding (pending ,request_subject )
            res .final_output ={
            "pending":True ,
            "at":t .id ,
            "completed":[s [0 ]for s in res .completed_steps ],
            }
            if out .status =="needs_approval":
                res .final_output ["contract_id"]=out .contract_id
            return res
        else :
            res .failed .append (t .id )
            res .final_output ={"error":out .message ,"failed_at":t .id }
            if out .idempotency_key :
                res .final_output ["idempotency_key"]=out .idempotency_key
            _rollback (executed ,registry ,res ,adapter =adapter )
            return res
    res .final_output =upstream
    return res


@dataclass
class PipelineResult :
    task :str
    route :dict
    plan :dict
    composition :dict
    success :bool
    summary :str

    @property
    def pending_confirmation (self )->dict |None :
        """待确认状态(若无则 None)。结构见 compose 的 pending_confirmation。"""
        return self .composition .get ("pending_confirmation")

    @property
    def is_pending (self )->bool :
        """是否处于待确认暂停态(此时 success=False,但语义是"暂停等确认")。"""
        return self .pending_confirmation is not None

    @property
    def is_uncertain (self )->bool :
        return bool (self .composition .get ("execution_uncertain"))

    @property
    def is_expired (self )->bool :
        return bool (self .composition .get ("expired"))


class AHSPipeline :
    """AHS 执行链编排器:一条龙跑通 router→planner→composition,全程过 guard+breaker+hooks。"""

    def __init__ (self ,registry ,adapter ):
        self .registry =registry
        self .adapter =adapter

    def run (self ,task :str ,confirmed :bool =False ,
    resume_state :dict |None =None ,confirm_nonce :str ="",
    request_subject :str ="")->PipelineResult :
        """同步执行。resume_state 用于从待确认状态断点续跑
        (传上次返回的 pending_confirmation;确认后调 run(task, confirmed=True, resume_state=...))。

        `confirm_nonce`(关键操作):compose 会把它并进 resume_state 传给 adapter 校验;
        也可以直接放在 resume_state 里(pending_confirmation 已带出该字段)。
        """
        if confirm_nonce :
            resume_state ={**(resume_state or {}),"confirm_nonce":confirm_nonce }
        self .adapter .hooks .fire ("session_start","",{"task":task })

        r =route (task ,self .registry )

        p =plan (task ,self .registry )

        c =compose (p ,self .registry ,self .adapter ,
        confirmed =confirmed ,resume_state =resume_state ,
        request_subject =request_subject )

        self .adapter .hooks .fire ("session_end","",{"task":task })

        success =(not c .failed and not c .execution_uncertain and not c .expired
        and bool (c .stages )and not c .pending_confirmation)
        if c .pending_confirmation :
            if c .pending_confirmation .get ("kind")=="serve":
                summary =c .pending_confirmation .get ("message","已提交 Serve 审批")
            else :
                summary =(f"执行 {len (c .stages )} 步,待确认:"
                f"{c .pending_confirmation ['skill_id']}")
        elif c .execution_uncertain :
            summary =f"执行 {len (c .stages )} 步,状态不确定:{','.join (c .execution_uncertain )}"
        elif c .expired :
            summary =f"执行 {len (c .stages )} 步,契约已过期:{','.join (c .expired )}"
        elif c .failed :
            summary =f"执行 {len (c .stages )} 步,部分失败:{','.join (c .failed )}"
        else :
            summary =f"执行 {len (c .stages )} 步,全部成功"
        return PipelineResult (
        task =task ,
        route ={"primary":r .primary ,"confidence":r .confidence ,
        "needs_composition":r .needs_composition },
        plan ={"intent":p .intent ,"steps":p .steps ,
        "tasks":[{"id":t .id ,"name":t .name ,"skill":t .suggested_skill }
        for t in p .tasks ]},
        composition ={"mode":c .mode ,"stages":len (c .stages ),
        "failed":c .failed ,"final":c .final_output ,
        "rolled_back":c .rolled_back ,"rollback_clean":c .rollback_clean ,
        "rollback_log":c .rollback_log ,"needs_manual":c .needs_manual ,
        "execution_uncertain":c .execution_uncertain ,"expired":c .expired ,
        "pending_confirmation":c .pending_confirmation ,
        "completed_steps":[s [0 ]for s in c .completed_steps ]},
        success =success ,summary =summary )

    async def run_async (self ,task :str ,confirmed :bool =False ,
    resume_state :dict |None =None ,
    confirm_nonce :str ="",request_subject :str ="")->PipelineResult :
        """异步入口:把同步 run 放到线程池,避免阻塞事件循环。

        内部用 asyncio.to_thread 包装,故 run 里的同步 IO(MCP/Web API/本地 handler)
        不会阻塞调用方的事件循环。async 调用方(如 /api/ahs/run)应调本方法。
        注意:asyncio.to_thread 会复制当前 contextvars 到子线程(如 skill actor),
        子线程异常原样抛回 await 处——两者都是想要的行为。
        """
        return await asyncio .to_thread (self .run ,task ,confirmed ,resume_state ,
        confirm_nonce ,request_subject =request_subject )
