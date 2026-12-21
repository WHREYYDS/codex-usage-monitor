import json,hashlib, pathlib, math
from pathlib import Path
ASSETS=("pricing/rate-card.json","pricing/long-context-rules.json")
DEFAULT_CONTEXT=Path(__file__).with_name("long_context_rules.json")
def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')

def checksum(value):
    return hashlib.sha256(canonical(value)).hexdigest()

def history_digest(card):
    # Compatible with the digest saved by the monitor before bundled backups.
    return hashlib.sha256(json.dumps(card['history'], sort_keys=True).encode()).hexdigest()

def validate_context(data):
    from .common import timestamp
    if not isinstance(data, dict) or type(data.get('threshold_input_tokens')) is not int or data['threshold_input_tokens'] <= 0:
        raise ValueError('invalid long-context threshold')
    if not isinstance(data.get('rules'), list) or not data['rules']:
        raise ValueError('missing long-context rules')
    for rule in data['rules']:
        start, end = timestamp(rule['from']), timestamp(rule.get('until'))
        if start is None or (end is not None and end <= start):
            raise ValueError('invalid policy dates')
        for key in ('models', 'funding'):
            if not isinstance(rule[key], list) or not rule[key] or not all(isinstance(x,str) for x in rule[key]):
                raise ValueError('invalid policy scope')
        keys = ['input', 'cached_input', 'output']
        if rule['surface'] == 'api':
            keys.append('cache_write')
        if not rule['id'] or any(type(rule[k]) not in (float, int) or not 0 < rule[k] < float('inf') for k in keys):
            raise ValueError('invalid policy multiplier')
    return data

def context_for(directory):
    path = Path(directory)/ASSETS[1]
    if not path.exists():
        path = DEFAULT_CONTEXT
    return validate_context(json.loads(path.read_text(encoding='utf-8')))
