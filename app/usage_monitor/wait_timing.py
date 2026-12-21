"""Deduplicate paired tool waits and gaps between adjacent ledger requests."""
import bisect
import json
import math
from .billing import WITNESS_ON
from .common import FIELDS
from .peer_timing import extra_outputs, repeated_requests
from .witness import identifier,prefix_fields
from .query_cache import check_cancelled
from .reply_timing import QUESTION,OPEN,receipt,timing_scope

STARTS={'function_call','custom_tool_call'}
ENDS={'function_call_output','custom_tool_call_output'}
TIMING_VERSION=1  # Parser version. Changing report arithmetic needs no log re-ingestion.
# Admission check for wall/monotonic and ledger/terminal agreement. It never
# cuts time from the beginning or end of a turn.
CLOCK_TOLERANCE_SECONDS=1.0


def timing_record(raw):
    # Inspect at most 64 KiB of leading metadata. Tool bodies and conversations
    # are discarded; a call_id beyond that prefix is deliberately not inferred.
    text=raw[:65536].decode('utf-8',errors='ignore');decoder=json.JSONDecoder()
    position=0;result={}
    try:
        while position<len(text) and text[position].isspace():position+=1
        if text[position]!='{':return None
        position+=1
        while position<len(text):
            while text[position].isspace():position+=1
            key,position=decoder.raw_decode(text,position)
            while text[position].isspace():position+=1
            if text[position]!=':':return None
            position+=1
            while text[position].isspace():position+=1
            if key=='payload':
                payload=prefix_fields(text[position:],{'type','call_id','name','role','turn_id','thread_id',
                    'turnId','threadId','internal_chat_message_metadata_passthrough','output'})
                kind=payload.get('type')
                output=payload.pop('output',None)
                if kind in ENDS:
                    payload['_extra_outputs']=extra_outputs(output)
                if kind not in STARTS|ENDS|{'reasoning','message'}:return None
                if kind=='message' and payload.get('role')!='assistant':
                    if payload.get('role')!='user' or OPEN not in text:return None
                    # Decode only a complete, bounded reply envelope.
                    if len(raw)>65536:return None
                    payload=receipt(json.loads(raw)['payload'])
                    if not payload:return None
                if kind in STARTS|ENDS:
                    hints=timing_scope(payload)
                    if hints is None:payload['_scope_conflict']=True
                    else:payload.update(turn_id=hints['turn_id'],thread_id=hints['thread_id'])
                payload.pop('internal_chat_message_metadata_passthrough',None)
                result['payload']=payload
                return result if result.get('type')=='response_item' else None
            value,position=decoder.raw_decode(text,position)
            if key in ('timestamp','ordinal','type'):result[key]=value
            while text[position].isspace():position+=1
            if text[position]!=',':break
            position+=1
    except (ValueError,IndexError,KeyError,TypeError,RecursionError):pass
    return None


def ingest_timing(db,tid,turn,at,payload,path,ordinal):
    kind=payload.get('type')
    if at is None:return
    if kind in ('reasoning','message'):
        turn=payload.get('turn_id') or turn
        if turn and (kind=='reasoning' or payload.get('role')=='assistant'):
            db.execute('INSERT OR IGNORE INTO model_activity VALUES (?,?,?)',(tid,turn,at))
        return
    call_id=identifier(payload.get('call_id'))
    if not call_id or kind not in STARTS|ENDS:return
    old=db.execute('SELECT * FROM tool_calls WHERE thread_id=? AND call_id=?',(tid,call_id)).fetchone()
    value=dict(old) if old else {'thread_id':tid,'call_id':call_id,'turn_id':None,'tool_name':None,
        'started_at':None,'completed_at':None,'conflict':0,'start_source':None,'start_ordinal':None,
        'end_source':None,'end_ordinal':None}
    start=kind in STARTS;key='started_at' if start else 'completed_at'
    scope=timing_scope(payload)
    tagged=scope.get('turn_id') if scope else None
    if (payload.get('_scope_conflict') or not scope or scope['thread_id'] not in (None,tid)
            or (turn and tagged and turn!=tagged)
            or (value['turn_id'] and (tagged or turn) and value['turn_id']!=(tagged or turn))):
        value['conflict']=1
    if start or tagged:
        value['turn_id']=value['turn_id'] or tagged or turn
    if value[key] is not None and value[key]!=at:value['conflict']=1
    else:value[key]=at
    if start:
        value['tool_name']=value['tool_name'] or identifier(payload.get('name'))
        value['start_source']=value['start_source'] or path
        if value['start_ordinal'] is None:value['start_ordinal']=ordinal
    else:
        value['end_source']=value['end_source'] or path
        if value['end_ordinal'] is None:value['end_ordinal']=ordinal
    columns=list(value)
    db.execute('INSERT INTO tool_calls ('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+
        ') ON CONFLICT(thread_id,call_id) DO UPDATE SET '+','.join(f'{k}=excluded.{k}' for k in columns[2:]),tuple(value.values()))


