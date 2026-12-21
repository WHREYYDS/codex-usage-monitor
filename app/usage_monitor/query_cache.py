"""Revision-checked report caches and cancellable, shared snapshot reads."""
import copy
import functools
import inspect
import json
import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from .common import digest,timestamp
from .query_versions import initialize, UNKNOWN_DAY

LEDGER_TABLES=("usage","threads","turns","counter_snapshots","assignments","projects","project_changes","pricing_rules","response_witnesses","external_requests")
CACHE_VERSION = 30  # Recorded tier in daily keys, segments, candidate lists and quota groups.
TURN_TIMING_VERSION = '6'  # Peer-poll-adjusted numerators in turns and history fragments.
_reader = ContextVar('query_reader', default=None)


class QueryCancelled(Exception):
    """The HTTP reader has gone away."""


@contextmanager
def request_scope(disconnected):
    token = _reader.set(disconnected)
    try:
        yield
    finally:
        _reader.reset(token)


def check_cancelled():
    callback = _reader.get()
    if callback and callback():
        raise QueryCancelled()


@contextmanager
def interruptible(db):
    """Only install on a private read or temporary connection."""
    callback = _reader.get()
    if callback is None:
        yield
        return
    deadline = 0
    def progress():
        nonlocal deadline
        now = time.monotonic()
        if now < deadline:
            return 0
        deadline = now + .02
        return int(callback())
    db.set_progress_handler(progress, 4000)
    try:
        check_cancelled()
        yield
        check_cancelled()
    except sqlite3.OperationalError as exc:
        if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT:
            raise QueryCancelled() from exc
        raise
    finally:
        db.set_progress_handler(None, 0)


def cached(preset,dependencies=LEDGER_TABLES):
    def decorate(fn):
        signature=inspect.signature(fn)
        @functools.wraps(fn)
        def wrapped(self,*args,**kwargs):
            cache=getattr(self,"cache",None)
            if cache is None:
                if getattr(self.store.read_context,'connection',None) is not None:
                    return fn(self,*args,**kwargs)
                with self.store.read_snapshot(), interruptible(self.store.read_context.connection):
                    return fn(self,*args,**kwargs)
            bound=signature.bind(self,*args,**kwargs);bound.apply_defaults()
            params={k:v for k,v in bound.arguments.items() if k!="self"}
            if "filters" in params:
                filters={"pricing":"official",**(params["filters"] or {})}
                filters.setdefault('include_children',not bool(filters.get('thread_id')))
                for key in ("from","to"):
                    if key in filters:filters[key]=timestamp(filters[key])
                params["filters"]=filters
            zone=getattr(self,"timezone",None)
            if zone is not None:params["timezone"]=str(zone)
            if preset=='throughput' and params['scope']=='response':
                params['response_order_version']=2
            if preset=='dashboard_recent':params['turn_timing_version']=TURN_TIMING_VERSION
            if preset=='throughput' and params['scope'] in ('turn','latest'):
                params['turn_timing_version']=TURN_TIMING_VERSION
                # Cache only stable totals. Unclosed turns are resolved on read;
                # the completed timing fragment format is unchanged.
                params['turn_status_version']=3 if params['scope']=='latest' else 2
            deps=dependencies
            if preset in ('usage_summary','thread_detail','response_list','throughput'):
                deps=dependencies+('snapshots',)
            return cache.compute(preset,params,deps,lambda:fn(self,*args,**kwargs))
        return wrapped
    return decorate


class _Flight:
    def __init__(self):
        self.result = Future()
        self.waiters = 0
        self.closed = False


