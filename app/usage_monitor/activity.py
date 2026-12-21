"""Event-driven wakeups without retaining Codex thread subscriptions."""
import ctypes
import os
import pathlib
import select
import struct
import sqlite3
import threading
import time
from .rollouts import is_rollout


class Activity:
    def __init__(self,store,grace_seconds=20):
        self.store=store;self.grace_seconds=grace_seconds
        self.condition=threading.Condition();self.generation=0
        self.until=0;self.last_reason=None;self.streams=set();self.callbacks=[]

    def activate(self,reason):
        with self.condition:
            self.until=max(self.until,time.monotonic()+self.grace_seconds);self.last_reason=reason
        self.notify()
        for callback in list(self.callbacks):callback()

    def notify(self):
        with self.condition:self.generation+=1;self.condition.notify_all()

    def active(self):
        with self.condition:return bool(self.streams) or time.monotonic()<self.until

    def set_stream(self,thread_id,active):
        with self.condition:
            before=thread_id in self.streams
            if active:self.streams.add(thread_id)
            else:self.streams.discard(thread_id)
        if before!=active:
            if active:self.activate("active_task_stream")
            else:self.notify()

    def thread_state(self,tid):
        value=self.store.state("thread_activity:"+tid)
        if value is None:
            row=self.store.one("SELECT id,status,started_at,completed_at FROM turns WHERE thread_id=? ORDER BY COALESCE(started_at,completed_at,0) DESC,id DESC LIMIT 1",(tid,))
            value={"turn_id":row["id"],"status":row["status"],"at":row["completed_at"] or row["started_at"]} if row else {"turn_id":None,"status":"unknown","at":None}
        return {**value,"active":value["status"]=="active", "signature":(value["turn_id"],value["status"],value["at"])}

    def ledger_revision(self,tid,turn_id):
        if not turn_id:return 0
        try:
            row=self.store.one("SELECT revision FROM query_turns WHERE thread_id=? AND turn_id=?",(tid,turn_id))
        except sqlite3.OperationalError as exc:
            # A standalone activity reader can precede QueryCache initialization.
            if "no such table: query_turns" not in str(exc):raise
            return 0
        return row["revision"] if row else 0

    def wait(self,generation,stop,timeout=None):
        with self.condition:
            self.condition.wait_for(lambda:self.generation!=generation or stop.is_set(),timeout)

    def status(self):
        with self.condition:
            return {"mode":"active" if self.active() else "idle","last_wake_reason":self.last_reason,
                    "active_task_streams":len(self.streams),"grace_seconds":self.grace_seconds}


