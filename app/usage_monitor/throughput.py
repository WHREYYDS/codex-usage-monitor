"""Historical ledger throughput, distinct from observed visible-text speed."""
import collections
from contextlib import closing,nullcontext
import itertools
import json
import sqlite3
import tempfile
from .common import FIELDS
from .query_cache import cached,LEDGER_TABLES,check_cancelled,interruptible,TURN_TIMING_VERSION
from .aggregation import Accumulator
from .query import BILLING_COLUMNS,BILLING_JOINS
from .pricing import estimate_kind
from .routing import comparison
from .tiers import TIER_KEYS,tier_key
from .wait_timing import adjust_turn,wait_evidence

METRICS=('output_tokens','reasoning_output_tokens','total_tokens')
TURN_BATCH=64
# Bound the extra work for dense model/tier selections. This is a probe size,
# never a result limit. A JSON parameter avoids SQLite's host variable limit.
MATCH_ID_LIMIT=4096
MATCH_ID_WHERE=' WHERE u.id IN (SELECT value FROM json_each(?))'


def token_totals():
    return {**{key:0 for key in FIELDS},'unknown_fields':[]}


def add_tokens(total,row):
    for key in FIELDS:
        value=row[key]
        if value is None:
            if key not in total['unknown_fields']:total['unknown_fields'].append(key)
        else:total[key]+=value


def rates(tokens,duration,available):
    return {key:round(tokens[key]/duration,4) if available and key not in tokens['unknown_fields'] else None
            for key in METRICS}


def add_measured(weighted,row):
    """Accumulate the same per-metric numerator and duration as the displayed rate."""
    numerator=row.get('speed_tokens',row['tokens'])
    for key in METRICS:
        if row['tokens_per_second'][key] is None:continue
        metric=weighted[key]
        metric['tokens']+=numerator[key]
        metric['duration_seconds']+=row.get('effective_duration_seconds',row['duration_seconds'])
        metric['wall_duration_seconds']+=row['duration_seconds']
        metric['excluded_wait_seconds']+=row.get('excluded_wait_seconds',0)
        metric['measured_units']+=1


def _finish_rates(weighted):
    for value in weighted.values():
        value['tokens_per_second']=round(value['tokens']/value['duration_seconds'],4) if value['duration_seconds'] else None


