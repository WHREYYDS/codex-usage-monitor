"""Requested and upstream-reported models, without inferring hidden routing."""
import collections
import json
import sqlite3
import tempfile
from .common import FIELDS
from .query_cache import cached
from .tiers import tier_key


def notices(store):
    return {row['key']:json.loads(row['value']) for row in store.rows("SELECT key,value FROM state WHERE key LIKE 'model_reroute:%'")}


def compare_identifiers(left,right):
    if not left or not right:return 'unconfirmed'
    return 'confirmed_same' if left==right else 'confirmed_different'


def comparison(row,turn_notices=None):
    requested=row.get('configured_model')
    # Legacy response_or_reroute did not distinguish a request-bound report
    # from a turn-wide reroute notice. It cannot confirm an individual response.
    reported=row.get('observed_model') if row.get('model_basis') in ('response_model','transport_response_model') else None
    witness=json.loads(row['transport_witness']) if row.get('transport_witness') else None
    application_source=row.get('application_source') or (witness.get('source_app') if witness else None)
    wire_requested=witness.get('requested_model') if witness and not application_source else None
    if not requested:requested=wire_requested
    conflict=bool(witness and (witness.get('conflict') or
        reported and witness.get('reported_model') and reported!=witness['reported_model']))
    if conflict:reported=None
    tier_conflicts=(witness or {}).get('tier_conflicts') or {}
    configured_tier=row.get('service_tier')
    wire_tier=(witness or {}).get('wire_service_tier') if not application_source else None
    reported_tier=(witness or {}).get('reported_service_tier')
    if conflict or 'wire_service_tier' in tier_conflicts:wire_tier=None
    if conflict or 'reported_service_tier' in tier_conflicts:reported_tier=None
    status=compare_identifiers(requested,reported)
    notice=(turn_notices or {}).get('model_reroute:'+str(row['thread_id'])+':'+str(row['turn_id']))
    evidence=([{'kind':'upstream_response','response_id':row.get('response_id'),'field':witness.get('source_field'),
        'transport':witness.get('transport'),'at':witness.get('observed_at'),'upstream':witness.get('upstream'),
        'body_model':witness.get('body_model'),'header_model':witness.get('header_model')}] if witness and reported else
        [{'kind':'response_model','source_path':row.get('source_path'),
                     'source_ordinal':row.get('source_ordinal'),'at':row.get('at')}] if reported else [])
    return {'requested_model':requested,'reported_model':reported,'status':status,
        'configured_model':row.get('configured_model'),
        'application_source':application_source,
        'wire_requested_model':wire_requested,
        'configured_vs_wire':compare_identifiers(row.get('configured_model'),wire_requested),
        'wire_vs_reported':compare_identifiers(wire_requested,reported),
        'configured_vs_reported':compare_identifiers(row.get('configured_model'),reported),
        'tier':tier_key(configured_tier),'configured_service_tier':configured_tier,
        'wire_service_tier':wire_tier,'reported_service_tier':reported_tier,
        'tier_evidence_conflict':bool(tier_conflicts),
        'wire_request_differs_from_configuration':bool(wire_requested!=row['configured_model']) if wire_requested and row.get('configured_model') else None,
        'request_model_basis':'external_request_metadata' if application_source else
            'rollout_configuration' if row.get('configured_model') else 'upstream_request_body',
        'evidence':evidence,
        'unconfirmed_reason':'conflicting_upstream_reports' if conflict else None if status!='unconfirmed' else 'missing_requested_model' if not requested else 'upstream_model_not_reported',
        'turn_reroute':notice,'verification_scope':'upstream_reported_identifier; not_internal_model_weights'}


