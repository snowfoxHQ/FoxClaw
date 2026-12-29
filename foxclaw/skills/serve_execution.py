"""Serve 客户端委派执行：认领/回报证据的持久状态机接线。"""
from __future__ import annotations

from typing import Callable

from .serve_journal import UNCERTAIN_RESULT_STATUSES ,ServeExecutionJournal ,fingerprint
from .serve_types import ServeCategory ,ServeResult


class ServeExecutionClient :
    """把 Serve 五工具中的 claim/report 与持久 journal 绑在一起。"""

    def __init__ (self ,call :Callable [[str ,dict ],dict] ,
    category :Callable [[str ],ServeCategory] ,journal :ServeExecutionJournal ):
        self ._call =call
        self ._category =category
        self .journal =journal

    def journal_entry (self ,contract_id :str )->dict |None :
        return self .journal .get (contract_id )

    def claim_execution (self ,contract_id :str ,*,task_id :str ="",
    skill_id :str ="",idempotency_key :str ="")->ServeResult :
        """原提交者一次性认领:持久日志原子占位后调用 Serve。

        认领响应包含未脱敏参数,调用方不得替换或增删。日志在案且未终结的
        契约直接拒绝二次认领；传输异常保留 uncertain,不自动重试。
        """
        cid =str (contract_id or "")
        binding =fingerprint ({"contract_id":cid ,"task_id":task_id ,
        "skill_id":skill_id ,"idempotency_key":idempotency_key })
        ok ,why =self .journal .reserve (
        cid ,idempotency_key =idempotency_key ,task_id =task_id ,
        skill_id =skill_id ,binding_fingerprint =binding )
        if not ok :
            return ServeResult (
            "already_claimed",ServeCategory .CONFLICT ,
            {"contract_id":cid ,"journal_state":why },
            f"执行日志不允许再次认领({ why })")
        try :
            data =self ._call ("serve_claim_execution",{"contract_id":cid })
        except Exception as exc :
            self .journal .mark_uncertain (
            cid ,f"claim_transport_error:{type (exc ).__name__ }")
            return ServeResult (
            "execution_uncertain",ServeCategory .EXECUTION_UNCERTAIN ,
            {"contract_id":cid },
            f"认领请求结果不确定({type (exc ).__name__ })；未自动重试")
        status =str (data .get ("status")or "unknown")
        if status =="executing":
            ok_done =self .journal .complete_claim (
            cid ,str (data .get ("execution_grant")or ""),data .get ("steps")or [])
            if not ok_done :
                return ServeResult (
                "execution_uncertain",ServeCategory .EXECUTION_UNCERTAIN ,
                {"contract_id":cid },
                "认领结果落盘状态已变化，未获得执行权；不自动重试")
        elif (status in UNCERTAIN_RESULT_STATUSES
        or self ._category (status)==ServeCategory .EXECUTION_UNCERTAIN):
            self .journal .mark_uncertain (cid ,f"claim_status:{status }")
        else :
            self .journal .abort_claim (cid ,status )
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""))

    def report_execution (self ,contract_id :str ,grant :str ,outcome :str ,
    evidence :dict )->ServeResult :
        """回报执行结果与证据。先核 journal 的 grant/steps 并落证据指纹。

        回报失败或状态不明保留 uncertain 与证据,供显式重试；不自动重放。
        """
        cid =str (contract_id or "")
        entry =self .journal .get (cid )or {}
        steps =entry .get ("steps")or []
        ok ,why ,_efp =self .journal .prepare_report (
        cid ,grant =grant ,steps =steps ,outcome =outcome ,evidence =evidence )
        if not ok :
            conflict_status ="already_reported"if why =="already_reported"else "report_conflict"
            return ServeResult (
            conflict_status ,self ._category (conflict_status) ,
            {"contract_id":cid ,"reason":why },f"执行日志拒绝回报({ why })")
        if why =="reuse_evidence":
            payload =self .journal .report_payload (cid )or {}
            grant =payload .get ("grant")or grant
            outcome =payload .get ("outcome")or outcome
            evidence =payload .get ("evidence")or evidence
        try :
            data =self ._call ("serve_report_execution",{
            "contract_id":cid ,"grant":grant ,
            "outcome":outcome ,"evidence":evidence ,
            })
        except Exception as exc :
            self .journal .mark_uncertain (
            cid ,f"report_transport_error:{type (exc ).__name__ }")
            return ServeResult (
            "execution_uncertain",ServeCategory .EXECUTION_UNCERTAIN ,
            {"contract_id":cid },
            f"执行回报结果不确定({type (exc ).__name__ })；证据已保留,未自动重试")
        status =str (data .get ("status")or "unknown")
        finished =self .journal .finish_report (cid ,status ,str (data .get ("reason")or ""))
        if not finished :
            return ServeResult (
            "execution_uncertain",ServeCategory .EXECUTION_UNCERTAIN ,
            {"contract_id":cid },
            "执行回报结果已返回但日志状态落盘失败，未自动重试")
        return ServeResult (status ,self ._category (status ),data ,
        str (data .get ("reason")or ""))