def merge_intervals(intervals):
    merged=[]
    for start,end in sorted(intervals):
        if end<=start:continue
        if merged and start<=merged[-1][1]:merged[-1]=(merged[-1][0],max(end,merged[-1][1]))
        else:merged.append((start,end))
    return merged


def duration(intervals):return sum(end-start for start,end in intervals)


def wait_evidence(store,items):
    """Fetch one bounded batch of turns, keeping each turn's evidence separate."""
    keys=list(dict.fromkeys((item['thread_id'],item['turn_id']) for item in items
        if item['turn_id'] is not None))
    evidence={key:{'calls':[],'points':[],'witnesses':[],'gateway_only':[]} for key in keys}
    if not keys:return evidence
    selected='WITH selected(thread_id,turn_id) AS (VALUES '+','.join('(?,?)' for _ in keys)+') '
    params=tuple(value for key in keys for value in key)
    queries=(
        ('calls','''SELECT t.*,q.replied_at,p.peer_key,p.progress,p.response_id AS poll_response,p.unchanged
            FROM selected s JOIN tool_calls t
            ON t.thread_id=s.thread_id AND t.turn_id=s.turn_id
            LEFT JOIN question_replies q ON t.tool_name='request_user_input_async'
            AND q.thread_id=t.thread_id AND q.turn_id=t.turn_id AND q.call_id=t.call_id
            LEFT JOIN peer_checks p ON p.thread_id=t.thread_id AND p.turn_id=t.turn_id AND p.call_id=t.call_id'''),
        ('points','SELECT t.* FROM selected s JOIN model_activity t ON t.thread_id=s.thread_id AND t.turn_id=s.turn_id ORDER BY t.at'),
        # A completed request can be observed before its accounting record.
        # Protect its time only when both hints match and no same-ID native
        # candidate exists anywhere. Never let it contribute usage or a gap.
        ('gateway_only',"""SELECT s.thread_id,s.turn_id,w.response_id,w.payload
            FROM selected s CROSS JOIN response_witnesses w
            WHERE json_extract(w.payload,'$.thread_id_hint')=s.thread_id
              AND json_extract(w.payload,'$.turn_id_hint')=s.turn_id
              AND json_extract(w.payload,'$.source_app') IS NULL
              AND json_extract(w.payload,'$.thread_id_hint') IS NOT NULL
              AND json_extract(w.payload,'$.turn_id_hint') IS NOT NULL
              AND NOT EXISTS(SELECT 1 FROM usage u WHERE u.response_id=w.response_id AND u.kind='response')"""),
        # Keep unbound rows. Removing one here could create a false adjacency.
        ('witnesses','''SELECT u.thread_id,u.turn_id,u.at,u.response_id,u.kind,u.source_path,u.source_ordinal,
            u.input_tokens,u.cached_input_tokens,u.cache_write_input_tokens,u.output_tokens,
            u.reasoning_output_tokens,u.total_tokens,w.payload
            FROM selected s JOIN usage u ON u.thread_id=s.thread_id AND u.turn_id=s.turn_id
            LEFT JOIN response_witnesses w ON '''+WITNESS_ON+' ORDER BY u.thread_id,u.turn_id,u.at,u.id'))
    for kind,query in queries:
        for i,row in enumerate(store.iter_rows(selected+query,params)):
            if i%256==0:check_cancelled()
            evidence[(row['thread_id'],row['turn_id'])][kind].append(row['at'] if kind=='points' else row)
    return evidence


