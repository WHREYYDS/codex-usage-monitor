"""Desktop service: only the local rollout collector is started."""
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from . import __version__
from .dashboard import Dashboard
from .collector import Collector
from .pricing import Pricing
from .query import Queries
from .store import Store
from .limits import ResourceLimits
from .storage_policy import PolicyFile
from .query_cache import QueryCache
from .activity import Activity
from .throughput import Throughput
from .routing import ModelRouting
from .reconciliation import Reconciliation
class LocalLedger:
    def __init__(self, data, source):
        self.limits=ResourceLimits()
        self.store=Store(data/"usage.sqlite", self.limits)
        self.storage_policy=PolicyFile(data/"storage-policy.json")
        self.cache=QueryCache(self.store,self.storage_policy)
        self.pricing=Pricing(self.store)
        self.query=Queries(self.store,self.pricing,"Asia/Shanghai",self.cache)
        self.throughput=Throughput(self.store,self.query,self.cache)
        self.dashboard=Dashboard(self.store,self.query,self.throughput)
        self.routing=ModelRouting(self.store,self.query,self.cache)
        self.reconciliation=Reconciliation(self.store)
        self.activity=Activity(self.store)
        self.collector=Collector(self.store,source)
    def start(self):
        self.collector.use_fallback()
        self.collector.start()
    def dashboard_status(self):
        return dict(collector=dict(self.collector.status),metadata={"at":None,"error":None},
                    diagnostics={"warnings":self.store.one("SELECT count(*) n FROM issues WHERE code!='source_replayed'")["n"]})
    def health(self):
        return {**self.dashboard_status(),"version":__version__}
    def compact(self):
        day=datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=0,minute=0,second=0,microsecond=0)
        with self.store.read_snapshot():
            counts=self.store.one("SELECT count(*) AS responses,coalesce(sum(total_tokens),0) AS tokens FROM usage WHERE at>=? AND at<?",(day.timestamp(),(day+timedelta(days=1)).timestamp()))
            record=self.store.state("log_quota",{}) or {}
        data=record.get("data") or {}
        def used(key):
            window=data.get(key) or {}
            x=window.get("used_percent") if isinstance(window,dict) else None
            return x if type(x) in (int,float) and 0<=x<=100 else None
        return {"tokens":counts["tokens"], "responses":counts["responses"],"quota_observed_at":record.get("at"),
                "primary_used_pct":used("primary"),"secondary_used_pct":used("secondary")}
    def close(self):
        self.collector.close()
        self.dashboard.close()
        self.store.close()
