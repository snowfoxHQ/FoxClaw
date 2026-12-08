"""Serve 客户端执行日志：认领/执行/回报证据的持久化状态机。

只记录 FoxClaw 客户端可控证据；不推断 Serve 服务端是否已原子执行。
未注入 db_path 时退化为进程内日志，保持既有 standalone 调用方兼容。
"""
from __future__ import annotations 

import hashlib 
import json 
import os 
import sqlite3 
import threading 
import time 
from contextlib import contextmanager 
from typing import Any ,Iterator 

# 非终结或已终结但不可重新认领的状态：再次 claim 必须显式拒绝。
BLOCKING_STATES ={"claiming","claimed","executing","reporting","reported","uncertain"}
# 只有明确失败/过期的记录才允许由调用方显式重新认领；不做自动重试。
RECLAIMABLE_STATES ={"rejected","expired"}
UNCERTAIN_STATES ={"claiming","uncertain"}
REPORTED_STATES ={"succeeded","failed","partial","executed_unaudited","already_reported"}
UNCERTAIN_RESULT_STATUSES ={
"execution_unknown","executing","pending_missing",
"execution_state_unpersisted","evidence_write_failed","unknown",
}


def fingerprint (value :Any )->str :
    payload =json .dumps (value ,sort_keys =True ,separators =(",",":"),
    ensure_ascii =False ,default =str )
    return hashlib .sha256 (payload .encode ("utf-8")).hexdigest ()[:20 ]