def _finite(value):
    return type(value) in (int,float) and math.isfinite(value)


def _gateway_only(rows,tid,turn,start,end):
    if start is None or end is None:return []
    spans=[]
    for row in rows:
        value=json.loads(row['payload'])
        if (value.get('conflict') or value.get('source_app') is not None
            or value.get('status') not in ('completed','failed','incomplete')
            or value.get('response_id') not in (None,row['response_id'])
            or value.get('thread_id_hint')!=tid or value.get('turn_id_hint')!=turn):continue
        a,b,elapsed=(value.get(k) for k in ('started_at','completed_at','duration_seconds'))
        if (not all(_finite(v) for v in (a,b,elapsed)) or not start<=a<b or a>=end
            or elapsed<=0 or abs(b-a-elapsed)>CLOCK_TOLERANCE_SECONDS):continue
        spans.append((a,min(b,end)))
    return merge_intervals(spans)


def _counts_match(row,reported):
    if reported is None:return True
    return isinstance(reported,dict) and all(
        reported.get(k) is None or row[k] is None or row[k]==reported[k] for k in FIELDS)


def _requests(rows,tid,turn,start,end,peer_spans=None):
    """Protect known upstream spans, but use only trustworthy native pairs for gaps."""
    busy=[]
    complete=[]
    gaps=[]
    ordered=True
    previous=None
    timed=0
    for i,row in enumerate(rows):
        if i%256==0:check_cancelled()
        prior,previous=previous,None
        # A missing ledger time sorts first in SQLite but could lie inside any gap.
        if not _finite(row['at']):ordered=False
        if not row['payload']:continue
        witness=json.loads(row['payload'])
        if witness.get('thread_id_hint') not in (None,tid) or witness.get('turn_id_hint') not in (None,turn):continue
        if witness.get('conflict') or witness.get('status') not in ('completed','failed','incomplete'):continue
        a,b=witness.get('started_at'),witness.get('completed_at')
        if not (_finite(a) and _finite(b) and a<b):continue
        # Preserve legacy tool-overlap protection even for old witnesses without
        # an independent monotonic duration or with a late ledger timestamp.
        if start is not None and end is not None:
            busy.append((max(start,a),min(end,b)))
        at,elapsed=row['at'],witness.get('duration_seconds')
        if (row['kind']!='response' or not row['response_id'] or witness.get('source_app') is not None
                or witness.get('response_id') not in (None,row['response_id'])
                or not _finite(at) or not _finite(elapsed) or elapsed<=0
                or abs(b-at)>CLOCK_TOLERANCE_SECONDS or abs(b-a-elapsed)>CLOCK_TOLERANCE_SECONDS
                or (start is not None and (a<start or at<start)) or (end is not None and (at>end or a>=end))):
            continue
        timed+=1
        if start is None or end is None:continue
        complete.append((a,b))
        if (peer_spans is not None and witness['status']=='completed' and
                _counts_match(row,witness.get('upstream_usage'))):
            peer_spans[i]=(a,min(end,b))
        upstream=witness.get('upstream')
        if prior is not None:
            prev_at,prev_end,prev_upstream=prior
            if prev_at<at and prev_end<a and prev_upstream==upstream:
                gaps.append((prev_end,a))
        previous=(at,b,upstream)
    return merge_intervals(busy),merge_intervals(complete),gaps if ordered else [],timed


