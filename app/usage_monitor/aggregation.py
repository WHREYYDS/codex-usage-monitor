"""Bounded aggregate state; response bodies are never retained for reports."""
import collections
import json
import sqlite3
import tempfile
from decimal import Decimal
from .common import FIELDS
from .pricing import estimate_kind
from .query_cache import interruptible


def add_totals(target,source):
    for key,value in source.items():
        if isinstance(value,dict):
            add_totals(target.setdefault(key,{}),value)
        elif key=='unknown' and isinstance(value,list):
            target[key].extend(k for k in value if k not in target[key])
        elif isinstance(value,str):
            # Decimal amount or reference USD, kept as text in SQLite.
            target[key]=str(Decimal(target.get(key,'0'))+Decimal(value))
        else:
            target[key]=target.get(key,0)+value


class Accumulator:
    def __init__(self,state=None):
        self.data=state or {"count":0,"tokens":{k:0 for k in FIELDS},"unknown":[],
                           "priced":0,"unpriced":0,"kinds":{},"unpriced_reasons":{},
                           "cache_hit_known":{"input_tokens":0,"cached_input_tokens":0,"included_records":0}}

    def add(self,row,cost):
        d=self.data;d["count"]+=1
        for k in FIELDS:
            d["tokens"][k]+=row[k] or 0
            if row[k] is None and k not in d["unknown"]:d["unknown"].append(k)
        if row['input_tokens'] is not None and row['cached_input_tokens'] is not None:
            known=d['cache_hit_known'];known['included_records']+=1
            known['input_tokens']+=row['input_tokens'];known['cached_input_tokens']+=row['cached_input_tokens']
        d["kinds"][row["kind"]]=d["kinds"].get(row["kind"],0)+1
        if row.get('user_assumed_zero'):
            d['user_zero_records']=d.get('user_zero_records',0)+1
        if cost.get('long_context', {}).get('basis') == 'unconfirmed':
            d['unconfirmed_long_context_records'] = d.get('unconfirmed_long_context_records', 0) + 1
        unit=cost.get('unit')
        amount=cost.get('amount')
        if unit=='allowance_reference' and amount is not None:
            speed=d.setdefault('included_speed',{'priced':0,'assumed':0,'accelerated':0,'multipliers':{}})
            speed['priced']+=1
            if cost.get('assumed_standard'):speed['assumed']+=1
            base=cost.get('standard_allowance_reference')
            multiplier=cost.get('multiplier')
            if base is not None and multiplier is not None and multiplier>1:
                speed['accelerated']+=1
                key=str(multiplier)
                speed['multipliers'][key]=speed['multipliers'].get(key,0)+1
                for field,value in (('accelerated_reference',amount),('same_usage_at_standard',base)):
                    speed[field]=str(Decimal(speed.get(field,'0'))+Decimal(str(value)))
        reference = amount if unit in ('usd','zero') else cost.get('reference_usd')
        if reference is not None:
            d['reference_usd'] = str(Decimal(d.get('reference_usd','0')) + Decimal(str(reference)))
            d['reference_records'] = d.get('reference_records',0) + 1
        source=row.get('application_source') or 'Codex'
        part=d.setdefault('sources',{}).setdefault(source,{'amounts':{},'priced':0,'unknown':0,'zero':0,'free':0})
        if reference is not None:
            part['reference_usd']=str(Decimal(part.get('reference_usd','0'))+Decimal(str(reference)))
            part['reference_records']=part.get('reference_records',0)+1
        basis=cost.get('rate_time_basis')
        if basis:
            time_bases=d.setdefault('rate_time_bases',{})
            time_bases[basis]=time_bases.get(basis,0)+1
        if amount is None:
            part['unknown']+=1
            d['unpriced']+=1
            reason=cost.get('reason','unavailable')
            d['unpriced_reasons'][reason]=d['unpriced_reasons'].get(reason,0)+1
        else:
            d['priced']+=1
            part['priced']+=1
            part['zero']+=bool(row.get('user_assumed_zero'))
            part['free']+=cost.get('pricing_basis')=='free_auto_review'
            if unit!='zero':
                for totals in (part['amounts'],d.setdefault('amounts',{})):
                    totals[unit]=str(Decimal(totals.get(unit,'0'))+Decimal(str(amount)))

    def merge(self,other):
        """Merge unrounded, already priced records. Never infer missing counters."""
        add_totals(self.data,other)

    def result(self,pricing='official'):
        d=self.data;tokens={**d["tokens"],"unknown_fields":[k for k in FIELDS if k in d["unknown"]]}
        speed=d.get('included_speed')
        comparison=None
        if speed:
            reference=Decimal(speed.get('accelerated_reference','0'))
            standard=Decimal(speed.get('same_usage_at_standard','0'))
            comparison={'priced_records':speed['priced'],'assumed_standard_records':speed['assumed'],
                'accelerated_records':speed['accelerated'],
                'multipliers':sorted({float(v) for v in speed['multipliers']}),
                'accelerated_reference':float(reference),'same_usage_at_standard':float(standard),
                'extra_reference':float(reference-standard)}
        tokens["cache_hit_percent"]=(100*tokens["cached_input_tokens"]/tokens["input_tokens"]
            if tokens["input_tokens"] and not any(k in d["unknown"] for k in ("input_tokens","cached_input_tokens")) else None)
        known=d['cache_hit_known']
        tokens['cache_hit_known']={**known,
            'percent':100*known['cached_input_tokens']/known['input_tokens'] if known['input_tokens'] else None,
            'excluded_records':d['count']-known['included_records'],'total_records':d['count'],
            'coverage_percent':round(100*known['included_records']/d['count'],2) if d['count'] else None}
        amounts={unit:float(value) for unit,value in d.get('amounts',{}).items()}
        sources=[{'source':name,'amounts':{k:float(v) for k,v in part['amounts'].items()},
                  'reference_usd':float(part['reference_usd']) if 'reference_usd' in part else None,
                  'reference_unpriced_records':part['priced']+part['unknown']-part.get('reference_records',0),
                  'priced_records':part['priced'],'unpriced_records':part['unknown'],
                  'user_zero_records':part['zero'],'free_reviews':part['free']}
                 for name,part in sorted(d.get('sources',{}).items())]
        status=('no_records' if not d['count'] else 'complete_estimate' if not d['unpriced']
                else 'partial_estimate' if d['priced'] else 'unpriced')
        return {'response_count':d['count'],'tokens':tokens,'record_sources':dict(d['kinds']),
                'cost':{'kind':estimate_kind(pricing),'policy':'official','status':status,'amounts':amounts,
                        'included_speed':comparison,
                        'reference_usd':float(d['reference_usd']) if 'reference_usd' in d else None,
                        'reference_unpriced_records':d['count']-d.get('reference_records',0),
                        'rate_time_bases':d.get('rate_time_bases',{}),
                        'unconfirmed_long_context_records':d.get('unconfirmed_long_context_records',0),
                        'sources':sources,'user_zero_records':d.get('user_zero_records',0),
                        'usd':amounts.get('usd') if not d['unpriced'] and len(amounts)==1 else None,
                        'known_usd_subtotal':amounts.get('usd'),'priced_records':d['priced'],
                        'unpriced_records':d['unpriced'],'unpriced_reasons':d['unpriced_reasons']}}


