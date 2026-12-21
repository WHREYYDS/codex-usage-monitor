"""One event-time valuation using the ledger's billing evidence and official rates."""
from datetime import datetime, timezone
from bisect import bisect_right
import json
from pathlib import Path

from .rate_card import API, DEEPSEEK, PERSONAL, SUBSCRIPTION, RateCard, price_tier
from .common import timestamp
from .recovery import checksum, context_for

UNITS = ('allowance_reference', 'credits', 'usd')
LEGACY = {'estimated','ccusage','historical','current','subscription','api_estimated'}
PROMOTION_END = 1803888000  # 2027-03-01 00:00 America/Los_Angeles
# Official 2026 State Council holiday periods; weekends are always off-peak.
HOLIDAYS_2026 = ((101,103),(215,223),(404,406),(501,505),(619,621),(925,927),(1001,1007))
CONTEXT_POLICY = json.loads(Path(__file__).with_name('long_context_rules.json').read_text(encoding='utf-8'))
CONTEXT_THRESHOLD = CONTEXT_POLICY['threshold_input_tokens']
CONTEXT_PERIODS = [(timestamp(rule['from']), timestamp(rule.get('until')), rule)
                   for rule in CONTEXT_POLICY['rules']]


def context_rule(model, at, mode, surface, periods=CONTEXT_PERIODS):
    if not model or at is None:
        return None
    # A dated model-specific announcement takes precedence over a general policy.
    general = None
    for start, end, rule in reversed(periods):
        if (rule['surface'] != surface or mode not in rule['funding'] or at < start
                or end is not None and at >= end):
            continue
        if model in rule['models']:
            return rule
        if '*' in rule['models'] and general is None:
            general = rule
    return general


def estimate_kind(policy='official'):
    if policy != 'official' and policy not in LEGACY:
        raise ValueError('unsupported pricing policy')
    return 'official_usage_estimate'


def funding(limits):
    """Only an explicit funding record or lack of any credits can resolve the pool."""
    if not isinstance(limits,dict):return None
    window=limits.get('primary') or limits.get('secondary') or {}
    codex_window=(limits.get('limit_id')=='codex' and isinstance(window,dict)
                  and window.get('window_minutes') and window.get('resets_at'))
    if not (limits.get('plan_type') or codex_window):return None
    credits=limits.get('credits') or {}
    if credits.get('has_credits') is False and credits.get('unlimited') is not True:
        return 'included'
    return 'chatgpt'


def billing_record(db, usage_id, mode):
    if mode in ('included','credits','api','chatgpt'):
        db.execute("""INSERT INTO usage_funding VALUES (?,?) ON CONFLICT(usage_id) DO UPDATE
                   SET mode=excluded.mode WHERE usage_funding.mode='chatgpt' AND excluded.mode!='chatgpt'""",
                   (usage_id,mode))


def amount_row(unit=None, amount=None, **details):
    return dict(kind='official_usage_estimate',policy='official',unit=unit,amount=amount,
                usd=amount if unit=='usd' else None,rule_id=None,**details)