def _uncovered_points(points,busy):
    """Only activity outside accounted upstream spans can extend the retained prefix."""
    result=[]
    i=0
    for j,at in enumerate(points):
        if j%256==0:check_cancelled()
        while i<len(busy) and busy[i][1]<at:i+=1
        if i==len(busy) or at<busy[i][0]:result.append(at)
    return result


def _net_seconds(intervals,blocked):
    """Two sorted unions. Count each contributing interval once even if split."""
    i=count=0
    total=0.0
    for a,b in intervals:
        remaining=0.0
        while i<len(blocked) and blocked[i][0]<b:
            left,right=blocked[i]
            if left>a:remaining+=left-a
            a=max(a,right)
            if right>=b:break
            i+=1
        remaining+=max(0,b-a)
        if remaining>0:
            total+=remaining
            count+=1
    return total,count


def _reply_tails(calls,requests,points,start,end):
    """Count only the quiet tail before an explicit answer to an asynchronous question."""
    if start is None or end is None:return []
    questions=[c for c in calls if c.get('replied_at') is not None and c.get('tool_name')==QUESTION
               and not c['conflict'] and _finite(c['started_at']) and _finite(c['completed_at'])
               and _finite(c['replied_at']) and start<=c['started_at']<=c['completed_at']<c['replied_at']<=end]
    if not questions or any(not _finite(r['at']) or r['kind']!='response' for r in requests):return []
    # An async question may remain open through many other tasks. Keep the
    # entire prefix through any recorded assistant activity, usage or tool event.
    work=list(points)
    work.extend(r['at'] for r in requests)
    work.extend(c[k] for c in calls for k in ('started_at','completed_at') if _finite(c[k]))
    work.sort()
    result=[]
    for question in questions:
        stop=question['replied_at']
        last=work[bisect.bisect_right(work,stop)-1]  # At least the question acknowledgement.
        if last<stop:result.append((last,stop))
    return merge_intervals(result)


def _interrupted_tail(start,end,requests,points,calls,busy):
    """An aborted turn can close much later than its last posted usage.

    Keep everything through the last sign of model work, even if the
    intervening response never produced an accounting record.
    """
    if start is None or end is None or not requests:return []
    if any(r['kind']!='response' or not _finite(r['at']) or not start<=r['at']<=end
           for r in requests):return []
    last=max(r['at'] for r in requests)
    if last<=start or last>=end:return []
    if busy:last=max(last,busy[-1][1])
    for at in points:
        if last<at<=end:last=at
    for row in calls:
        at=row['started_at']
        if _finite(at) and last<at<=end:last=at
    return [(last,end)] if last<end else []


