"""Metadata-only evidence for repeated Codex peer checks.

A read is not a wait by itself. Keep its progress marker as a baseline. Only
a subsequent, otherwise isolated request can be a timing exclusion.
"""
from bisect import bisect_left,bisect_right
import json
import math
from .common import digest
from .witness import identifier
from .reply_timing import timing_scope

TOOLS=('read_thread','wait_threads')
WRAPPERS=('exec','wait',*TOOLS)
MAX_RESULT=131072


def _poll_metadata(text):
    """A clock check or a lookup of the Codex waiting API conveys no work product."""
    if not isinstance(text,str) or len(text)>4096:return False
    try:value=json.loads(text)
    except (ValueError,RecursionError):return False
    if isinstance(value,dict):
        return (set(value)=={'current_time'} or
                (set(value)=={'name','description'} and value.get('name')=='mcp__codex_app__wait_threads'))
    return (isinstance(value,list) and 'read_thread' in value and 'wait_threads' in value
            and all(identifier(k) for k in value))


def extra_outputs(output):
    if not isinstance(output,list):return not isinstance(output,str)
    if any(not isinstance(v,dict) or v.get('type')!='input_text' for v in output):return True
    if output and str(output[0].get('text','')).startswith('Script completed\nWall time '):
        output=output[1:]
    return len(output)>1 and sum(not _poll_metadata(v.get('text')) for v in output)>1


def _active(thread,turn):
    return (thread.get('status',{}).get('type')=='active' and
            turn.get('status')=='inProgress' and identifier(turn.get('id')) and
            not turn.get('error') and turn.get('completedAt') is None)


def _read(tid,args,data):
    target=identifier(args.get('threadId'))
    if not target or target==tid or args.get('cursor') or args.get('itemCursor') or args.get('includeTurns') is False:return
    thread=data['thread']
    if (thread.get('id')!=target or thread.get('hostId')!='local' or
            thread.get('kind')!='codex' or data['page'].get('order')!='newest_first'):return
    if len(data['turns'])!=1:return
    turn=data['turns'][0]
    if not _active(thread,turn):return
    updated=thread.get('updatedAt')
    if type(updated) not in (float,int) or not math.isfinite(updated):return
    items=turn.get('items')
    if not isinstance(items,list) or len(items)>100 or args.get('itemLimit')==0:return
    if not items and turn.get('nextItemCursor'):return
    # Reads of the last N items can shrink while the peer remains stalled.
    # Store a chain of fingerprints from newest to oldest, never item text.
    # A wider page, a changed message under the same ID, a changed output
    # preview or a new turn produces a different signature.
    meta={k:v for k,v in turn.items() if k not in ('items','nextItemCursor')}
    scope={k:v for k,v in args.items() if k!='itemLimit'}
    marker=digest([scope,thread,meta,bool(items)])[:32]
    parts=[marker]
    for item in reversed(items):
        if not identifier(item.get('id')) or not identifier(item.get('type')):return
        marker=digest([marker,item])[:32]
        parts.append(marker)
    return [digest(target),''.join(parts),False]


def _timeout(tid,args,data):
    if data.get('timedOut') is not True or data.get('wake') is not None or data.get('errors'):return
    targets=args['targets'];polls=data['polls']
    if not targets or len(targets)!=len(polls):return
    seen=set()
    for target,poll in zip(targets,polls):
        peer=identifier(target.get('threadId'))
        if (not peer or peer in seen or peer==tid or target.get('hostId','local')!='local'
                or poll['thread'].get('hostId')!='local' or poll['thread'].get('id')!=peer
                or poll.get('changed') is not False or not isinstance(target.get('afterCursor'),str) or not target['afterCursor']
                or target['afterCursor']!=poll.get('cursor') or not _active(poll['thread'],poll['latestTurn'])):return
        seen.add(peer)
    return [None,None,True]


def observation(tid,item):
    """Read only the structured MCP result. Never infer intent from prompt text."""
    if (item.get('type')!='McpToolCall' or item.get('server')!='codex_app'
            or item.get('tool') not in TOOLS or item.get('status')!='completed'
            or item.get('environmentId','local')!='local'):return
    try:
        args=item['arguments']
        if args.get('hostId','local')!='local':return
        data=item['result']
        # Some bridge versions retain one nested MCP envelope.
        for _ in range(2):
            if 'content' not in data:break
            if data.get('isError') or len(data['content'])!=1:return
            part=data['content'][0]
            if part.get('type')!='text' or len(part['text'])>MAX_RESULT:return
            data=json.loads(part['text'])
        if data.get('isError'):return
        if item['tool']=='read_thread':return _read(tid,args,data)
        return _timeout(tid,args,data)
    except (KeyError,TypeError,AttributeError,ValueError,IndexError,RecursionError,OverflowError):
        return None