class ModelRouting:
    def __init__(self,store,queries,cache=None):
        self.store,self.queries,self.cache=store,queries,cache
        self.timezone=queries.timezone

    @cached('model_routing')
    def report(self,filters=None,status=None,limit=100,offset=0,scope='response'):
        with self.store.read_snapshot():
            return self._report(filters,status,limit,offset,scope)

    def _report(self,filters,status,limit,offset,scope):
        if status not in (None,'unconfirmed','confirmed_same','confirmed_different'):
            raise ValueError('unsupported routing status')
        if scope not in ('turn','response'):raise ValueError('scope must be turn or response')
        if scope=='turn':return self._turn_report(filters,status,limit,offset)
        filters=dict(filters or {});requested_filter=filters.pop('model',None)
        rows,threads,_=self.queries.select(filters,descending=True)
        turn_notices=notices(self.store);items=[];counts=collections.Counter();total=0;noticed=set();reported=0
        try:
            for row in rows:
                model=comparison(row,turn_notices)
                if requested_filter and model['requested_model']!=requested_filter:continue
                counts[model['status']]+=1
                reported+=model['reported_model'] is not None
                if model['turn_reroute']:noticed.add((row['thread_id'],row['turn_id']))
                if status is not None and status!=model['status']:continue
                if offset<=total<offset+limit:
                    items.append({'id':row['id'],'response_id':row['response_id'],'thread_id':row['thread_id'],
                        'turn_id':row['turn_id'],'at':row['at'],'kind':row['kind'],
                        'thread':self.queries.thread_identity(row['thread_id'],threads),
                        'tokens':{key:row[key] for key in FIELDS},'model_comparison':model,
                        'source_path':row['source_path'],'source_ordinal':row['source_ordinal']})
                total+=1
        finally:rows.close()
        return {'items':items,'total':total,'limit':limit,'offset':offset,
            'summary':{'response_count':sum(counts.values()),'status_counts':dict(counts),
                'turns_with_reroute_notice':len(noticed),'scope':'ledger_filters_before_routing_status_filter','model_filter_basis':'requested_model'},
            'evidence_availability':{'reported_records':reported,
                'unconfirmed_records':counts['unconfirmed'],
                'status':'not_reported' if not reported else 'partly_reported' if reported<sum(counts.values()) else 'reported',
                'requested_model_is_not_proof':True,'historical_actual_model_can_be_inferred':False,
                'verification_limit':'upstream_reported_identifier_only; internal_silent_routing_cannot_be_independently_verified'},
            'model_identity_policy':'explicit_response_report_only; requested_names_and_catalog_aliases_are_not_served_model_evidence',
            'collector':self.store.state('collector',{})}

    def _turn_report(self,filters,status,limit,offset):
        filters=dict(filters or {});requested_filter=filters.pop('model',None)
        # Keep intervening segments until after grouping, even when a tier is
        # filtered. Fast -> Standard -> Fast is still two Fast runs.
        tier_filter=filters.pop('tier',None)
        rows,threads,_=self.queries.select(filters,grouped_by_turn=True)
        turn_notices=notices(self.store);counts=collections.Counter();segment_counts=collections.Counter()
        total=reported=0;noticed=set();turns=set();segment=None;previous=None;number=0
        with tempfile.TemporaryDirectory(prefix='codex-routing-') as directory:
            db=sqlite3.connect(directory+'/segments.sqlite')
            db.execute('PRAGMA cache_size=-1024')
            db.execute('CREATE TABLE result(at REAL,id TEXT,payload TEXT)')
            def save(item):
                nonlocal total,reported
                if item is None:return
                model=item['model_comparison']
                if tier_filter and tier_filter!=model['tier']:return
                if requested_filter and requested_filter!=model['requested_model']:return
                counts[model['status']]+=item['response_count'];segment_counts[model['status']]+=1
                reported+=item['response_count'] if model['reported_model'] is not None else 0
                turns.add((item['thread_id'],item['turn_id'] or item['id']))
                if model['turn_reroute']:noticed.add((item['thread_id'],item['turn_id']))
                if status is not None and model['status']!=status:return
                total+=1
                db.execute('INSERT INTO result VALUES (?,?,?)',(item['at'],item['id'],json.dumps(item)))
            try:
                for row in rows:
                    model=comparison(row,turn_notices)
                    turn=(row['thread_id'],row['turn_id'] or row['id'])
                    signature=tuple(model[k] for k in ('configured_model','requested_model','wire_requested_model','reported_model',
                        'configured_service_tier','wire_service_tier','reported_service_tier',
                        'tier_evidence_conflict','unconfirmed_reason'))
                    key=(turn,signature)
                    if key!=previous:
                        save(segment)
                        number=number+1 if previous and previous[0]==turn else 1
                        segment={'id':row['id'],'scope':'turn','thread_id':row['thread_id'],'turn_id':row['turn_id'],
                            'thread':self.queries.thread_identity(row['thread_id'],threads),'segment_index':number,
                            'first_response_at':row['at'],'at':row['at'],'response_count':0,
                            'tokens':{**{k:0 for k in FIELDS},'unknown_fields':[]},'model_comparison':model}
                        previous=key
                    segment['at']=row['at'];segment['response_count']+=1
                    for k in FIELDS:
                        if row[k] is None:
                            if k not in segment['tokens']['unknown_fields']:segment['tokens']['unknown_fields'].append(k)
                        else:segment['tokens'][k]+=row[k]
                save(segment)
                items=[json.loads(r[0]) for r in db.execute('SELECT payload FROM result ORDER BY at DESC,id LIMIT ? OFFSET ?',(limit,offset))]
            finally:rows.close();db.close()
        return {'scope':'turn','items':items,'total':total,'limit':limit,'offset':offset,
            'summary':{'turn_count':len(turns),'segment_count':sum(segment_counts.values()),
                'response_count':sum(counts.values()),'status_counts':dict(counts),'segment_status_counts':dict(segment_counts),
                'turns_with_reroute_notice':len(noticed),'model_filter_basis':'requested_model'},
            'evidence_availability':{'reported_records':reported,'unconfirmed_records':counts['unconfirmed'],
                'status':'not_reported' if not reported else 'partly_reported' if reported<sum(counts.values()) else 'reported'},
            'collector':self.store.state('collector',{})}
