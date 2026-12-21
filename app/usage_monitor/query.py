import bisect
import collections
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from .common import FIELDS, digest, timestamp
from .billing import BILLING_JOINS, WITNESS_ON
from .aggregation import Accumulator,GroupSpool
from .query_cache import cached,check_cancelled
from .routing import comparison
from .pricing import CONTEXT_POLICY,estimate_kind
from .query_versions import UNKNOWN_DAY
from .tiers import TIER_KEYS,tier_key,tier_sql

BILLING_COLUMNS = f"""e.source_app AS application_source, COALESCE(e.provider,bt.provider) AS provider,
    bt.account_scope IS NOT NULL AND bt.account_scope!='{digest('local-unknown-account')[:24]}' AND e.request_key IS NULL AS has_session_account,
    f.mode AS funding_mode,json_extract(w.payload,'$.upstream') AS upstream,
    fc.confirmed_at AS included_confirmed_at,fc.source_basis AS included_source_basis"""
WITNESS_JOIN = " LEFT JOIN response_witnesses w ON "+WITNESS_ON+" "
DETAIL_COLUMNS = """u.*,w.payload AS transport_witness,"""+BILLING_COLUMNS+""",
            e.status AS external_status,e.response_status AS external_response_status,e.error_code AS external_error_code"""

DISPLAY_TITLE_LIMIT=120
CONTEXT_TITLE_CHARACTERS=DISPLAY_TITLE_LIMIT*4+1


def _tier_filter(filters):
    tier=filters.get("tier")
    if tier is not None and tier not in TIER_KEYS:
        raise ValueError("unsupported tier")
    return tier


def display_title(value,limit=DISPLAY_TITLE_LIMIT):
    """Bound UI labels without changing source titles or stored metadata."""
    if not value:return ''
    text=' '.join(str(value)[:limit*4].split())
    return text[:limit-1]+'…' if len(text)>limit or len(str(value))>limit*4 else text