def track(state,tid,turn,kind,payload,at,ordinal):
    """Streaming recognizer shared by live ingestion and historical replay.

    State belongs to the source cursor and may cross batches/restarts. A
    candidate requires an unambiguous outer call, an inner observation, one
    native usage ID and a matching outer return. Sibling work vetoes exclusion.
    """
    tag=payload.get('type')
    if kind in ('session_meta','turn_context') or (kind=='event_msg' and tag in ('task_started','task_complete','turn_aborted')):
        state.pop('peer_pending',None)
        return
    if not turn or type(ordinal)!=int or at is None:
        state.pop('peer_pending',None)
        return
    if not (kind in ('token_usage_record','response_item') or (kind=='event_msg' and tag=='item_completed')):return
    pending=state.get('peer_pending')
    if pending and (not isinstance(pending,dict) or pending.get('turn')!=turn):
        state.pop('peer_pending',None);pending=None
    if kind=='token_usage_record':
        if pending and pending.get('call'):
            if (pending.get('usage') or payload.get('turn_id',turn)!=turn
                    or ordinal<=pending['ordinal'] or at<pending['at']):pending['mixed']=True
            pending['usage']=identifier(payload.get('response_id'))
            pending['usage_ordinal']=ordinal
        else:state.pop('peer_pending',None)
        return
    if kind=='response_item':
        if tag in ('function_call','custom_tool_call'):
            cid=identifier(payload.get('call_id'))
            hints=timing_scope(payload)
            if (not cid or payload.get('name') not in WRAPPERS or payload.get('_scope_conflict')
                    or not hints or hints['thread_id'] not in (None,tid)
                    or hints['turn_id'] not in (None,turn) or (pending and pending.get('call'))):
                state['peer_pending']={'turn':turn,'mixed':True}
                return
            state['peer_pending']={'turn':turn,'call':cid,'ordinal':ordinal,'at':at,
                'mixed':bool(pending),'tool':payload['name']}
            return
        if tag in ('function_call_output','custom_tool_call_output'):
            state.pop('peer_pending',None)
            if not pending or not pending.get('check') or pending.get('call')!=payload.get('call_id'):return
            hints=timing_scope(payload)
            if (not hints or payload.get('_scope_conflict') or hints['thread_id'] not in (None,tid)
                    or hints['turn_id'] not in (None,turn) or ordinal<=pending['check_ordinal']
                    or at<pending['check_at']):return
            peer,progress,unchanged=pending['check']
            # Exec may also return unrelated computed values without emitting
            # another MCP event. Do not omit such a multi-result response.
            extra=False
            if pending['tool'] in ('exec','wait'):
                extra=payload['_extra_outputs'] if '_extra_outputs' in payload else extra_outputs(payload.get('output'))
            # Only the inner tool completion and one ledger row may occur
            # between the outer call and result. A skipped or truncated sibling
            # must not turn a mixed request into a pure status check.
            isolated=(ordinal==pending['ordinal']+3 and
                      {pending['check_ordinal'],pending.get('usage_ordinal')}=={ordinal-2,ordinal-1})
            rid=pending.get('usage') if isolated and not (pending['mixed'] or extra) else None
            return (tid,turn,pending['call'],peer,progress,rid,int(unchanged))
        if tag=='reasoning':return
        if tag!='message' and tag!='question_reply':return
    else:
        item=payload.get('item')
        if not isinstance(item,dict):
            state.setdefault('peer_pending',{'turn':turn})['mixed']=True
            return
        if item.get('type')=='Reasoning':return
        if pending and pending.get('call') and item.get('tool') in TOOLS:
            if (payload.get('thread_id')!=tid or payload.get('turn_id')!=turn or
                    pending['tool'] not in ('exec','wait',item['tool']) or
                    ordinal<=pending['ordinal'] or at<pending['at'] or pending.get('check')):
                pending['mixed']=True
                return
            # A wait continuation can be receiving a previously started
            # request. A fresh exec must contain the entire inner observation.
            started=payload.get('started_at_ms')
            if started is not None and (type(started) not in (float,int)
                    or not math.isfinite(started) or started>at*1000+1
                    or (pending['tool']!='wait' and started<pending['at']*1000-1)):
                pending['mixed']=True
                return
            result=observation(tid,item)
            if result:
                pending['check']=result
                pending['check_at']=at
                pending['check_ordinal']=ordinal
                return
    state.setdefault('peer_pending',{'turn':turn})['mixed']=True