class GroupSpool:
    def __init__(self,max_groups):
        self.temp=tempfile.TemporaryDirectory(prefix="codex-usage-groups-")
        self.db=sqlite3.connect(self.temp.name+"/groups.sqlite")
        self.db.execute("PRAGMA cache_size=-1024")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.execute("CREATE TABLE groups(key TEXT PRIMARY KEY,sort_key TEXT,data TEXT)")
        self.cache=collections.OrderedDict();self.max_groups=max_groups

    def save(self,key,acc):
        self.db.execute("INSERT OR REPLACE INTO groups VALUES (?,?,?)",
                        (key,str(json.loads(key)),json.dumps(acc.data)))

    def merge(self,key,subtotal):
        encoded=json.dumps(key,ensure_ascii=False)
        acc=self.cache.pop(encoded,None)
        if acc is None:
            stored=self.db.execute("SELECT data FROM groups WHERE key=?",(encoded,)).fetchone()
            acc=Accumulator(json.loads(stored[0]) if stored else None)
        acc.merge(subtotal)
        self.cache[encoded]=acc
        if len(self.cache)>self.max_groups:
            k,a=self.cache.popitem(last=False);self.save(k,a)

    def page(self,limit,offset,pricing='official'):
        for key,acc in self.cache.items():self.save(key,acc)
        self.cache.clear()
        total=self.db.execute("SELECT count(*) FROM groups").fetchone()[0]
        with interruptible(self.db):
            rows=self.db.execute("SELECT key,data FROM groups ORDER BY sort_key,key LIMIT ? OFFSET ?",(limit,offset))
            return [{"key":json.loads(k),**Accumulator(json.loads(data)).result(pricing)} for k,data in rows],total

    def close(self):
        self.db.close();self.temp.cleanup()