class QueryCache:
    def __init__(self,store,policy):
        self.store,self.policy=store,policy
        self.local=threading.local()
        self.lock=threading.Lock()
        self.flights={}
        self.clear_epoch=0
        initialize(store)

    def _revision(self,dependencies,db=None,preset=None,params=None):
        db = db or self.store.read_context.connection
        extra = []
        if 'response_witnesses' in dependencies:
            # Ledger reports depend on matched witnesses. Turn rates also
            # protect time from unposted requests that have both native hints.
            dependencies = tuple(d for d in dependencies if d != 'response_witnesses')
            filters = (params or {}).get('filters', {})
            bounds = []
            args = []
            if preset == 'usage_summary':
                dependencies = tuple(d for d in dependencies if d not in ('usage','snapshots'))
                for key,condition in [('from','(day+1)*86400>?'),('to','day*86400<?')]:
                    if filters.get(key) is not None:
                        bounds.append(condition)
                        args.append(filters[key])
                if bounds:
                    bounds.append(f'day!={UNKNOWN_DAY}')
                    dependencies = tuple(d for d in dependencies if d != 'counter_snapshots')
            latest = preset == 'throughput' and params.get('scope') == 'latest'
            # The small window asks for one chat's own model totals. Its
            # identity is read separately and the report uses no project labels.
            own_models = (preset=='usage_summary' and params.get('group_by')=='model'
                          and filters.get('thread_id') and not filters.get('include_children')
                          and 'project_id' not in filters and not filters.get('tier') and not bounds)
            if latest or own_models or (preset=='thread_detail' and not params['include_children']):
                tid = params['tid'] if preset=='thread_detail' else filters.get('thread_id')
                if own_models:
                    dependencies = ('pricing_rules','snapshots')
                    info=db.execute('SELECT provider,account_scope FROM threads WHERE id=?',(tid,)).fetchone()
                    baseline=db.execute('SELECT at,totals FROM counter_snapshots WHERE thread_id=?',(tid,)).fetchone()
                    extra.extend((tuple(info) if info else None,tuple(baseline) if baseline else None))
                else:
                    dependencies = tuple(d for d in dependencies if d not in
                                         ('usage','turns','tool_calls','model_activity','external_requests'))
                extra.append(db.execute('SELECT coalesce(sum(revision),0) FROM query_turns WHERE thread_id=?',
                                        (tid,)).fetchone()[0])
            else:
                where = ' WHERE '+' AND '.join(bounds) if bounds else ''
                extra.append(db.execute('SELECT coalesce(sum(revision),0) FROM query_days'+where,args).fetchone()[0])
                if preset=='dashboard_recent' or (preset=='throughput' and params.get('scope')=='turn'):
                    extra.append(db.execute('SELECT coalesce(sum(revision),0) FROM query_turns').fetchone()[0])
            if latest:
                state = db.execute('SELECT value FROM state WHERE key=?',
                                   ('thread_activity:'+(filters.get('thread_id') or ''),)).fetchone()
                extra.append(state[0] if state else None)
        if 'assignments' in dependencies:
            extra.append(db.execute('SELECT max(effective_from) FROM assignments WHERE effective_from<=?',
                                    (time.time(),)).fetchone()[0])
        query="SELECT name,revision FROM data_revisions WHERE name IN ("+','.join('?' for _ in dependencies)+") ORDER BY name"
        return digest([extra,[tuple(r) for r in db.execute(query,dependencies)]])

    def fragment_revision(self,*dependencies):
        return self._revision(dependencies)

    def _freshen(self,result):
        if isinstance(result,dict):
            if "collector" in result:result["collector"]=self.store.state("collector",{})
            if isinstance(result.get("usage"),dict) and "collector" in result["usage"]:
                result["usage"]["collector"]=self.store.state("collector",{})
        return result

    def compute(self,preset,params,dependencies,calculate):
        if getattr(self.local,"computing",False):return calculate()
        check_cancelled()
        key=digest({"version":CACHE_VERSION,"preset":preset,"params":params})
        with self.store.read_snapshot():
            revision=self._revision(dependencies,preset=preset,params=params)
            identity=(key,revision)
            with self.lock:
                flight=self.flights.get(identity)
                owner=flight is None or flight.closed
                if owner:
                    flight=self.flights[identity]=_Flight()
                else:
                    flight.waiters+=1
            if not owner:
                try:
                    while not flight.result.done():
                        check_cancelled()
                        try:
                            flight.result.result(timeout=.025)
                        except TimeoutError:
                            continue
                    check_cancelled()
                    return copy.deepcopy(flight.result.result())
                finally:
                    with self.lock:flight.waiters-=1

            reader=_reader.get()
            def abandoned():
                if not reader():return False
                with self.lock:
                    if not flight.waiters:flight.closed=True
                    return flight.closed

            self.local.computing=True
            try:
                with request_scope(abandoned if reader else None), interruptible(self.store.read_context.connection):
                    result=self._compute(key,revision,preset,params,dependencies,calculate)
                flight.result.set_result(result)
            except BaseException as exc:
                flight.result.set_exception(exc)
                raise
            finally:
                self.local.computing=False
                with self.lock:
                    if self.flights.get(identity) is flight:del self.flights[identity]
            check_cancelled()
            return result

    def _compute(self,key,revision,preset,params,dependencies,calculate):
        created=time.time()
        entry=self.store.one("SELECT payload,created_at FROM query_cache WHERE key=? AND revision=?",(key,revision))
        if entry:
            result=json.loads(entry["payload"]);created=entry["created_at"]
            with self.store.transaction() as db:
                db.execute("UPDATE query_cache SET last_used=?,hits=hits+1 WHERE key=? AND revision=?",(time.time(),key,revision))
            stored=True
        else:
            result=calculate()
            check_cancelled()
            stored=self._save(key,preset,params,revision,result,created,dependencies)
        result=self._freshen(result)
        result["_cache"]={"preset":preset,"hit":bool(entry),"stored":stored,
                          "computed_at":created,"source_revision":revision}
        return result

    def has_fragment(self,preset,params):
        """Check for a prior computation without fetching an obsolete payload."""
        key=digest([CACHE_VERSION,preset,params])
        return self.store.one('SELECT 1 FROM query_cache WHERE key=?',(key,)) is not None

    def fragment(self,preset,params,revision):
        key=digest([CACHE_VERSION,preset,params])
        row=self.store.one('SELECT payload FROM query_cache WHERE key=? AND revision=?',(key,revision))
        return json.loads(row['payload']) if row else None

    def save_fragment(self,preset,params,revision,result):
        # Fragment revisions are always checked by the caller's snapshot.
        check_cancelled()
        self._save(digest([CACHE_VERSION,preset,params]),preset,params,revision,result,time.time())

    def _save(self,key,preset,params,revision,result,created,dependencies=None):
        payload=json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':'))
        size=len(payload.encode());policy=self.policy.get()
        if size>policy.query_cache_max_entry_bytes:return False
        with self.store.transaction() as db:
            if dependencies is not None and self._revision(dependencies,db,preset,params)!=revision:
                return False
            db.execute("INSERT OR REPLACE INTO query_cache VALUES (?,?,?,?,?,?,?,?,0)",
                      (key,preset,json.dumps(params,sort_keys=True),revision,payload,size,created,time.time()))
            self._prune(db,policy)
        return True

    def _prune(self,db,policy):
        n,size=db.execute("SELECT count(*),COALESCE(sum(bytes),0) FROM query_cache").fetchone()
        while n>policy.query_cache_max_entries or size>policy.query_cache_max_bytes:
            row=db.execute("SELECT key,bytes FROM query_cache ORDER BY last_used,key LIMIT 1").fetchone()
            if not row:break
            db.execute("DELETE FROM query_cache WHERE key=?",(row["key"],));n-=1;size-=row["bytes"]

    def maintain(self):
        with self.store.transaction() as db:self._prune(db,self.policy.get())

    def status(self):
        return self.store.one("SELECT count(*) AS entries,COALESCE(sum(bytes),0) AS payload_bytes,COALESCE(sum(hits),0) AS hits FROM query_cache")

    def clear(self):
        with self.store.transaction() as db:
            count=db.execute("SELECT count(*) FROM query_cache").fetchone()[0]
            db.execute("DELETE FROM query_cache")
            self.clear_epoch+=1
        return {"derived_cache_entries_removed":count,"source_metadata_deleted":False}