class ServeExecutionJournal :
    def __init__ (self ,db_path :str |None =None ):
        self .db_path =str (db_path )if db_path else None 
        self ._lock =threading .RLock ()
        self ._items :dict [str ,dict [str ,Any ]]={}
        self ._pending :dict [str ,dict [str ,Any ]]={}
        if self .db_path :
            os .makedirs (os .path .dirname (self .db_path )or ".",exist_ok =True )
            self ._init_db ()

    @contextmanager 
    def _conn (self )->Iterator [sqlite3 .Connection ]:
        conn =sqlite3 .connect (self .db_path ,timeout =5.0 )
        try :
            try :
                conn .execute ("PRAGMA journal_mode=WAL")
            except sqlite3 .OperationalError :
                pass 
            yield conn 
            conn .commit ()
        except BaseException :
            conn .rollback ()
            raise 
        finally :
            conn .close ()

    def _init_db (self )->None :
        with self ._conn ()as conn :
            conn .execute ("""
                CREATE TABLE IF NOT EXISTS serve_execution_journal (
                    contract_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    skill_id TEXT NOT NULL DEFAULT '',
                    binding_fingerprint TEXT NOT NULL DEFAULT '',
                    grant TEXT NOT NULL DEFAULT '',
                    steps TEXT NOT NULL DEFAULT '[]',
                    steps_fingerprint TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    evidence_fingerprint TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn .execute ("""
                CREATE TABLE IF NOT EXISTS serve_pending_bindings (
                    contract_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    binding_fingerprint TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)

    def _row (self ,row )->dict [str ,Any ]:
        return {
        "contract_id":row [0 ],"idempotency_key":row [1 ],"task_id":row [2 ],
        "skill_id":row [3 ],"binding_fingerprint":row [4 ],"grant":row [5 ],
        "steps":json .loads (row [6 ]or "[]"),"steps_fingerprint":row [7 ],
        "state":row [8 ],"outcome":row [9 ],"evidence":json .loads (row [10 ]or "{}"),
        "evidence_fingerprint":row [11 ],"reason":row [12 ],
        "created_at":row [13 ],"updated_at":row [14 ],
        }

    def get (self ,contract_id :str )->dict [str ,Any ]|None :
        cid =str (contract_id or "")
        with self ._lock :
            if not self .db_path :
                entry =self ._items .get (cid )
                return dict (entry )if entry else None 
            with self ._conn ()as conn :
                row =conn .execute (
                "SELECT contract_id,idempotency_key,task_id,skill_id,"
                "binding_fingerprint,grant,steps,steps_fingerprint,state,outcome,"
                "evidence,evidence_fingerprint,reason,created_at,updated_at "
                "FROM serve_execution_journal WHERE contract_id=?",(cid ,)).fetchone ()
            return self ._row (row )if row else None 

    def reserve (self ,contract_id :str ,*,idempotency_key :str ,task_id :str ,
    skill_id :str ,binding_fingerprint :str )->tuple [bool ,str ]:
        cid =str (contract_id or "")
        now =time .time ()
        with self ._lock :
            if not self .db_path :
                old =self ._items .get (cid )
                if old and old .get ("state")not in RECLAIMABLE_STATES :
                    return False ,"journal_state:"+str (old .get ("state"))
                self ._items [cid ]={
                "contract_id":cid ,"idempotency_key":str (idempotency_key or ""),
                "task_id":str (task_id or ""),"skill_id":str (skill_id or ""),
                "binding_fingerprint":str (binding_fingerprint or ""),
                "grant":"","steps":[],"steps_fingerprint":"",
                "state":"claiming","outcome":"","evidence":{},
                "evidence_fingerprint":"","reason":"",
                "created_at":now ,"updated_at":now ,
                }
                return True ,""
            sql ="""
                INSERT INTO serve_execution_journal
                    (contract_id,idempotency_key,task_id,skill_id,binding_fingerprint,
                     state,created_at,updated_at)
                VALUES (?,?,?,?,?,'claiming',?,?)
                ON CONFLICT(contract_id) DO UPDATE SET
                    idempotency_key=excluded.idempotency_key,
                    task_id=excluded.task_id, skill_id=excluded.skill_id,
                    binding_fingerprint=excluded.binding_fingerprint,
                    state='claiming', created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    grant='', steps='[]', steps_fingerprint='', outcome='',
                    evidence='{}', evidence_fingerprint='', reason=''
                WHERE serve_execution_journal.state IN ('rejected','expired')
            """
            with self ._conn ()as conn :
                cur =conn .execute (sql ,(cid ,str (idempotency_key or ""),
                str (task_id or ""),str (skill_id or ""),
                str (binding_fingerprint or ""),now ,now ))
            if cur .rowcount ==1 :
                return True ,""
            entry =self .get (cid )
            return False ,"journal_state:"+((entry or {}).get ("state")or "unknown")

    def binding_matches (self ,contract_id :str ,*,task_id :str ,
    skill_id :str ,idempotency_key :str )->bool :
        entry =self .get (contract_id )
        if not entry or not entry .get ("binding_fingerprint"):
            return False 
        expected =fingerprint ({
        "contract_id":str (contract_id or ""),"task_id":str (task_id or ""),
        "skill_id":str (skill_id or ""),
        "idempotency_key":str (idempotency_key or ""),
        })
        return str (entry .get ("binding_fingerprint")or "")==expected 

    @staticmethod 
    def _pending_fingerprint (contract_id :str ,*,task_id :str ,
    skill_id :str ,idempotency_key :str )->str :
        return fingerprint ({
        "contract_id":str (contract_id or ""),"task_id":str (task_id or ""),
        "skill_id":str (skill_id or ""),
        "idempotency_key":str (idempotency_key or ""),
        })

    def bind_pending (self ,contract_id :str ,*,task_id :str ,
    skill_id :str ,idempotency_key :str )->bool :
        """记录 pending_confirmation 的三元组；同契约不得改绑到另一组键。"""
        cid =str (contract_id or "")
        fp =self ._pending_fingerprint (
        cid ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )
        now =time .time ()
        with self ._lock :
            if not self .db_path :
                old =self ._pending .get (cid )
                if old and old .get ("binding_fingerprint")!=fp :
                    return False 
                self ._pending [cid ]={
                "task_id":str (task_id or ""),"skill_id":str (skill_id or ""),
                "idempotency_key":str (idempotency_key or ""),
                "binding_fingerprint":fp ,"updated_at":now ,
                }
                return True 
            sql ="""
                INSERT INTO serve_pending_bindings
                    (contract_id,task_id,skill_id,idempotency_key,binding_fingerprint,updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(contract_id) DO UPDATE SET
                    task_id=excluded.task_id, skill_id=excluded.skill_id,
                    idempotency_key=excluded.idempotency_key,
                    binding_fingerprint=excluded.binding_fingerprint,
                    updated_at=excluded.updated_at
                WHERE serve_pending_bindings.binding_fingerprint=excluded.binding_fingerprint
            """
            with self ._conn ()as conn :
                cur =conn .execute (sql ,(cid ,str (task_id or ""),str (skill_id or ""),
                str (idempotency_key or ""),fp ,now ))
            return cur .rowcount ==1 

    def pending_binding_matches (self ,contract_id :str ,*,task_id :str ,
    skill_id :str ,idempotency_key :str )->bool :
        """未记录过绑定时保持兼容；已记录则必须逐字段一致。"""
        cid =str (contract_id or "")
        expected =self ._pending_fingerprint (
        cid ,task_id =task_id ,skill_id =skill_id ,
        idempotency_key =idempotency_key )
        with self ._lock :
            if not self .db_path :
                row =self ._pending .get (cid )
            else :
                with self ._conn ()as conn :
                    row =conn .execute (
                    "SELECT binding_fingerprint FROM serve_pending_bindings "
                    "WHERE contract_id=?",(cid ,)).fetchone ()
        if row is None :
            return True 
        if isinstance (row ,dict ):
            return str (row .get ("binding_fingerprint")or "")==expected 
        return str (row [0 ]or "")==expected 

    def _update (self ,contract_id :str ,*,allowed_states :set [str ]|None =None ,
    **fields )->bool :
        cid =str (contract_id or "")
        now =time .time ()
        with self ._lock :
            if not self .db_path :
                entry =self ._items .get (cid )
                if entry is None :
                    return False 
                if allowed_states and entry .get ("state")not in allowed_states :
                    return False 
                entry .update (fields )
                entry ["updated_at"]=now 
                return True 
            stored =dict (fields )
            for key in ("steps","evidence"):
                if key in stored and not isinstance (stored [key ],str ):
                    stored [key ]=json .dumps (stored [key ],ensure_ascii =False ,default =str )
            stored ["updated_at"]=now 
            columns =",".join (f"{key }=?"for key in stored )
            sql =f"UPDATE serve_execution_journal SET {columns } WHERE contract_id=?"
            params =list (stored .values ())+[cid ]
            if allowed_states :
                marks =",".join ("?"for _ in allowed_states )
                sql +=f" AND state IN ({marks })"
                params .extend (sorted (allowed_states ))
            with self ._conn ()as conn :
                cur =conn .execute (sql ,params )
            return cur .rowcount ==1 

    def complete_claim (self ,contract_id :str ,grant :str ,steps :list )->bool :
        return self ._update (contract_id ,allowed_states ={"claiming"},
        state ="claimed",grant =str (grant or ""),
        steps =list (steps or []),
        steps_fingerprint =fingerprint (steps or []),reason ="")

    def abort_claim (self ,contract_id :str ,reason :str )->bool :
        return self ._update (contract_id ,allowed_states ={"claiming"},
        state ="rejected",reason =str (reason or ""))

    def mark_executing (self ,contract_id :str )->bool :
        return self ._update (contract_id ,allowed_states ={"claimed"},
        state ="executing",reason ="")

    def mark_uncertain (self ,contract_id :str ,reason :str )->bool :
        return self ._update (contract_id ,
        allowed_states ={"claiming","claimed","executing","reporting"},
        state ="uncertain",reason =str (reason or ""))

    def prepare_report (self ,contract_id :str ,*,grant :str ,steps :list ,
    outcome :str ,evidence :dict )->tuple [bool ,str ,str ]:
        entry =self .get (contract_id )
        if entry is None :
            return False ,"journal_missing",""
        state =str (entry .get ("state")or "")
        efp =str (entry .get ("evidence_fingerprint")or "")
        if state =="reported":
            return False ,"already_reported",efp 
        if state in {"reporting","uncertain"}and efp and entry .get ("evidence"):
            return True ,"reuse_evidence",efp 
        if state not in {"claimed","executing"}:
            return False ,"journal_state:"+state ,""
        if str (entry .get ("grant")or "")!=str (grant or ""):
            return False ,"grant_mismatch",""
        if str (entry .get ("steps_fingerprint")or "")!=fingerprint (steps or []):
            return False ,"steps_mismatch",""
        if (evidence or {}).get ("action_sequence")!=(steps or []):
            return False ,"evidence_steps_mismatch",""
        efp =fingerprint ({"contract_id":str (contract_id or ""),"grant":grant ,
        "outcome":outcome ,"evidence":evidence })
        ok =self ._update (contract_id ,allowed_states ={"claimed","executing"},
        state ="reporting",outcome =outcome ,evidence =dict (evidence or {}),
        evidence_fingerprint =efp ,reason ="")
        if not ok :
            return False ,"journal_state_changed",""
        return True ,"",efp 

    def report_payload (self ,contract_id :str )->dict [str ,Any ]|None :
        entry =self .get (contract_id )
        if not entry or not entry .get ("evidence_fingerprint"):
            return None 
        return {"grant":entry .get ("grant")or "","outcome":entry .get ("outcome")or "",
        "evidence":entry .get ("evidence")or {}}

    def finish_report (self ,contract_id :str ,status :str ,reason :str ="")->bool :
        state ="reported"if status in REPORTED_STATES else "uncertain"
        return self ._update (contract_id ,allowed_states ={"reporting","uncertain"},
        state =state ,reason =str (reason or ""))
