"""Read-only reconciliation. Neither a gateway event nor a daily bucket is a bill."""
import json
from datetime import date

from .witness import GATEWAY_USAGE_ID
from .query_cache import check_cancelled, interruptible
from .common import FIELDS, timestamp

STATUSES=('matched','ledger_only','gateway_only','conflict','partial')


def _bounds(column,start,end):
    return ''.join([f' AND {column}>=:start' if start is not None else '',
                    f' AND {column}<:end' if end is not None else ''])


def _records(start,end):
    # Match against the entire opposite side, even across a minute/day boundary.
    # An external application's own timing is not an independent gateway report.
    return f"""SELECT u.at,u.id AS usage_id,u.response_id,u.thread_id,u.turn_id,u.kind,
        COALESCE(e.source_app,'Codex') AS source,u.user_assumed_zero,
        {','.join('u.'+k for k in FIELDS)},u.observed_model,
        w.observed_at AS gateway_at,w.payload,0 AS ambiguous
        FROM accounted_usage u
        LEFT JOIN external_requests e ON e.request_key=(
            SELECT min(x.request_key) FROM external_requests x WHERE x.usage_id=u.id)
        LEFT JOIN response_witnesses w ON w.response_id=u.response_id AND u.kind='response'
            AND json_extract(w.payload,'$.source_app') IS NULL AND u.id={GATEWAY_USAGE_ID}
        WHERE 1 {_bounds('u.at',start,end)}
        UNION ALL
        SELECT w.observed_at,NULL,w.response_id,NULL,NULL,NULL,'gateway',0,
            {','.join('NULL' for _ in FIELDS)},NULL,w.observed_at,w.payload,
            EXISTS(SELECT 1 FROM usage u WHERE u.response_id=w.response_id AND u.kind='response')
        FROM response_witnesses w WHERE 1 {_bounds('w.observed_at',start,end)}
            AND json_extract(w.payload,'$.source_app') IS NULL AND {GATEWAY_USAGE_ID} IS NULL
        ORDER BY at DESC,usage_id DESC,response_id DESC"""


def _classify(row):
    gateway=json.loads(row['payload']) if row['payload'] else None
    if gateway is None:return 'ledger_only',None,[]
    counts=gateway.get('upstream_usage') or {}
    differences=[]
    if row['ambiguous']:differences.append('identity')
    if gateway.get('conflict'):differences.append('gateway_replay')
    if row['usage_id'] is None:
        return ('conflict' if differences else 'gateway_only'),gateway,differences
    if row['observed_model'] and gateway.get('reported_model') and row['observed_model']!=gateway['reported_model']:
        differences.append('reported_model')
    missing=False
    for key in FIELDS:
        if row[key] is None or counts.get(key) is None:missing=True
        elif row[key]!=counts[key]:differences.append(key)
    if differences:return 'conflict',gateway,differences
    if missing or gateway.get('status')!='completed':return 'partial',gateway,[]
    return 'matched',gateway,[]


def _daily(store):
    # No verified timezone for official dates. Publish the latest saved series
    # separately; never prorate it to the user's selected minutes.
    observed,series=store.latest_daily_usage()
    buckets=[]
    for record in series:
        if not isinstance(record,dict):continue
        day=record.get('startDate') or record.get('date') or record.get('day')
        try:day=date.fromisoformat(day).isoformat()
        except (ValueError,TypeError):day=None
        total=record.get('tokens',record.get('totalTokens',record.get('total_tokens')))
        if type(total) is not int or total<0:total=None
        buckets.append({'date':day,'total_tokens':total})
    return {'snapshot_at':observed,'bucket_count':len(buckets),'buckets':buckets,
            'scope':'account','day_boundary_verified':False,'included_in_ledger':False}


class Reconciliation:
    def __init__(self,store):
        self.store=store

    def report(self,filters,limit=20,offset=0):
        filters=filters or {}
        start,end=timestamp(filters.get('from')),timestamp(filters.get('to'))
        status=filters.get('status')
        if start is not None and end is not None and end<=start:raise ValueError('to must be after from')
        if status is not None and status not in STATUSES:raise ValueError('unsupported reconciliation status')
        if limit<1 or offset<0:raise ValueError('invalid pagination')
        counts=dict.fromkeys(STATUSES,0)
        items=[]
        total=gateway_tokens=unknown=0
        with self.store.read_snapshot(),interruptible(self.store.read_context.connection):
            for i,row in enumerate(self.store.iter_rows(_records(start,end),{'start':start,'end':end})):
                if i%256==0:check_cancelled()
                state,gateway,differences=_classify(row)
                counts[state]+=1
                usage=(gateway or {}).get('upstream_usage') or {}
                if state=='gateway_only':
                    if usage.get('total_tokens') is None:unknown+=1
                    else:gateway_tokens+=usage['total_tokens']
                if status and state!=status:continue
                if offset<=total<offset+limit:
                    item={k:row[k] for k in ('at','usage_id','response_id','thread_id','turn_id','kind','source','gateway_at')}
                    item.update(status=state,differences=differences,user_assumed_zero=bool(row['user_assumed_zero']),
                        gateway_status=(gateway or {}).get('status'),
                        ledger_tokens={k:row[k] for k in FIELDS} if row['usage_id'] else None,
                        gateway_tokens={k:usage.get(k) for k in FIELDS} if gateway else None)
                    items.append(item)
                total+=1
            daily=_daily(self.store)
        return {'counts':counts,'gateway_only_tokens':gateway_tokens,'gateway_only_missing_totals':unknown,
                'items':items,'total':total,'limit':limit,'offset':offset,'official_daily':daily,
                'selection':{'from':start,'to':end,'interval':'[from,to)','scope':'all_sources'}}