class Pricing:
    def __init__(self,store):
        self.store=store
        self.card=RateCard(store)
        self.context_error=None
        try:
            self.context_policy=context_for(store.path.parent)
        except (OSError,ValueError,KeyError,TypeError,IndexError,OverflowError):
            self.context_policy=CONTEXT_POLICY
            self.context_error='invalid_restored_context_policy'
        self.periods=[(timestamp(r['from']),timestamp(r.get('until')),r)
                      for r in self.context_policy['rules']]
        fingerprint=checksum(self.context_policy) if not self.context_error else 'unavailable'
        if self.store.state('installed_context_policy')!=fingerprint:
            with self.store.transaction() as db:
                db.execute("UPDATE data_revisions SET revision=revision+1 WHERE name='pricing_rules'")
                self.store.set_state('installed_context_policy',fingerprint)

    def rules(self):
        return self.card.data['history']

    def set_included_only(self,confirmed_at):
        """Local user's standing preference. None restores evidence-only billing."""
        with self.store.transaction() as db:
            self.store.set_state('subscription_included_only_at',confirmed_at)
            db.execute("UPDATE data_revisions SET revision=revision+1 WHERE name='pricing_rules'")

    def calculator(self,policy='official'):
        estimate_kind(policy)
        history=self.card.data['history']
        included_only=self.store.state('subscription_included_only_at')
        first={}
        for version in history:
            rules=version['rules']
            sub=rules['subscription']
            for model in sub['rates']:
                first.setdefault(('subscription',model,None),version)
            for source,table in [('subscription',sub['tiers']),('api',rules['api'])]:
                for model,tiers in table.items():
                    for tier in tiers:
                        first.setdefault((source,model,tier),version)
            for model in rules['deepseek']:
                first.setdefault(('deepseek',model,None),version)
        observations=self.store.rows("""SELECT at,json_extract(payload,'$.account.type') AS auth,
                json_extract(payload,'$.account.plan_type') AS plan,
                json_extract(payload,'$.quota.rateLimits.credits.hasCredits') AS has,
                json_extract(payload,'$.quota.rateLimits.credits.unlimited') AS unlimited
                FROM snapshots WHERE kind='account' ORDER BY at""")
        times=[r['at'] for r in observations]
        def included_near(at):
            if at is None:return False
            i=bisect_right(times,at)
            if not 0<i<len(times) or times[i]-times[i-1]>600:return False
            left,right=observations[i-1:i+1]
            return left['plan']==right['plan'] and bool(left['plan']) and all(
                v['auth']=='chatgpt' and v['has']==0 and v['unlimited']==0 for v in (left,right))
        def calculate(row):
            if row.get('user_assumed_zero'):
                return amount_row('zero',0,pricing_basis='user_assumed_zero')
            if not history:
                return amount_row(reason='rate_history_unavailable')
            at=row.get('at')
            version=next((v for v in reversed(history) if at is not None and v['from']<=at),history[0])
            rules=version['rules']
            model=row.get('observed_model') or row.get('configured_model')
            raw_tier=row.get('service_tier')
            tier=price_tier(raw_tier)
            mode=row.get('funding_mode')
            provider=row.get('provider')
            upstream=row.get('upstream') or ''
            if not mode:
                if upstream.startswith('https://api.openai.com/') or provider in ('api_key','openai_api','deepseek'):
                    mode='api'
                elif provider=='chatgpt_subscription' or upstream.startswith('https://chatgpt.com/backend-api/') or upstream=='OpenAI Responses (ChatGPT plan usage)':
                    mode='chatgpt'
            inferred=mode=='chatgpt' and included_near(at)
            if inferred:mode='included'
            confirmed_at=row.get('included_confirmed_at')
            confirmed=(confirmed_at is not None and at is not None and at<=confirmed_at
                       and mode in (None,'chatgpt') and provider in ('openai','chatgpt_subscription')
                       and (not upstream or mode=='chatgpt'))
            if confirmed:mode='included'
            use_preference=(included_only is not None and (
                mode=='chatgpt' or (mode is None and provider=='openai' and not upstream
                                    and row.get('has_session_account'))))
            if use_preference:mode='included'
            detail={'pool_from_account_snapshots':inferred,'pricing_model':model,'funding_mode':mode,'tier':tier,'rate_card_at':version['from'],
                    'historical_rate_confirmed':False,'assumed_standard':tier=='standard' and
                    (raw_tier or '').strip(' ').lower() not in ('default','standard')}
            detail['rate_time_basis']=('missing_date' if at is None else
                'earliest_reference' if at<history[0]['from'] else 'event_time_snapshot')
            if confirmed:
                detail.update(pool_confirmed_by_user_at=confirmed_at,subscription_evidence=row['included_source_basis'])
            if use_preference:
                detail['included_only_preference_at']=included_only
            def initial_quote(source,key=None):
                # Fill only a model's first publication gap. Never roll a later
                # price change or relisting back into a dated rate card.
                new=first.get((source,model,key))
                if at is None or not new or new['from']<=version['from']:return None
                detail['price_backfill_at']=max(detail.get('price_backfill_at',0),new['from'])
                detail['rate_time_basis']='first_published_reference'
                return new['rules'][source]
            def unknown(reason):return amount_row(reason=reason,**detail)
            if mode in ('chatgpt','included','credits') and rules['personal']['auto_review_free'] and (
                    model=='codex-auto-review' or row.get('configured_model')=='codex-auto-review'):
                return amount_row('zero',0,source=PERSONAL,pricing_basis='free_auto_review',**detail)
            inp=row.get('input_tokens')
            long_request=inp is not None and inp>self.context_policy['threshold_input_tokens']
            lc=None
            if long_request and provider!='deepseek':
                surface='api' if mode=='api' else 'external' if row.get('application_source') else 'codex'
                if self.context_error:return unknown('historical_long_context_unconfirmed')
                lc=context_rule(model,at,mode,surface,self.periods)
                detail['long_context']=lc or {'basis':'unconfirmed','surface':surface}
            if mode not in ('included','credits','api','chatgpt'):
                return unknown('unknown_billing_source')
            inp,cached,out=(row.get(k) for k in ('input_tokens','cached_input_tokens','output_tokens'))
            if None in (inp,cached,out):return unknown('missing_token_breakdown')
            if cached>inp:return unknown('cache_components_exceed_input')
            if mode!='api':
                card=rules['subscription']
                if long_request and lc is None:
                    return unknown('historical_long_context_unconfirmed')
                prices=card['rates'].get(model)
                if prices is None:
                    published=initial_quote('subscription')
                    if published:prices=published['rates'][model]
                multiplier=1
                if tier!='standard':
                    tiers=card['tiers'].get(model,{}).get(tier)
                    if not tiers:
                        published=initial_quote('subscription',tier)
                        if published:
                            card=published
                            tiers=card['tiers'][model][tier]
                    if not tiers:return unknown('unpriced_service_tier')
                    if mode=='credits' and len(tiers['credits'])>1 and at is None:return unknown('missing_date')
                    after_promo=len(tiers['credits'])>1 and at is not None and at>=card['promotion_until']
                    multiplier=tiers['included'] if mode=='included' else tiers['credits'][-1 if after_promo else 0]
                if mode=='chatgpt':return unknown('unknown_subscription_pool')
                if model=='gpt-5.6-sol' and (at is None or at<history[0]['from']):
                    return unknown('historical_promotion_unconfirmed')
                unit='credits' if mode=='credits' else 'allowance_reference'
                # Included allowances have no published absolute debit per token.
                # Show a reference index at Standard credit weights and the included multiplier.
                uncached_units=(inp-cached)*(lc['input'] if lc else 1)
                cached_units=cached*(lc['cached_input'] if lc else 1)
                output_units=out*(lc['output'] if lc else 1)
                per_million=(uncached_units*prices[0]+cached_units*prices[1]+output_units*prices[2]
                             if prices else None)
                standard=rules['api'].get(model,{}).get('standard')
                if not standard:
                    published=initial_quote('api','standard')
                    if published:standard=published[model]['standard']
                reference_usd=None
                if standard:
                    # Revalue the same subscription token buckets and speed multiplier.
                    # A cache write is ordinary input here, and reasoning is already in output.
                    buckets=((uncached_units,standard[0]),(cached_units,standard[1]),(output_units,standard[3]))
                    if all(not count or rate is not None for count,rate in buckets):
                        reference_usd=sum(count*(rate or 0) for count,rate in buckets)*multiplier/1e6
                if prices is None:
                    if mode=='included' and reference_usd is not None:
                        return amount_row(reference_usd=reference_usd,reason='no_official_rate',
                                          pricing_basis='official_subscription',multiplier=multiplier,
                                          reference_only=True,source=API,**detail)
                    return unknown('no_official_rate')
                if mode=='included':
                    # Same dated token buckets and long-context policy, varying only speed.
                    detail['standard_allowance_reference']=per_million/1e6
                return amount_row(unit,per_million*multiplier/1e6,source=SUBSCRIPTION,
                                  reference_usd=reference_usd,pricing_basis='official_subscription',
                                  multiplier=multiplier,**detail)
            if provider=='deepseek':
                quote=rules['deepseek'].get(model) or (initial_quote('deepseek') or {}).get(model)
                if not quote:return unknown('no_official_rate')
                if at is None:return unknown('missing_date')
                dt=datetime.fromtimestamp(at,timezone.utc)
                peak=dt.weekday()<5 and (1<=dt.hour<4 or 6<=dt.hour<10)
                if peak and dt.year!=2026:return unknown('holiday_schedule_unknown')
                holiday=any(a<=dt.month*100+dt.day<=b for a,b in HOLIDAYS_2026)
                rates=quote['peak' if peak and not holiday else 'off_peak']
                value=(inp-cached)*rates['input']+cached*rates['cached']+out*rates['output']
                return amount_row('usd',value/1e6,source=DEEPSEEK,pricing_basis='official_api',**detail)
            api=rules['api'].get(model,{})
            if tier not in api and not (tier=='ultrafast' and 'ultrafast promotion' in api):
                published=initial_quote('api',tier)
                if published:api=published[model]
            if not api:return unknown('no_official_rate')
            if tier=='ultrafast' and 'ultrafast promotion' in api:
                if at is None:return unknown('missing_date')
                tier='ultrafast promotion' if at<PROMOTION_END else 'ultrafast list'
            prices=api.get(tier)
            if not prices:return unknown('unpriced_service_tier')
            if model=='gpt-5.6-sol' and (at is None or at<history[0]['from']):
                return unknown('historical_promotion_unconfirmed')
            writes=row.get('cache_write_input_tokens')
            if writes is None:return unknown('missing_cache_write_count')
            if cached+writes>inp:return unknown('cache_components_exceed_input')
            if long_request:
                if at is not None and at>=version['from'] and not api.get(tier+'_long'):
                    published=first.get(('api',model,tier+'_long'))
                    if published and published['rules']['api'][model].get(tier)==prices:
                        future=initial_quote('api',tier+'_long')
                        if future:api=future[model]
                if at is not None and at>=version['from'] and api.get(tier+'_long'):
                    prices=api[tier+'_long']
                    detail['long_context']={'basis':'rate_card','from':detail.get('price_backfill_at',version['from']),'source':API,
                        **{key:long/base for key,base,long in zip(('input','cached_input','cache_write','output'),api[tier],prices)
                           if base and long is not None}}
                elif lc and at<history[0]['from']:
                    prices=[None if value is None else value*lc[key] for key,value in
                            zip(('input','cached_input','cache_write','output'),prices)]
                else:
                    detail['long_context']={'basis':'unconfirmed','surface':'api'}
                    return unknown('historical_long_context_unconfirmed')
            value=0
            for count,price in zip((inp-cached-writes,cached,writes,out),prices,strict=True):
                if count and price is None:return unknown('no_official_rate')
                value+=count*(price or 0)
            return amount_row('usd',value/1e6,source=API,pricing_basis='official_api',**detail)
        return calculate
