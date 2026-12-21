"""Persistent-data retention is separate from process-memory cache limits."""
import json
import os
import pathlib
import threading
from dataclasses import asdict,dataclass


@dataclass(frozen=True)
class StoragePolicy:
    speed_detail_days: int = 7
    query_cache_max_entries: int = 256
    query_cache_max_bytes: int = 32*1024*1024
    query_cache_max_entry_bytes: int = 2*1024*1024
    maintenance_interval_seconds: int = 60

    @classmethod
    def parse(cls,value):
        if not isinstance(value,dict):raise ValueError("storage policy must be an object")
        ranges={"speed_detail_days":(1,365),"query_cache_max_entries":(1,10000),
                "query_cache_max_bytes":(1024,1024*1024*1024),
                "query_cache_max_entry_bytes":(1024,64*1024*1024),
                "maintenance_interval_seconds":(1,3600)}
        if set(value)-ranges.keys():raise ValueError("unknown storage policy field")
        for k,v in value.items():
            if isinstance(v,bool) or not isinstance(v,int) or not ranges[k][0]<=v<=ranges[k][1]:
                raise ValueError("invalid storage policy field: "+k)
        result=cls(**value)
        if result.query_cache_max_entry_bytes>result.query_cache_max_bytes:
            raise ValueError("cache entry limit exceeds total cache limit")
        return result


class PolicyFile:
    def __init__(self,path):
        self.path=pathlib.Path(path);self.lock=threading.RLock()
        self.value=StoragePolicy.parse(json.loads(self.path.read_text())) if self.path.exists() else StoragePolicy()
        if not self.path.exists():self._save(self.value)

    def _save(self,value):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temp=self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(asdict(value),indent=2)+'\n');os.replace(temp,self.path)

    def get(self):
        with self.lock:return self.value

    def update(self,patch):
        if not isinstance(patch,dict):raise ValueError("storage policy patch must be an object")
        with self.lock:
            value=StoragePolicy.parse({**asdict(self.value),**patch})
            self._save(value);self.value=value
            return asdict(value)