class Queries:
    def __init__(self,store,pricing,timezone="Asia/Shanghai",cache=None):
        self.store,self.pricing,self.timezone=store,pricing,ZoneInfo(timezone)
        self.cache=cache

    def _threads(self,ids=None):
        # A dashboard page needs labels only for its own threads and ancestors.
        prefix=where=''
        params=[]
        if ids is not None:
            if not ids:return {}
            prefix="""WITH RECURSIVE family(id) AS (
                SELECT value FROM json_each(?) UNION
                SELECT t.parent_id FROM threads t JOIN family f ON f.id=t.id WHERE t.parent_id IS NOT NULL) """
            where=' WHERE id IN (SELECT id FROM family)'
            params.append(json.dumps(sorted(ids)))
        threads={}
        for row in self.store.rows(prefix+'''SELECT id,session_id,parent_id,forked_from_id,
                CASE WHEN title IS NULL THEN NULL ELSE COALESCE(substr(CAST(title AS BLOB),1,?),X'') END AS title,
                cwd,provider,account_scope,configured_model,
                source,created_at,updated_at,archived,desktop_project_id,official_project_id,metadata_source
                FROM threads'''+where,params+[CONTEXT_TITLE_CHARACTERS*4]):
            # UTF-8 needs at most four bytes per code point. The extra character
            # preserves display_title's ellipsis decision; BLOB substr keeps NUL.
            if row['title'] is not None:
                row['title']=row['title'].decode('utf-8',errors='ignore')[:CONTEXT_TITLE_CHARACTERS]
            threads[row['id']]=row
        return threads

    def context(self,*,scope=None,rollup=False):
        # Day fragments also serve project grouping, so rollups need historical
        # assignments even when the dashboard itself has no project filter.
        need_projects=rollup or scope is None or 'project_id' in scope
        if scope is None:
            threads=self._threads()
        else:
            tid=scope.get('thread_id')
            need_family=scope.get('include_children',False) if tid else scope.get('include_children') is False
            if need_projects or need_family:
                threads={r['id']:r for r in self.store.rows("SELECT id,parent_id,source FROM threads")}
            else:
                threads=self._threads({tid}) if tid else {}
        assignments=collections.defaultdict(list)
        if need_projects:
            for r in self.store.rows("SELECT * FROM assignments ORDER BY effective_from"):
                assignments[r["thread_id"]].append((r["effective_from"],r["project_id"]))
        def project(tid,at=None,visited=None):
            visited=set() if visited is None else visited
            while tid not in visited:
                visited.add(tid)
                options=assignments[tid]
                when=at if at is not None else time.time()
                index=bisect.bisect_right(options,when,key=lambda pair:pair[0])-1
                if index>=0:
                    return options[index][1]
                parent=threads.get(tid,{}).get("parent_id")
                if not parent:return None
                tid=parent
            return None
        return threads,assignments,project

    def descendants(self,tid,threads):
        result={tid}
        while True:
            found={t["id"] for t in threads.values() if t.get("parent_id") in result}
            if found<=result:
                return result
            result|=found

    def scope_ids(self,filters,threads):
        tid=filters.get('thread_id')
        if tid:
            if tid not in threads:raise KeyError('thread not found')
            return self.descendants(tid,threads) if filters.get('include_children',False) else {tid}
        if filters.get('include_children') is False:
            return {tid for tid in threads if not self.thread_identity(tid,threads)['is_subagent']}
        return None

    def thread_identity(self,tid,threads):
        """Expose explicit agent identity; a fork/session ID is not parentage."""
        thread=threads.get(tid,{"id":tid})
        source=thread.get("source")
        if isinstance(source,str):
            try:source=json.loads(source)
            except (ValueError,TypeError):source={}
        subagent=source.get("subagent") if isinstance(source,dict) else None
        external=source.get('external_app') if isinstance(source,dict) else None
        spawn=subagent.get("thread_spawn") if isinstance(subagent,dict) else None
        spawn=spawn if isinstance(spawn,dict) else {}
        parent=thread.get("parent_id")
        is_agent=not external and bool(parent or subagent is not None)
        nickname=spawn.get("agent_nickname")
        agent_path=spawn.get("agent_path")
        title=display_title(thread.get("title"))
        label=title or " · ".join(v for v in (nickname,agent_path) if v) or (
            ("外部任务 " if external else "子 Agent " if is_agent else "聊天 ")+str(tid)[:8])
        ancestors=[];seen={tid};cursor=parent
        while cursor and cursor not in seen:
            ancestors.append(cursor);seen.add(cursor)
            cursor=threads.get(cursor,{}).get("parent_id")
        return {"id":tid,"title":title or None,"display_name":display_title(label),"is_subagent":is_agent,
                "thread_kind":"external" if external else "subagent" if is_agent else "chat",
                "application_source":external or 'Codex',"parent_id":parent,
                "parent_title":display_title(threads.get(parent,{}).get("title") or parent) if parent else None,
                "root_id":ancestors[-1] if ancestors else tid,"ancestor_ids":ancestors,
                "agent_nickname":nickname,"agent_path":agent_path,
                "relationship_basis":"external_application" if external else "explicit_parent_id" if parent else "unlinked_subagent_source" if is_agent else "none"}

    def model_choices(self):
        result=self._model_choices()
        return {k:result[k] for k in ("models","requested_models","tiers")}

    @cached("model_choices",("usage","response_witnesses"))
    def _model_choices(self):
        # Only unconfigured rows need to consult transport evidence.
        pairs=self.store.rows("""SELECT DISTINCT coalesce(nullif(observed_model,''),configured_model) AS model,
            configured_model AS requested,service_tier FROM usage WHERE configured_model IS NOT NULL AND configured_model!=''
            UNION SELECT u.observed_model,json_extract(w.payload,'$.requested_model'),u.service_tier
            FROM usage u """+WITNESS_JOIN+" WHERE u.configured_model IS NULL OR u.configured_model=''")
        def names(key):
            return sorted({r[key] for r in pairs if isinstance(r[key],str) and r[key]})
        tiers={tier_key(r["service_tier"]) for r in pairs}
        return {"models":names("model"),"requested_models":names("requested"),
                "tiers":[tier for tier in TIER_KEYS if tier in tiers]}

    def _segments(self,context,pid,ids):
        """Disjoint accounting windows. An explicit NULL overrides ancestors."""
        threads,assignments,project=context
        candidates=ids if ids is not None else threads.keys() | assignments.keys()
        if ids is None and pid is None:
            candidates.update(r['thread_id'] for r in self.store.rows('SELECT DISTINCT thread_id FROM usage'))
        for i,tid in enumerate(candidates):
            if i%256==0:check_cancelled()
            boundaries=set()
            seen=set()
            cursor=tid
            while cursor and cursor not in seen:
                seen.add(cursor)
                boundaries.update(at for at,_ in assignments.get(cursor,()))
                cursor=threads.get(cursor,{}).get('parent_id')
            start=None
            active=pid is None
            for at in sorted(boundaries):
                matches=project(tid,at)==pid
                if matches==active:continue
                if active:yield (tid,start,at)
                start=at
                active=matches
            if active:yield (tid,start,None)

    def _selection(self,filters,context,table="usage"):
        threads,assignments,project=context
        where=[];params=[]
        ids=self.scope_ids(filters,threads)
        if ids is not None and "project_id" not in filters:
            if len(ids)==1:
                where.append("u.thread_id=?");params.extend(ids)
            else:
                where.append("u.thread_id IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(sorted(ids)))
        if "usage_id" in filters:
            if not filters["usage_id"]:raise ValueError("usage_id must not be empty")
            where.append("u.id=?");params.append(filters["usage_id"])
        if filters.get("_undated"):where.append("u.at IS NULL")
        if filters.get('turn_id'):where.append('u.turn_id=?');params.append(filters['turn_id'])
        start,end=timestamp(filters.get("from")),timestamp(filters.get("to"))
        if start is not None:
            where.append("u.at>=?");params.append(start)
        if end is not None:
            where.append("u.at<?");params.append(end)
        if start is not None and end is not None and end<=start:
            raise ValueError("to must be after from")
        if filters.get("model"):
            where.append("COALESCE(NULLIF(u.observed_model,''),u.configured_model)=?");params.append(filters["model"])
        tier=_tier_filter(filters)
        if tier is not None:
            where.append(tier_sql()+"=?");params.append(tier)
        source=table+" u"
        if "project_id" in filters:
            segments=list(self._segments(context,filters["project_id"],ids))
            # One SQL parameter even for thousands of chats. The windows
            # drive indexed lookups by thread. Undated rows use current ownership.
            source="""(SELECT json_extract(value,'$[0]') AS tid,
                       coalesce(json_extract(value,'$[1]'),-1e999) AS lo,
                       coalesce(json_extract(value,'$[2]'),1e999) AS hi
                       FROM json_each(?) LIMIT -1) seg CROSS JOIN """+table+" u ON u.thread_id=seg.tid"
            params.insert(0,json.dumps(segments))
            where.append("coalesce(u.at,?)>=seg.lo AND coalesce(u.at,?)<seg.hi")
            now=time.time()
            params.extend([now,now])
        return source,(" WHERE "+" AND ".join(where) if where else ""),params

    def select(self,filters=None,descending=False,grouped_by_turn=False,identity_only=False,*,context=None):
        filters=filters or {}
        context=context or self.context()
        threads,_,project=context
        source,where,params=self._selection(filters,context,"usage" if identity_only else "accounted_usage")
        order=" ORDER BY u.at DESC,u.id DESC" if descending else " ORDER BY u.at,u.id"
        if grouped_by_turn:order=" ORDER BY u.thread_id,u.turn_id,u.at,u.id"
        query=("SELECT u.thread_id,u.turn_id,u.at FROM "+source if identity_only else
               "SELECT "+DETAIL_COLUMNS+" FROM "+source+BILLING_JOINS)
        def iterate():
            for index,row in enumerate(self.store.iter_rows(query+where+order,params)):
                if index%256==0:check_cancelled()
                row["project_id"]=project(row["thread_id"],row["at"])
                yield row
        return iterate(),threads,project

    def baselines(self,thread_ids=None):
        result=[]
        for snap in self.store.rows("SELECT * FROM counter_snapshots"):
            check_cancelled()
            if thread_ids is not None and snap["thread_id"] not in thread_ids:
                continue
            total=json.loads(snap["totals"])
            row=self.store.one("SELECT "+",".join(f"COALESCE(SUM({k}),0) AS {k}" for k in FIELDS)+
                               " FROM usage WHERE thread_id=? AND at<=?",(snap["thread_id"],snap["at"]))
            delta={k:total[k]-row[k] if total.get(k) is not None else None for k in FIELDS}
            status="unattributed_history" if (delta.get("total_tokens") or 0)>0 else "none"
            if any(v is not None and v<0 for v in delta.values()):
                status="counter_below_observed_history"
            if status!="none":
                result.append({"thread_id":snap["thread_id"],"status":status,
                               "tokens":delta if status=="unattributed_history" else None,
                               "comparison_delta":delta,
                               "snapshot_at":snap["at"],"model":None,"date":None,"cost_usd":None})
        return result

    def _slices(self,filters,by_turn):
        """Use whole UTC days for invalidation, exact bounds for edge slices."""
        start,end=timestamp(filters.get("from")),timestamp(filters.get("to"))
        if start is not None and end is not None and end<=start:
            raise ValueError("to must be after from")
        if self.cache is None or filters.get("turn_id") or filters.get("thread_id") or filters.get("usage_id") or filters.get("_undated"):
            yield filters,None,None
            return
        shared=self.cache.fragment_revision("pricing_rules","assignments")
        # A dashboard can ask for hundreds of bounded pieces. Seek directly
        # to the UTC stamps touched by each one instead of walking all history.
        sql="SELECT day,revision FROM query_days"
        args=()
        if start is not None and end is not None:
            sql+=" WHERE day BETWEEN ? AND ?"
            args=(start//86400,end//86400)
        for row in self.store.rows(sql+" ORDER BY day",args):
            day=row["day"]
            bounds=dict(filters)
            if day==UNKNOWN_DAY:
                if start is not None or end is not None:continue
                bounds["_undated"]=True
            else:
                lo=day*86400
                hi=lo+86400
                if start is not None:lo=max(lo,start)
                if end is not None:hi=min(hi,end)
                if lo>=hi:continue
                bounds.update({"from":lo,"to":hi})
            # The fragment key names its dimensions so six-field pre-tier
            # subtotals cannot be used as seven-field subtotals.
            params=[str(self.timezone),"turn_tier" if by_turn else "tier",bounds]
            yield bounds,params,digest([shared,row["revision"]])

    def _subtotals(self,filters,context,by_turn,*,calculate=None):
        tier=filters.get('tier')
        for bounds,params,revision in self._slices(filters,by_turn):
            check_cancelled()
            if params is not None:
                saved=self.cache.fragment('usage_day',params,revision)
                if saved is None and tier is not None:
                    # An all-tier day already contains separate, individually
                    # priced subtotals. Only relax the tier, never another filter.
                    all_tiers=dict(bounds)
                    del all_tiers['tier']
                    saved=self.cache.fragment('usage_day',[*params[:-1],all_tiers],revision)
                if saved is not None:
                    for i,part in enumerate(saved):
                        if i%256==0:check_cancelled()
                        if tier is None or part[0][-1]==tier:yield part
                    continue
            if calculate is None:calculate=self.pricing.calculator(filters.get("pricing","official"))
            rows,_,_=self.select(bounds,context=context)
            # Keep aggregation bounded even when every response is a new turn.
            groups={}
            pending=[] if params is not None else None
            limit=self.store.limits.aggregate_groups_in_memory
            def flush():
                for key,(acc,requested,sources) in groups.items():
                    yield key,acc.data,sorted(requested),dict(sources)
                groups.clear()
            try:
                for row in rows:
                    day=datetime.fromtimestamp(row["at"],self.timezone).date().isoformat() if row["at"] is not None else None
                    turn=(row["turn_id"] or None) if by_turn else None
                    key=(day,row["observed_model"] or row["configured_model"],row["thread_id"],
                         row["project_id"],turn,row["id"] if by_turn and turn is None else None,
                         tier_key(row["service_tier"]))
                    if key not in groups:
                        if len(groups)>=limit:
                            batch=list(flush())
                            if pending is not None:
                                if len(pending)+len(batch)>self.cache.policy.get().query_cache_max_entry_bytes//1024:
                                    pending=None
                                else:pending.extend(batch)
                            yield from batch
                        groups[key]=(Accumulator(),set(),collections.Counter())
                    acc,requested,sources=groups[key]
                    model=row.get("configured_model")
                    if not model and row.get("transport_witness"):
                        model=json.loads(row["transport_witness"]).get("requested_model")
                    if model:requested.add(model)
                    if row.get("application_source"):sources[row["application_source"]]+=1
                    acc.add(row,calculate(row))
                batch=list(flush())
                yield from batch
                if pending is not None:
                    pending.extend(batch)
                    self.cache.save_fragment('usage_day',params,revision,pending)
            finally:rows.close()

    @cached("usage_summary",("usage","threads","counter_snapshots","assignments","pricing_rules","response_witnesses","external_requests"))
    def summary(self,filters=None,group_by=None,group_limit=100,group_offset=0):
        filters=filters or {}
        _tier_filter(filters)  # Empty ledgers may have no slices to select.
        if group_by and group_by not in ("day","model","thread","project","turn","tier","model_tier"):
            raise ValueError("unsupported group_by")
        context=self.context()
        threads,_,project=context
        pricing=filters.get("pricing","official")
        estimate_kind(pricing)
        aggregate=Accumulator()
        requested_models=set()
        external_sources=collections.Counter()
        spool=GroupSpool(self.store.limits.aggregate_groups_in_memory) if group_by else None
        try:
            for key,subtotal,requested,sources in self._subtotals(filters,context,group_by=='turn'):
                aggregate.merge(subtotal)
                requested_models.update(requested)
                external_sources.update(sources)
                if spool:
                    day,model,tid,pid,turn,anonymous,tier=key
                    group={"day":day,"model":model,"thread":tid,"project":pid,
                           "turn":[turn,tid,anonymous],"tier":tier,"model_tier":[model,tier]}[group_by]
                    spool.merge(group,subtotal)
            result=aggregate.result(pricing)
            result['requested_models']=sorted(requested_models)
            result['external_sources']=dict(external_sources)
            if spool:
                result["groups"],result["groups_total"]=spool.page(group_limit,group_offset,pricing)
                result.update(group_limit=group_limit,group_offset=group_offset)
                if group_by=="turn":
                    for item in result["groups"]:
                        turn,tid,anonymous=item["key"]
                        item.update(key=turn,thread_id=tid,turn_id=turn,usage_id=anonymous)
                if group_by=="thread":
                    for item in result["groups"]:
                        item["thread"]=self.thread_identity(item["key"],threads)
                    result["group_usage_scope"]="own_responses_only; descendant rows are separate"
        finally:
            if spool:spool.close()
        result.update(pricing_policy="official",coverage={
            "scope":"locally_observed_responses","cloud":"unverified","configured_model_is_not_service_routing":True},
            collector=self.store.state("collector",{}))
        scoped=self.scope_ids(filters,threads)
        if "project_id" in filters:
            project_threads={tid for tid in threads if project(tid)==filters["project_id"]}
            scoped=project_threads if scoped is None else scoped & project_threads
        result["historical_baselines"]=self.baselines(scoped) if not any(filters.get(k) not in (None,"") for k in ("from","to","model","tier","turn_id","usage_id")) else []
        result["historical_baselines_included_in_totals"]=False
        return result

    @cached("thread_list",("usage","threads","assignments"))
    def thread_list(self,limit=100,offset=0,project_id=None,include_children=True):
        context=self.context()
        threads,_,project=context
        visible=threads if include_children else self.scope_ids({'include_children':False},threads)
        candidates=sorted((tid for tid in threads if tid in visible),key=lambda tid:threads[tid].get("updated_at") or 0,reverse=True)
        if project_id is None:
            page=candidates[offset:offset+limit]
            counts={r["thread_id"]:r for r in self.store.rows("""SELECT thread_id,count(*) AS response_count,
                SUM(total_tokens) AS recorded_tokens FROM usage WHERE thread_id IN (SELECT value FROM json_each(?))
                GROUP BY thread_id""",(json.dumps(page),))}
        else:
            counts=None
            if self.cache:
                revision=self.cache.fragment_revision("usage","threads","assignments")
                counts=self.cache.fragment("project_counts",project_id,revision)
            if counts is None:
                source,where,params=self._selection({'project_id':project_id},context)
                counts={r["thread_id"]:r for r in self.store.rows("""SELECT thread_id,count(*) AS response_count,
                    coalesce(SUM(total_tokens),0) AS recorded_tokens FROM """+source+where+" GROUP BY thread_id",params)}
                if self.cache:self.cache.save_fragment("project_counts",project_id,revision,counts)
            candidates=[tid for tid in candidates if tid in counts or project(tid)==project_id]
            page=candidates[offset:offset+limit]
        items=[]
        for tid in page:
            t=threads[tid]
            pid=project(tid)
            items.append({**t,**self.thread_identity(t["id"],threads),"accounting_project_id":pid,
                          "scope_project_id":project_id,
                          "scope_membership":"all_projects" if project_id is None else "current_project" if pid==project_id else "historical_project_records",
                          **counts.get(t["id"],{"response_count":0,"recorded_tokens":0})})
        return {"items":items,"total":len(candidates),"limit":limit,"offset":offset,
                "scope_project_id":project_id,"counts_scope":"own_responses_in_selected_project" if project_id is not None else "own_responses_all_projects"}

    def thread_summary(self,tid):
        # Small window only needs identity and own usage, not titles, children or turns.
        with self.store.read_snapshot():
            thread=self.store.one("SELECT id,session_id,configured_model,metadata_source FROM threads WHERE id=?",(tid,))
            if not thread:raise KeyError("thread not found")
            # A desktop title can describe a remote thread. Check this host's
            # cursor index even if an older import left metadata_source=state_db.
            thread["has_local_rollout"]=bool(self.store.one("""SELECT 1 FROM sources
                WHERE available=1 AND json_extract(state,'$.root.id')=? LIMIT 1""",(tid,)))
            return {"thread":thread,"usage":self.summary({"thread_id":tid,"include_children":False},"model")}

    @cached("thread_detail")
    def thread_detail(self,tid,include_children=False,pricing="official"):
        threads,assignments,project=self.context()
        if tid not in threads:
            raise KeyError("thread not found")
        return {"thread":{**threads[tid],**self.thread_identity(tid,threads),"accounting_project_id":project(tid)},
                "assignments":[{"effective_from":a,"project_id":p} for a,p in assignments[tid]],
                "children":[t["id"] for t in threads.values() if t["parent_id"]==tid],
                "usage":self.summary({"thread_id":tid,"include_children":include_children,"pricing":pricing},'model'),
                "turns":self.store.rows("SELECT * FROM turns WHERE thread_id=? ORDER BY started_at DESC LIMIT 100",(tid,))}

    @cached("response_list")
    def responses(self,filters=None,limit=100,offset=0):
        filters=filters or {}
        context=self.context()
        source,where,params=self._selection(filters,context)
        total=self.store.one("SELECT count(*) AS n FROM "+source+where,params)["n"]
        page="SELECT u.id FROM "+source+where+" ORDER BY u.at DESC,u.id DESC LIMIT ? OFFSET ?"
        query=("SELECT "+DETAIL_COLUMNS+" FROM ("+page+") p CROSS JOIN accounted_usage u ON u.id=p.id "+
               BILLING_JOINS+" ORDER BY u.at DESC,u.id DESC")
        rows=self.store.rows(query,params+[limit,offset])
        keys=['model_reroute:'+str(r['thread_id'])+':'+str(r['turn_id']) for r in rows]
        turn_notices={r['key']:json.loads(r['value']) for r in self.store.rows(
            'SELECT key,value FROM state WHERE key IN (SELECT value FROM json_each(?))',(json.dumps(keys),))}
        calc=self.pricing.calculator(filters.get("pricing","official"))
        items=[]
        for row in rows:
            row["project_id"]=context[2](row["thread_id"],row["at"])
            items.append({**row,"cost":calc(row),'model_comparison':comparison(row,turn_notices)})
        return {"items":items,"total":total,"limit":limit,"offset":offset}

    @cached("project_list",("projects","project_changes"))
    def projects(self):
        result={"items":self.store.rows("SELECT * FROM projects ORDER BY name"),
                "pending_changes":self.store.rows("SELECT * FROM project_changes WHERE resolved_at IS NULL ORDER BY observed_at")}
        for project in result["items"]:project["roots"]=json.loads(project["roots"])
        return result

    @cached("price_rules",("pricing_rules",))
    def price_rules(self):
        return {"items":self.pricing.rules(),"long_context_policy":getattr(self.pricing,"context_policy",CONTEXT_POLICY)}

    @cached("account_history",("snapshots",))
    def account_history(self,start=None,end=None,limit=100,offset=0):
        rows=self.store.rows("SELECT payload FROM snapshots WHERE kind='account' AND at>=? AND at<? ORDER BY at DESC LIMIT ? OFFSET ?",
                            (start if start is not None else 0,end if end is not None else 1e20,limit,offset))
        return {"items":list(self.store.account_payloads(rows)),"limit":limit,"offset":offset}