def confirmed_wait(store,tid,turn,start,end,evidence=None,*,interrupted=False,numerator=None):
    if evidence is None:
        evidence=wait_evidence(store,[{'thread_id':tid,'turn_id':turn}]).get((tid,turn),{})
    requests=evidence.get('witnesses',())
    calls=evidence.get('calls',())
    peer_spans={} if any(call.get('poll_response') for call in calls) else None
    busy,complete,gaps,timed=_requests(requests,tid,turn,start,end,peer_spans)
    protected=_gateway_only(evidence.get('gateway_only',()),tid,turn,start,end)
    if protected:busy=merge_intervals(busy+protected)
    points=_uncovered_points(evidence.get('points',()),complete)
    spans=[];incomplete=ambiguous=matched=0
    for i,row in enumerate(calls):
        if i%256==0:check_cancelled()
        a,b=row['started_at'],row['completed_at']
        if row['conflict'] or (a is not None and b is not None and b<=a):ambiguous+=1;continue
        if a is None or b is None:incomplete+=1;continue
        if start is None or end is None:continue
        a,b=max(start,a),min(end,b)
        if b<=a:continue
        index=bisect.bisect_right(points,a)
        if index<len(points) and points[index]<b:ambiguous+=1;continue
        spans.append((a,b));matched+=1
    spans=merge_intervals(spans)
    tools,_=_net_seconds(spans,busy)
    replies=_reply_tails(calls,requests,evidence.get('points',()),start,end)
    reply_seconds=0.0
    if replies:
        reply_seconds,_=_net_seconds(replies,merge_intervals(busy+spans))
    # Retain the prefix up to the last unaccounted reasoning/message point.
    candidates=[]
    for a,b in gaps:
        index=bisect.bisect_left(points,b)
        if index:a=max(a,points[index-1])
        if a<b:candidates.append((a,b))
    extra=count=0
    if candidates:
        extra,count=_net_seconds(merge_intervals(candidates),merge_intervals(busy+spans+replies))
    tail_seconds=0.0
    if interrupted:
        tail=_interrupted_tail(start,end,requests,evidence.get('points',()),calls,busy)
        if tail:tail_seconds,_=_net_seconds(tail,merge_intervals(spans+replies+candidates+busy))
    polls={}
    if peer_spans:
        # A completed model request has already been protected from tools,
        # gaps, replies and interrupted tails. Exclude it only as a whole.
        others=list(protected)
        for i,row in enumerate(requests):
            if i in peer_spans or not row['payload']:continue
            w=json.loads(row['payload'])
            a,b=w.get('started_at'),w.get('completed_at')
            if _finite(a) and _finite(b) and a<b:others.append((a,b))
        polls=repeated_requests(calls,requests,peer_spans,merge_intervals(others))
        if polls and numerator is not None:
            kept=[r for i,r in enumerate(requests) if i not in polls]
            for key in FIELDS:numerator[key]=sum(r[key] or 0 for r in kept)
            numerator['unknown_fields']=[k for k in FIELDS if any(r[k] is None for r in kept)]
    peer_seconds=sum(polls.values())
    return {'excluded_wait_seconds':tools+reply_seconds+extra+tail_seconds+peer_seconds,'tool_wait_seconds':tools,
        'peer_poll_seconds':peer_seconds,'peer_poll_requests':len(polls),
        'interrupted_tail_seconds':tail_seconds,
        'request_gap_seconds':extra,'request_gap_count':count,'reply_wait_seconds':reply_seconds,
        'timed_responses':timed,'total_responses':len(requests),'gateway_only_spans':len(protected),
        'matched_calls':matched,'incomplete_calls':incomplete,'ambiguous_calls':ambiguous,
        'model_overlap_seconds':max(0.0,duration(spans)-tools),
        'basis':('paired_tools_reply_tails_request_gaps_interrupted_tails_and_peer_polls' if polls else
                 'paired_tools_reply_tails_request_gaps_and_interrupted_tails'),
        'coverage':'ledger_request_gaps_may_include_retries'}


def adjust_turn(store,item,available,evidence=None):
    raw=item['duration_seconds']
    item['wall_tokens_per_second']=dict(item['tokens_per_second'])
    start=item['started_at']
    end=start+raw if raw is not None and raw>0 else None
    numerator={}
    adjustment=confirmed_wait(store,item['thread_id'],item['turn_id'],start,end,evidence,
                              interrupted=item.get('turn_status')=='interrupted',numerator=numerator)
    adjustment['total_responses']=item['full_response_count']
    excluded=adjustment['excluded_wait_seconds']
    effective=max(0.0,raw-excluded) if raw is not None else None
    item.update(effective_duration_seconds=effective,excluded_wait_seconds=excluded,wait_adjustment=adjustment)
    if numerator and item['response_count']==item['full_response_count']:item['speed_tokens']=numerator
    if available and effective is not None:
        tokens=item.get('speed_tokens',item['tokens'])
        measured=effective>0 and adjustment['peer_poll_requests']<item['full_response_count']
        item['tokens_per_second']={key:round(tokens[key]/effective,4) if measured and
            key not in tokens['unknown_fields'] else None for key in item['tokens_per_second']}
        if not measured:item['timing_status']='no_effective_time'
