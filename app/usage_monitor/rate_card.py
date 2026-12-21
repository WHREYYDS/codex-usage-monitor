"""Historical reference prices from the bundled data, without a network updater."""
import json, os, pathlib, threading, time, re, math, tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from .recovery import history_digest
SUBSCRIPTION = 'https://learn.chatgpt.com/docs/pricing?site_locale=en'
PERSONAL = 'https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans'
API = 'https://developers.openai.com/api/docs/pricing'
DEEPSEEK = 'https://api-docs.deepseek.com/quick_start/pricing'
SOURCES = {'subscription': SUBSCRIPTION, 'personal': PERSONAL, 'api': API, 'deepseek': DEEPSEEK}
SEED = pathlib.Path(__file__).with_name('official_rate_card.json')
def price_tier(tier):
    tier=tier.strip(' ').lower() if isinstance(tier,str) else tier
    return {'default':'standard','priority':'fast',None:'standard','':'standard','auto':'standard'}.get(tier,tier)

def amount(value):
    if isinstance(value,bool):raise ValueError('invalid rate')
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError('invalid rate')
    return value

def validated_card(data):
    """Check the fields the estimator dereferences, including archived versions."""
    def positive(n):
        return type(n) in (float,int) and 0 < n < float('inf')

    def check(ok):
        if not ok:
            raise ValueError('invalid rate card')

    check(isinstance(data,dict) and isinstance(data.get('history'),list) and data['history'])
    check(isinstance(data.get('sources'),dict) and all(isinstance(data['sources'].get(k),dict) for k in SOURCES))
    check(isinstance(data.get('errors',{}),dict))
    for name in ('checked_at','updated_at'):
        check(data.get(name) is None or positive(data[name]))
    previous=-1
    for item in data['history']:
        start=item['from']
        check(type(start) in (int,float) and previous<start<float('inf'))
        previous=start
        rules=item['rules']
        check(isinstance(rules['personal']['auto_review_free'],bool))
        sub=rules['subscription']
        check(sub['rates'] and isinstance(sub['tiers'],dict))
        for row in sub['rates'].values():
            check(isinstance(row,list) and len(row)==3 and all(positive(v) for v in row))
        for tiers in sub['tiers'].values():
            for spec in tiers.values():
                credits=spec['credits']
                check(positive(spec['included']) and isinstance(credits,list) and 1<=len(credits)<=2)
                check(all(positive(v) for v in credits))
                check(len(credits)==1 or positive(sub['promotion_until']))
        check(rules['api'])
        for tiers in rules['api'].values():
            check(tiers.get('standard'))
            for tier,row in tiers.items():
                check(isinstance(row,list) and len(row)==4)
                if tier.endswith('_long') and all(v is None for v in row):
                    continue
                check(positive(row[0]) and positive(row[3]))
                check(all(v is None or positive(v) for v in row))
        for rates in rules['deepseek'].values():
            for period in ('off_peak','peak'):
                check(all(positive(rates[period][k]) for k in ('input','cached','output')))
    return data

def save(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False,encoding='utf8') as f:
        try:
            json.dump(data,f,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        finally:
            temp=pathlib.Path(f.name)
    try:os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)

class RateCard:
    def __init__(self,store):
        self.store=store
        self.path=store.path.parent/'pricing'/'rate-card.json'
        self.lock=threading.RLock()
        self.worker=None
        self.stopping=threading.Event()
        self.missing_attempts={}
        self.mirror=self.path.with_name('last-good.json')
        self.recovery=None
        self.available=True
        self.running=False
        installed=store.state('installed_rate_card')
        for file in (self.path,self.mirror,SEED):
            try:
                data=validated_card(json.loads(file.read_text(encoding='utf-8')))
                digest=history_digest(data)
                if installed and digest!=installed:
                    # A crash after the JSON rename but before the database
                    # commit can leave exactly one *newer* version on disk.
                    if (file!=self.path or len(data['history'])<2 or
                            history_digest({'history':data['history'][:-1]})!=installed):
                        continue
                self.data=data
                if file!=self.path:
                    if self.path.exists():
                        os.replace(self.path,self.path.with_name('invalid-'+str(time.time_ns())+'.json'))
                    save(self.path,data)
                    if file==self.mirror:self.recovery='last_good'
                if file!=self.mirror:
                    try:
                        if not self.mirror.exists() or self.mirror.read_bytes()!=self.path.read_bytes():
                            save(self.mirror,data)
                    except OSError:
                        self.recovery='mirror_write_failed'
                break
            except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,OverflowError):
                continue
        else:
            self.available=False
            self.recovery='missing_history'
            self.data={'history':[],'sources':{},'errors':{'storage':'rate_history_unavailable'}}
            if store.state('pricing_disabled') is not True:
                with store.transaction() as db:
                    db.execute("UPDATE data_revisions SET revision=revision+1 WHERE name='pricing_rules'")
                    store.set_state('pricing_disabled',True)
            return
        if installed!=digest or store.state('pricing_disabled'):
            with store.transaction() as db:
                db.execute("UPDATE data_revisions SET revision=revision+1 WHERE name='pricing_rules'")
                store.set_state('installed_rate_card',digest)
                store.set_state('pricing_disabled',False)
    def status(self):
        with self.lock:
            return {k:self.data.get(k) for k in ('checked_at','updated_at','errors')} | {
                'running':self.running,'sources':SOURCES,'file':str(self.path),
                'available':self.available,'recovery':self.recovery,
                'coverage_warnings':{name:v['retained_or_missing'] for name,v in self.data['sources'].items()
                                     if v.get('retained_or_missing')}}
