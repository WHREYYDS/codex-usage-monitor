"""Recorded request settings for reporting. Pricing assumptions are applied separately."""

# Stable public keys. Do not turn a missing or automatic setting into an observed Standard.
ALIASES={'default':'standard','standard':'standard','priority':'fast','fast':'fast',
         'ultrafast':'ultrafast','auto':'auto','batch':'batch','flex':'flex','unknown':'unknown'}
TIER_KEYS=tuple(dict.fromkeys((*ALIASES.values(),'other')))


def tier_key(value):
    raw=value.strip(' ').lower() if isinstance(value,str) else ''
    return ALIASES.get(raw,'other') if raw else 'unknown'


def tier_sql(column='u.service_tier'):
    """Same normalization in SQL. The column must be an internal, constant identifier."""
    if column not in ('u.service_tier','service_tier'):
        raise ValueError('unsupported tier column')
    pairs=' '.join(f"WHEN '{raw}' THEN '{key}'" for raw,key in ALIASES.items())
    return f"(CASE lower(trim(coalesce({column},''))) WHEN '' THEN 'unknown' {pairs} ELSE 'other' END)"