def save(db,record):
    """Store a compact read marker only if the outer tool pairing is valid."""
    tid,turn,cid,peer,progress,rid,unchanged=record
    return db.execute("""INSERT INTO peer_checks(thread_id,turn_id,call_id,peer_key,progress,response_id,unchanged)
        SELECT thread_id,turn_id,call_id,?,?,?,? FROM tool_calls
        WHERE thread_id=? AND turn_id=? AND call_id=? AND conflict=0 AND completed_at>=started_at
        ON CONFLICT(thread_id,turn_id,call_id) DO UPDATE SET peer_key=NULL,progress=NULL,response_id=NULL,unchanged=0
        WHERE (peer_key,progress,response_id,unchanged) IS NOT
              (excluded.peer_key,excluded.progress,excluded.response_id,excluded.unchanged)
              AND (peer_key IS NOT NULL OR unchanged=1)""",
        (peer,progress,rid,unchanged,tid,turn,cid)).rowcount


def repeated_requests(calls,requests,timed,protected):
    """Return whole request indexes only when a timed response is isolated.

    A poll may overlap its own tool call. Its network interval is otherwise
    already protected from every existing exclusion. An overlapping response,
    a second tool start or an ambiguous ledger binding vetoes the pair.
    """
    candidates={}
    last={}
    starts=sorted(c['started_at'] for c in calls if c['started_at'] is not None)
    for call in sorted(calls,key=lambda c:(c['started_at'] or 0,c['start_ordinal'] or 0)):
        if call.get('unchanged') is None:continue
        peer=call['peer_key']
        if (call['conflict'] or call['started_at'] is None or call['completed_at'] is None
                or call['completed_at']<call['started_at'] or not call['start_source']
                or call['start_source']!=call['end_source'] or call['start_ordinal'] is None
                or call['end_ordinal'] is None or call['start_ordinal']>=call['end_ordinal']
                or call['tool_name'] not in WRAPPERS):
            last.clear()
            continue
        if peer:
            prev=last.get(peer)
            last[peer]=call
            if (not prev or not call['progress'] or not prev['progress']
                    or not prev['progress'].startswith(call['progress'])
                    or prev['completed_at']>call['started_at'] or prev['end_source']!=call['start_source']
                    or prev['end_ordinal']>=call['start_ordinal']):continue
            # A narrower view of the exact same items adds no information.
            # Keep the widest still-matching view, and advance the time bound.
            last[peer]={**call,'progress':prev['progress']}
        elif not call['unchanged']:
            last.clear()
            continue
        rid=call['poll_response']
        if rid:candidates[rid]=call if rid not in candidates else None
    if not candidates:return {}
    # Sweep once rather than comparing every candidate to the whole history.
    spans=sorted((a,b,ix) for ix,(a,b) in timed.items())
    other=sorted(protected)
    posted=sorted(r['at'] for r in requests if r['at'] is not None)
    if len(posted)!=len(requests):return {}
    exclusions={}
    previous_end=-math.inf
    j=0
    for i,(a,b,ix) in enumerate(spans):
        overlap=previous_end>a or (i+1<len(spans) and spans[i+1][0]<b)
        previous_end=max(b,previous_end)
        r=requests[ix]
        call=candidates.get(r['response_id'])
        if not call or overlap:continue
        while j<len(other) and other[j][1]<=a:j+=1
        if j<len(other) and other[j][0]<b:continue
        ordinal=r['source_ordinal']
        if (ordinal is None or r['source_path']!=call['start_source']
                or not call['start_ordinal']<ordinal<call['end_ordinal']
                or not a<=call['started_at']<=b or not call['started_at']<=r['at']<=call['completed_at']
                or bisect_right(starts,b)-bisect_left(starts,a)!=1
                or bisect_right(posted,max(b,r['at']))-bisect_right(posted,a)!=1
                or not all(type(r[k]) is int and r[k]>=0 for k in ('output_tokens','total_tokens'))):continue
        exclusions[ix]=b-a
    return exclusions