class Throughput:
    def __init__(self,store,queries,cache=None):
        self.store,self.queries,self.cache=store,queries,cache
        self.timezone=queries.timezone
        self.is_historical=None  # Optional (thread_id, turn_id, started_at) -> bool.

    def _missing_end(self,tid,turn,started_at):
        # A newer start in this chat is evidence even outside the report window.
        if started_at is not None and self.store.one(
                "SELECT 1 FROM turns WHERE thread_id=? AND started_at>? LIMIT 1",(tid,started_at)):
            return True
        return self.is_historical is not None and self.is_historical(tid,turn,started_at)

    @staticmethod
    def _without_end(item):
        result=dict(item,turn_status='missing_end',timing_status='missing_end',in_progress=False,
                    completed_at=None,duration_seconds=None,effective_duration_seconds=None,
                    excluded_wait_seconds=0.0,time_basis=None,
                    tokens_per_second={k:None for k in METRICS},wall_tokens_per_second={k:None for k in METRICS})
        result.pop('speed_tokens',None)
        result.pop('wait_adjustment',None)
        return result

    def _refresh_open(self,result):
        # Only the open turns can age out or receive fresh observer evidence
        # without a ledger write. Keep cached/shared results immutable.
        items=result['items']
        if result['scope']=='latest':
            if not items or not items[0]['in_progress']:return result
            item=items[0]
            if self._missing_end(item['thread_id'],item['turn_id'],item['started_at']):
                return dict(result,items=[self._without_end(item)])
            if item['timing_status']!='in_progress':return result
            weighted={k:dict(v) for k,v in result['overall']['weighted'].items()}
            add_measured(weighted,item)
            _finish_rates(weighted)
            return dict(result,overall=dict(result['overall'],weighted=weighted,includes_current_turn=True))

        result=dict(result)
        open_turns=result.pop('_open_turns',None)
        if open_turns is None:
            open_turns=[(r['thread_id'],r['turn_id'],r['started_at'],r['timing_status'])
                        for r in items if r['turn_status']=='active']
        missing=set()
        counts=collections.Counter(result.get('summary',{}).get('timing_counts',{}))
        for tid,turn,start,status in open_turns:
            check_cancelled()
            if self._missing_end(tid,turn,start):
                missing.add((tid,turn))
                counts[status]-=1
                counts['missing_end']+=1
        if missing:
            result['items']=[self._without_end(r) if (r['thread_id'],r['turn_id']) in missing else r for r in items]
            if 'summary' in result:
                result['summary']=dict(result['summary'],timing_counts=dict(+counts))
        return result

    def _latest(self,filters):
        tid=filters.get('thread_id')
        if not tid:raise ValueError('latest scope requires thread_id')
        if (filters.get('tier') is not None or filters.get('include_children') or
                any(filters.get(key) not in (None,'') for key in ('model','from','to','project_id','turn_id','usage_id'))):
            raise ValueError('latest scope uses only this chat and its complete latest turn')
        threads,_,_=self.queries.context()
        if tid not in threads:raise KeyError('thread not found')
        activity=self.store.state('thread_activity:'+tid,{})
        # A terminal time is not a start. Prefer the collector's winner for
        # tied starts, and use terminal order only if no start was recorded.
        turn=self.store.one('''SELECT * FROM turns WHERE thread_id=?
            ORDER BY started_at DESC, CASE WHEN started_at IS NULL THEN completed_at END DESC,
                     (id IS ?) DESC,id DESC LIMIT 1''',
            (tid,activity.get('turn_id')))
        if not turn:
            latest=self.store.one('SELECT turn_id FROM usage WHERE thread_id=? ORDER BY at DESC,id DESC LIMIT 1',(tid,))
            if latest and latest['turn_id']:turn={'id':latest['turn_id'],'started_at':None,'completed_at':None,'status':None}
        revision=0
        if turn and (self.cache or self.store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_turns'")):
            stamp=self.store.one("SELECT revision FROM query_turns WHERE thread_id=? AND turn_id=?",(tid,turn['id']))
            if stamp:revision=stamp['revision']
        if not turn:
            return {'scope':'latest','items':[],'total':0,'limit':1,'offset':0,
                    'overall':{'latest_turn_id':None,'ledger_revision':0,'includes_current_turn':False,'weighted':{}}}
        overall={key:{'tokens':0,'duration_seconds':0.0,'wall_duration_seconds':0.0,'excluded_wait_seconds':0.0,'measured_units':0} for key in METRICS}
        current={'thread_id':tid,'include_children':False,'turn_id':turn['id']}
        item=next(self._turn_records(current),None)
        for row in self._history(tid,turn['id']):
            if row['timing_status']=='measured':add_measured(overall,row)
        if item is None:
            item={'scope':'turn','id':turn['id'],'thread_id':tid,'turn_id':turn['id'],
                'thread':self.queries.thread_identity(tid,threads),'at':None,'models':[],'tiers':[],'tier_segments':[],'tokens':token_totals(),
                'response_count':0,'full_response_count':0,'turn_status':turn['status'],
                'started_at':turn['started_at'],'completed_at':turn['completed_at'],
                'duration_seconds':None,'timing_status':'waiting_for_usage','time_basis':None,
                'tokens_per_second':{key:None for key in METRICS}}
        item['in_progress']=item['turn_status']=='active'
        item['as_of']=item['at'] if item['in_progress'] else item['completed_at'] or item['at']
        if item['timing_status']=='unfinished_turn':
            duration=item['duration_seconds']
            item.update(timing_status='in_progress' if duration else 'missing_turn_bounds',
                        tokens_per_second=rates(item['tokens'],duration,duration is not None))
        adjust_turn(self.store,item,item['timing_status'] in ('measured','in_progress'),
                    None if item['response_count'] else {})
        # Live progress is added after cache lookup, once its status is known.
        if item['timing_status']=='measured':add_measured(overall,item)
        _finish_rates(overall)
        return {'scope':'latest','items':[item],'total':1,'limit':1,'offset':0,
            'overall':{'weighted':overall,'includes_current_turn':False,
                'latest_turn_id':turn['id'],'ledger_revision':revision,
                'basis':'measured_turns_plus_current_observed_interval_minus_union_of_exclusions','scope':'this_chat_own_records'},
            'measurement':{'kind':'observed_ledger_throughput','confirmed_tool_wait_excluded':True,'unidentified_wait_retained':True,
                'ledger_request_gaps_excluded':True,'request_gaps_may_include_retries':True,
                'peer_poll_requests_excluded':True,'numerator':'speed_tokens_when_present_else_tokens',
                'interrupted_tail_basis':'estimated_after_last_accounted_usage_and_model_activity',
                'reply_wait_basis':'estimated_quiet_tail_before_matched_reply',
                'active_denominator':'task_start_to_last_usage_observation_minus_union_of_exclusions','measures_server_generation':False},
            'collector':self.store.state('collector',{})}

    def _history(self,tid,current):
        """Cache timing only. Current turn pricing and progress are read separately."""
        join="LEFT JOIN query_turns v ON v.thread_id=t.thread_id AND v.turn_id=t.id" if self.cache else ""
        stamp="coalesce(v.revision,0)" if self.cache else "0"
        rows=self.store.iter_rows(f"""SELECT t.id,{stamp} AS revision FROM turns t {join}
            WHERE t.thread_id=? AND t.id!=? AND t.status IS NOT 'active'
            AND t.completed_at>t.started_at ORDER BY t.id""",(tid,current))
        block=0
        try:
            while batch:=list(itertools.islice(rows,TURN_BATCH)):
                check_cancelled()
                params=[tid,block]
                block+=1
                prior=(self.cache.fragment('completed_timing',params,TURN_TIMING_VERSION) if self.cache else None) or {}
                pending=[(tid,r['id'],None) for r in batch if prior.get(r['id'],[None])[0]!=r['revision']]
                rebuilt={item['turn_id']:item for item in self._turns({},pending,timing_only=True)} if pending else {}
                saved={}
                for r in batch:
                    key=r['id']
                    if prior.get(key,[None])[0]==r['revision']:
                        item=prior[key][1]
                    else:
                        row=rebuilt.get(key)
                        item=({k:row[k] for k in ('tokens','tokens_per_second','timing_status','duration_seconds',
                                                  'effective_duration_seconds','excluded_wait_seconds')} if row else None)
                        if row and 'speed_tokens' in row:item['speed_tokens']=row['speed_tokens']
                    saved[key]=[r['revision'],item]
                    if item:yield item
                if self.cache and prior!=saved:
                    self.cache.save_fragment('completed_timing',params,TURN_TIMING_VERSION,saved)
        finally:rows.close()

    def _responses(self,filters):
        rows,threads,_=self.queries.select(filters,descending=True)
        try:
            for row in rows:
                tokens=token_totals();add_tokens(tokens,row)
                witness=json.loads(row['transport_witness']) if row.get('transport_witness') else {}
                duration=witness.get('duration_seconds')
                measured=not row.get('user_assumed_zero') and witness.get('status')=='completed' and not witness.get('conflict') and isinstance(duration,(int,float)) and duration>0
                yield {'scope':'response','id':row['id'],'response_id':row['response_id'],
                    'thread_id':row['thread_id'],'turn_id':row['turn_id'],
                    'thread':self.queries.thread_identity(row['thread_id'],threads),
                    'at':row['at'],'models':[row['observed_model'] or row['configured_model']],
                    'tiers':[tier_key(row['service_tier'])],
                    'tokens':tokens,'response_count':1,'full_response_count':1,
                    'started_at':witness.get('started_at'),'completed_at':witness.get('completed_at'),'duration_seconds':duration if measured else None,
                    'timing_status':'measured' if measured else 'missing_response_bounds','time_basis':witness.get('time_basis') if measured else None,
                    'tokens_per_second':rates(tokens,duration,measured),
                    'source_path':row['source_path'],'source_ordinal':row['source_ordinal']}
        finally:rows.close()

    def _turns(self,filters,keys=None,timing_only=False,*,context=None,details=None,matched_ids=None,routing=False):
        records=self._turn_records(filters,keys,timing_only,context=context,details=details,matched_ids=matched_ids,routing=routing)
        try:
            while batch:=list(itertools.islice(records,TURN_BATCH)):
                check_cancelled()
                if routing and self.cache:
                    self._adjust_recent(batch)
                else:
                    self._adjust(batch)
                yield from batch
        finally:records.close()

    def _adjust(self,batch):
        evidence=wait_evidence(self.store,batch)
        for item in batch:
            adjust_turn(self.store,item,item['timing_status']=='measured',
                evidence.get((item['thread_id'],item['turn_id']),{}))

    def _adjust_recent(self,batch):
        """Prices and labels can change without altering completed-turn timing."""
        keys=[(r['thread_id'],r['turn_id']) for r in batch
              if r['turn_id'] and r['timing_status']=='measured']
        if not keys:
            self._adjust(batch)
            return
        stamps=self.store.rows("""SELECT v.thread_id,v.turn_id,v.revision FROM json_each(?) s
            JOIN query_turns v ON v.thread_id=json_extract(s.value,'$[0]')
                AND v.turn_id=json_extract(s.value,'$[1]')""",(json.dumps(keys),))
        revisions={(r['thread_id'],r['turn_id']):r['revision'] for r in stamps}
        params=['dashboard',keys]
        prior=self.cache.fragment('completed_timing',params,TURN_TIMING_VERSION) or {}
        pending=[]
        keep={}
        for item in batch:
            if item['turn_id'] and item['timing_status']=='measured':
                key=(item['thread_id'],item['turn_id'])
                encoded=json.dumps(key)
                stamp=revisions.get(key,0)
                keep[encoded]=(stamp,item)
                if encoded in prior and prior[encoded][0]==stamp:
                    item.update(prior[encoded][1])
                    continue
            pending.append(item)
        if pending:
            self._adjust(pending)
            fields=('tokens_per_second','wall_tokens_per_second','speed_tokens','timing_status',
                    'effective_duration_seconds','excluded_wait_seconds','wait_adjustment')
            saved={key:[stamp,{k:row[k] for k in fields if k in row}] for key,(stamp,row) in keep.items()}
            if saved!=prior:self.cache.save_fragment('completed_timing',params,TURN_TIMING_VERSION,saved)

    def _with_omissions(self,tid,turn,records):
        """Interleave omitted IDs so a filtered A → B → A cannot collapse into A."""
        current=next(records,None)
        # Replaces the partial turn count query. The full stream carries only
        # identity and time, and only selected records need prices or counters.
        for index,row in enumerate(self.store.iter_rows(
                'SELECT id,at FROM usage WHERE thread_id=? AND turn_id=? ORDER BY at,id',(tid,turn))):
            if index%256==0:check_cancelled()
            if current is not None and current['id']==row['id']:
                yield row['at'],current
                current=next(records,None)
            else:
                yield row['at'],None

    def _turn_records(self,filters,keys=None,timing_only=False,*,context=None,details=None,matched_ids=None,routing=False):
        # The projection changes, never the scope. History batches have explicit
        # keys and no filters, so they need no global thread metadata.
        if matched_ids is not None:
            source,where,params='accounted_usage u',MATCH_ID_WHERE,[matched_ids]
        elif timing_only and not filters:
            source,where,params='accounted_usage u','',[]
        else:
            context=context or self.queries.context()
            source,where,params=self.queries._selection(filters,context,"accounted_usage")
        if timing_only:
            columns='u.thread_id,u.turn_id,u.at,u.id,u.user_assumed_zero,'+','.join('u.'+k for k in FIELDS)
            joins=''
        else:
            threads=context[0]
            columns='u.*,'+BILLING_COLUMNS
            if routing:columns+=',w.payload AS transport_witness'
            joins=BILLING_JOINS
        selected=''
        if keys is not None:
            if not keys:return
            selected='WITH selected(thread_id,turn_id,anonymous) AS (VALUES '+','.join('(?,?,?)' for _ in keys)+') '
            params=[value for key in keys for value in key]+params
            source+=' JOIN selected s ON s.thread_id=u.thread_id AND s.turn_id IS u.turn_id AND (s.anonymous IS NULL OR s.anonymous=u.id)'
        rows=self.store.iter_rows(selected+'SELECT '+columns+""",t.started_at,t.completed_at,t.status AS turn_status
            FROM """+source+' '+joins+' LEFT JOIN turns t ON u.thread_id=t.thread_id AND u.turn_id=t.id'+where+
            ' ORDER BY u.thread_id,u.turn_id,u.at,u.id',params)
        pricing=filters.get('pricing','official')
        calculate=None if timing_only else self.queries.pricing.calculator(pricing)
        may_skip=bool(filters.get('usage_id') or filters.get('model') or filters.get('tier') or 'project_id' in filters)
        time_window=any(filters.get(k) not in (None,'') for k in ('from','to'))
        try:
            for (tid,turn,anonymous),records in itertools.groupby(rows,
                    lambda r:(r['thread_id'],r['turn_id'],None if r['turn_id'] else r['id'])):
                if details and (tid,turn or None,anonymous) in details:
                    # The page owns these records. Adjust their timing only once,
                    # in the same evidence batch as the surrounding summary rows.
                    for i,_ in enumerate(records):
                        if i%256==0:check_cancelled()
                    yield details[tid,turn or None,anonymous]
                    continue
                tokens=token_totals();count=0;last_at=None;first=None;zero=False
                if not timing_only:
                    models=set();costs=Accumulator()
                    segments=[];tiers=set();segment=None
                    alert=bool(routing and turn and self.store.state(f'model_reroute:{tid}:{turn}'))
                full=0;full_last=None
                # A date window alone can only trim the ends of an ordered turn.
                ordered=(self._with_omissions(tid,turn,records) if turn and may_skip and not timing_only
                         else ((r['at'],r) for r in records))
                for at,row in ordered:
                    full+=1;full_last=at
                    if row is None:
                        segment=None
                        continue
                    if count%256==0:check_cancelled()
                    first=first or row
                    count+=1;add_tokens(tokens,row)
                    zero=zero or bool(row['user_assumed_zero'])
                    if calculate:
                        model=row['observed_model'] or row['configured_model']
                        tier=tier_key(row['service_tier'])
                        models.add(model);tiers.add(tier)
                        if segment is None or model!=segment['model'] or tier!=segment['tier']:
                            segment={'model':model,'tier':tier,'response_count':0,'tokens':token_totals()}
                            segments.append(segment)
                        segment['response_count']+=1
                        add_tokens(segment['tokens'],row)
                        if routing and not alert:
                            evidence=comparison(row)
                            alert=(evidence['status']=='confirmed_different' or
                                   evidence['configured_vs_wire']=='confirmed_different' or
                                   evidence['wire_vs_reported']=='confirmed_different' or
                                   evidence['unconfirmed_reason']=='conflicting_upstream_reports' or
                                   evidence['tier_evidence_conflict'])
                        costs.add(row,calculate(row))
                    last_at=at
                if turn and (time_window or may_skip) and (timing_only or not may_skip):
                    bounds=self.store.one('SELECT count(*) AS n,max(at) AS last FROM usage WHERE thread_id=? AND turn_id=?',(tid,turn))
                    full,full_last=bounds['n'],bounds['last']
                a,b=first['started_at'],first['completed_at']
                active=first['turn_status']=='active'
                endpoint=full_last if active else b
                duration=endpoint-a if a is not None and endpoint is not None and endpoint>a else None
                status=('partial_selection' if count!=full else
                        'user_assumed_zero' if zero else
                        'unfinished_turn' if active else
                        'missing_turn_bounds' if duration is None else 'measured')
                item={'scope':'turn','id':turn or anonymous,'thread_id':tid,'turn_id':turn or None,
                    'at':last_at,'tokens':tokens,
                    'response_count':count,'full_response_count':full,'turn_status':first['turn_status'],
                    'started_at':a,'completed_at':b,'duration_seconds':duration,
                    'timing_status':status,'time_basis':('task_start_to_last_usage_observation' if active
                        else 'task_lifecycle_log_timestamps') if duration else None,
                    'tokens_per_second':rates(tokens,duration,status=='measured')}
                if not timing_only:
                    if routing:item['routing_alert']=alert
                    item.update(thread=self.queries.thread_identity(tid,threads),
                                tiers=[tier for tier in TIER_KEYS if tier in tiers],tier_segments=segments,
                                models=sorted(models,key=lambda m:m or ''),cost=costs.result(pricing)['cost'])
                yield item
        finally:rows.close()

    def _recent_keys(self,source,where,params,limit,offset):
        """Read backwards through the time index and finish the last timestamp tie."""
        wanted=offset+limit+1
        if source!='usage u' or wanted>MATCH_ID_LIMIT:
            return None
        found={}
        boundary=None
        sql='SELECT u.thread_id,u.turn_id,u.id,u.at FROM '+source+where+' ORDER BY u.at DESC,u.id DESC'
        with closing(self.store.iter_rows(sql,params)) as rows:
            for i,row in enumerate(rows):
                if i%256==0:check_cancelled()
                if len(found)>=wanted and row['at']!=boundary:break
                tid,turn=row['thread_id'],row['turn_id']
                anon=None if turn else row['id']
                key=(tid,turn,anon)
                if key in found:continue
                if len(found)==MATCH_ID_LIMIT:return None
                at=row['at']
                found[key]=(at is None,-(at or 0),json.dumps([tid,turn or anon],ensure_ascii=False,
                            separators=(',',':')),turn is not None,turn or '')
                if len(found)==wanted:boundary=at
        return sorted(found,key=found.get)[offset:wanted]

    @cached('dashboard_recent',LEDGER_TABLES+('tool_calls','model_activity','snapshots'))
    def recent(self,filters,limit,offset):
        return self._turn_page(filters,limit,offset,False,recent=True)

    def _turn_page(self,filters,limit,offset,include_summary,*,recent=False):
        estimate_kind(filters.get('pricing','official'))
        context=self.queries.context(scope=filters) if recent else self.queries.context()
        source,where,params=self.queries._selection(filters,context)
        matched_ids=None
        if include_summary and (filters.get('model') or filters.get('tier')):
            # Without ORDER BY, SQLite can evaluate the predicates in table
            # order rather than making two full walks of the thread/turn index.
            probe='SELECT u.id FROM '+source+where+' LIMIT ?'
            matches=self.store.one('SELECT count(*) AS n,count(id) AS known,json_group_array(id) AS ids FROM ('+
                                   probe+')',params+[MATCH_ID_LIMIT+1])
            check_cancelled()
            if not matches['n']:
                return dict(items=[],total=0,**self._summarize(()))
            if matches['n']<=MATCH_ID_LIMIT and matches['known']==matches['n']:
                matched_ids=matches['ids']
                source,where,params='usage u',MATCH_ID_WHERE,[matched_ids]
        sql="""SELECT u.thread_id,u.turn_id,CASE WHEN NOT coalesce(length(u.turn_id),0)
               THEN u.id END AS anonymous,max(u.at) AS latest FROM """+source+where+"""
               GROUP BY u.thread_id,u.turn_id,anonymous"""
        if not include_summary and not recent:
            total=self.store.one('SELECT count(*) AS n FROM ('+sql+')',params)['n']
            if not total:return {'items':[],'total':0}
        # The old payload spool sorted by (descending time, JSON identity).
        # In a tie a NULL/empty turn preceded a named turn with that same ID.
        keys=self._recent_keys(source,where,params,limit,offset) if recent else None
        if keys is None:
            rows=self.store.iter_rows(sql+""" ORDER BY latest DESC,json_array(u.thread_id,
                coalesce(nullif(u.turn_id,''),anonymous)),u.turn_id LIMIT ? OFFSET ?""",params+[limit+int(recent),offset])
            keys=[(r['thread_id'],r['turn_id'],r['anonymous']) for r in rows]
        if recent:
            has_more=len(keys)>limit
            keys=keys[:limit]
            context[0].update(self.queries._threads({tid for tid,_,_ in keys}))
        if include_summary and not keys and offset==0:
            return dict(items=[],total=0,**self._summarize(()))
        details={}
        read_page=self._turn_records if include_summary else self._turns
        for start in range(0,len(keys),TURN_BATCH):
            check_cancelled()
            for item in read_page(filters,keys[start:start+TURN_BATCH],context=context,
                                  matched_ids=matched_ids,routing=recent):
                details[item['thread_id'],item['turn_id'],None if item['turn_id'] else item['id']]=item
        result={}
        if include_summary:
            with closing(self._turns(filters,timing_only=True,context=context,details=details,matched_ids=matched_ids)) as turns:
                result=self._summarize(turns)
            total=sum(result['summary']['timing_counts'].values())
        result['items']=[details[tid,turn or None,anon] for tid,turn,anon in keys]
        if recent:result.update(limit=limit,offset=offset,has_more=has_more)
        else:result['total']=total
        return result

    @staticmethod
    def _measurement(scope):
        return {'kind':'observed_ledger_throughput','unit':'tokens_per_second',
            'time_basis':'task_lifecycle_log_timestamps' if scope=='turn' else 'gateway_request_to_response_completed_when_available',
            'confirmed_tool_wait_excluded':scope=='turn','unidentified_wait_retained':True,'measures_server_generation':False,
            **({'ledger_request_gaps_excluded':True,'request_gaps_may_include_retries':True,
                'peer_poll_requests_excluded':True,'numerator':'speed_tokens_when_present_else_tokens',
                'interrupted_tail_basis':'estimated_after_last_accounted_usage_and_model_activity',
                'reply_wait_basis':'estimated_quiet_tail_before_matched_reply'} if scope=='turn' else {}),
            'includes_network_and_server_wait_time':True,
            'reasoning_is_subset_of_output':True,'total_is_input_plus_output':True,
            'denominator':'sum_of_effective_unit_durations_per_metric' if scope=='turn' else 'sum_of_each_measured_unit_duration_per_metric',
            'partial_filter_policy':'show_selected_tokens_without_rate',
            'coverage':'locally_observed_own_responses; children_are_separate_rows'}

    def report(self,filters=None,scope='turn',limit=100,offset=0,include_summary=True):
        if scope not in ('turn','latest'):
            return self._report(filters,scope,limit,offset,include_summary)
        # Keep the version marker, activity check and rows in one read snapshot.
        with self.store.read_snapshot():
            with nullcontext() if self.cache else interruptible(self.store.read_context.connection):
                return self._refresh_open(self._report(filters,scope,limit,offset,include_summary))

    @cached('throughput',LEDGER_TABLES+('tool_calls','model_activity'))
    def _report(self,filters,scope,limit,offset,include_summary):
        if not isinstance(include_summary,bool):raise ValueError('include_summary must be boolean')
        if not include_summary and scope!='turn':raise ValueError('include_summary=false requires turn scope')
        if scope=='latest':return self._latest(filters or {})
        if scope not in ('turn','response'):raise ValueError('scope must be turn, response or latest')
        if not 1<=limit<=1000 or offset<0:raise ValueError('invalid pagination')
        if scope=='turn':
            result=self._turn_page(filters or {},limit,offset,include_summary)
        else:
            result=self._response_page(filters or {},limit,offset)
        result.update(scope=scope,limit=limit,offset=offset,measurement=self._measurement(scope),
                      collector=self.store.state('collector',{}))
        return result

    @staticmethod
    def _summarize(rows):
        totals=token_totals();counts=collections.Counter();record_count=0;open_turns=[]
        weighted={key:{'tokens':0,'duration_seconds':0.0,'wall_duration_seconds':0.0,'excluded_wait_seconds':0.0,'measured_units':0} for key in METRICS}
        for row in rows:
            counts[row['timing_status']]+=1;record_count+=row['response_count']
            if row.get('turn_status')=='active':
                open_turns.append((row['thread_id'],row['turn_id'],row['started_at'],row['timing_status']))
            for key in FIELDS:
                totals[key]+=row['tokens'][key]
                if key in row['tokens']['unknown_fields'] and key not in totals['unknown_fields']:totals['unknown_fields'].append(key)
            add_measured(weighted,row)
        _finish_rates(weighted)
        return {**({'_open_turns':open_turns} if open_turns else {}),
                'summary':{'tokens':totals,'response_count':record_count,'timing_counts':dict(counts),'weighted':weighted}}

    def _response_page(self,filters,limit,offset):
        # Response ordering and measurement are independent of turn pagination.
        with tempfile.TemporaryDirectory(prefix='codex-throughput-') as directory, \
                closing(sqlite3.connect(directory+'/rows.sqlite')) as db, closing(self._responses(filters)) as rows:
            db.execute('PRAGMA cache_size=-1024');db.execute('CREATE TABLE result(at REAL,id TEXT,payload TEXT)')
            def spooled():
                for row in rows:
                    db.execute('INSERT INTO result VALUES (?,?,?)',(row['at'],row['id'],json.dumps(row)))
                    yield row
            result=self._summarize(spooled())
            with interruptible(db):
                items=[json.loads(r[0]) for r in db.execute('SELECT payload FROM result ORDER BY at DESC,id DESC LIMIT ? OFFSET ?',(limit,offset))]
            result.update(items=items,total=sum(result['summary']['timing_counts'].values()))
            return result
