"""Dependency stamps for reconstructible report fragments, never ledger facts."""

# Epoch-day numbers, including pre-1970 dates. SQLite builds can lack floor().
UNKNOWN_DAY = -999999999


def _day(at, seconds=86400):
    value = f'(({at})/{seconds}.0)'
    whole = f'CAST({value} AS INTEGER)'
    return f'COALESCE({whole}-({value}<{whole}),{UNKNOWN_DAY})'


def _usage_changes(prefix, source=''):
    return f"""
        INSERT INTO query_days(day,revision)
            SELECT {_day(prefix+'at')},1 {source}
            ON CONFLICT(day) DO UPDATE SET revision=revision+1;
        INSERT INTO query_turns(thread_id,turn_id,revision)
            SELECT {prefix}thread_id,coalesce({prefix}turn_id,''),1 {source}
            ON CONFLICT(thread_id,turn_id) DO UPDATE SET revision=revision+1;
    """


# Extra stamps are sparse changes since installation. No ledger backfill or
# SQLite timezone functions. Current civil midnights align to 15 minutes.
BUCKET = 900


def _bucket_changes(prefix, source=''):
    at = prefix+'at'
    return f"""
        INSERT INTO query_buckets(bucket,revision)
            SELECT {_day(at, BUCKET)},1 {source}
            ON CONFLICT(bucket) DO UPDATE SET revision=revision+1;
    """


def _native_peers(row, stamp=_usage_changes):
    """Changing one candidate can attach or detach a witness on another day."""
    # GATEWAY_USAGE_ID counts only native rows compatible with BOTH hints.
    # A replacement's old values are still available before the implicit delete.
    prior = ' JOIN usage prior ON prior.id=NEW.id' if row=='prior' else ''
    return stamp('candidate.', f"""
        FROM usage candidate {prior}
        JOIN response_witnesses w ON w.response_id=candidate.response_id
        WHERE {row}.kind='response' AND candidate.kind='response'
          AND candidate.response_id={row}.response_id AND candidate.id IS NOT {row}.id
          AND json_extract(w.payload,'$.source_app') IS NULL
          AND (json_extract(w.payload,'$.thread_id_hint') IS NULL OR
               (candidate.thread_id={row}.thread_id AND candidate.thread_id=json_extract(w.payload,'$.thread_id_hint')))
          AND (json_extract(w.payload,'$.turn_id_hint') IS NULL OR
               (candidate.turn_id={row}.turn_id AND candidate.turn_id=json_extract(w.payload,'$.turn_id_hint')))
    """)


def _hinted_turn(payload,source=''):
    """Only invalidate the turn named by both native request hints.

    The same witness can enter or leave the gateway-only set when a native
    response ID is inserted, moved or removed in a different chat.
    """
    return f"""INSERT INTO query_turns(thread_id,turn_id,revision)
        SELECT t.thread_id,t.id,1 FROM turns t {source}
        WHERE t.thread_id=json_extract({payload},'$.thread_id_hint')
          AND t.id=json_extract({payload},'$.turn_id_hint')
          AND json_extract({payload},'$.source_app') IS NULL
        ON CONFLICT(thread_id,turn_id) DO UPDATE SET revision=revision+1;"""


def _hinted_usage(row):
    prior = ' JOIN usage prior ON prior.id=NEW.id' if row=='prior' else ''
    return _hinted_turn('w.payload',f"""{prior} JOIN response_witnesses w
        ON w.response_id={row}.response_id AND {row}.kind='response'
        AND (t.thread_id IS NOT {row}.thread_id OR t.id IS NOT {row}.turn_id)""")


def _changes(table, row, stamp=_usage_changes):
    fine = stamp is _bucket_changes
    if table == 'usage':
        return stamp(row+'.') + _native_peers(row, stamp) + ('' if fine else _hinted_usage(row))
    if table in ('tool_calls', 'model_activity', 'turns', 'question_replies', 'peer_checks'):
        turn = 'id' if table == 'turns' else 'turn_id'
        return f"""INSERT INTO query_turns VALUES({row}.thread_id,coalesce({row}.{turn},''),1)
            ON CONFLICT(thread_id,turn_id) DO UPDATE SET revision=revision+1;"""
    if table == 'snapshots':
        if fine:
            return ''.join(_bucket_changes('', f"FROM (SELECT {row}.at+({dt}) AS at) WHERE {row}.kind='account'")
                           for dt in (-600, 0, 600))
        # Account inference is bracketed by observations <=600 seconds apart.
        return f"""UPDATE query_days SET revision=revision+1 WHERE {row}.kind='account'
            AND day BETWEEN {_day(row+'.at-600')} AND {_day(row+'.at+600')};"""
    if table == 'threads':
        if fine:
            return f"""INSERT INTO query_buckets VALUES({UNKNOWN_DAY},1)
                ON CONFLICT(bucket) DO UPDATE SET revision=revision+1;"""
        return "UPDATE query_days SET revision=revision+1;"
    if table == 'response_witnesses':
        # Scoped keys can also contain migrated legacy payloads without usage_id.
        predicate = f"""(response_id={row}.response_id
            OR id=json_extract({row}.payload,'$.usage_id')
            OR id=CASE WHEN substr({row}.response_id,1,7)='@usage:' THEN substr({row}.response_id,8) END)"""
    else:
        predicate = f'id={row}.usage_id'
    return stamp('', 'FROM usage WHERE '+predicate) + (
        _hinted_turn(row+'.payload') if not fine and table=='response_witnesses' else '')


def initialize(store):
    """Install stamps transactionally. An existing ledger starts at revision zero."""
    with store.transaction() as db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('query_days','query_turns','query_buckets')")}
        installed = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'query_stamp_*'"))
        changed = not {'query_days','query_turns'} <= tables
        local_changed = 'query_buckets' not in tables

        def install(name,definition,*,timing_only=False,local=False):
            nonlocal changed, local_changed
            sql = f"CREATE TRIGGER {name} {definition}"
            if installed.get(name)==sql:
                return
            if local:
                local_changed = True
            elif timing_only:
                if name in installed:
                    db.execute("DELETE FROM query_cache WHERE preset IN ('throughput','completed_timing','dashboard_recent')")
            else:
                changed = True
            if name in installed:
                db.execute(f"DROP TRIGGER {name}")
            db.execute(sql)

        db.execute('CREATE TABLE IF NOT EXISTS query_days(day INTEGER PRIMARY KEY,revision INTEGER NOT NULL)')
        db.execute('''CREATE TABLE IF NOT EXISTS query_turns(thread_id TEXT,turn_id TEXT,revision INTEGER NOT NULL,
                      PRIMARY KEY(thread_id,turn_id)) WITHOUT ROWID''')
        db.execute('CREATE TABLE IF NOT EXISTS query_buckets(bucket INTEGER PRIMARY KEY,revision INTEGER NOT NULL)')
        if 'query_days' not in tables:
            db.execute(f'INSERT INTO query_days SELECT DISTINCT {_day("at")},0 FROM usage')
        for table in ('usage','usage_funding','zero_usage_decisions','included_usage_confirmations',
                      'external_requests','response_witnesses','snapshots','threads',
                      'turns','tool_calls','model_activity'):
            for operation, rows in (('insert',['NEW']),('delete',['OLD']),('update',['OLD','NEW'])):
                condition = ''
                if operation == 'update':
                    columns = [r[1] for r in db.execute(f'PRAGMA table_info({table})')]
                    if table == 'threads':
                        columns = ['id','parent_id','provider','account_scope','source']
                    condition = ' WHEN '+' OR '.join(f'OLD."{k}" IS NOT NEW."{k}"' for k in columns)
                elif table == 'threads':
                    # A brand new chat normally has no ledger rows or descendants.
                    row = rows[0]
                    condition = (f' WHEN EXISTS(SELECT 1 FROM usage WHERE thread_id={row}.id)'
                                 f' OR EXISTS(SELECT 1 FROM threads WHERE parent_id={row}.id)')
                body = ''.join(_changes(table,row) for row in rows)
                install(f'query_stamp_{table}_{operation}',
                        f'AFTER {operation} ON {table}{condition} BEGIN {body} END')
                if table not in ('turns','tool_calls','model_activity'):
                    body = ''.join(_changes(table,row,_bucket_changes) for row in rows)
                    install(f'query_stamp_local_{table}_{operation}',
                            f'AFTER {operation} ON {table}{condition} BEGIN {body} END',local=True)
        # These facts complete timing evidence without changing any billed usage.
        for table in ('question_replies','peer_checks'):
            for operation,rows in (('insert',['NEW']),('delete',['OLD']),('update',['OLD','NEW'])):
                body=''.join(_changes(table,row) for row in rows)
                install(f'query_stamp_{table}_{operation}',f"""AFTER {operation} ON {table} BEGIN
                    UPDATE data_revisions SET revision=revision+1 WHERE name='tool_calls';
                    {body} END""",timing_only=True)
        # REPLACE deletes a conflicting row silently unless recursive triggers are on.
        for prefix,stamp in (('',_usage_changes), ('local_',_bucket_changes)):
            hints = '' if prefix else _hinted_usage('prior')
            install(f'query_stamp_{prefix}usage_replace',f"""BEFORE INSERT ON usage
                WHEN EXISTS(SELECT 1 FROM usage WHERE id=NEW.id AND
                    (at IS NOT NEW.at OR thread_id IS NOT NEW.thread_id OR turn_id IS NOT NEW.turn_id
                     OR response_id IS NOT NEW.response_id OR kind IS NOT NEW.kind))
                BEGIN {stamp('', 'FROM usage WHERE id=NEW.id')} {_native_peers('prior',stamp)} {hints} END""",
                    local=bool(prefix))
        prior_hint=_hinted_turn('w.payload','JOIN response_witnesses w ON w.response_id=NEW.response_id')
        install('query_stamp_witness_replace',f"""BEFORE INSERT ON response_witnesses
                WHEN EXISTS(SELECT 1 FROM response_witnesses WHERE response_id=NEW.response_id AND payload IS NOT NEW.payload)
                BEGIN {prior_hint} END""",timing_only=True)
        if local_changed and not changed:
            db.execute("DELETE FROM query_cache WHERE preset='dashboard_day'")
        if changed:
            # Version 28 results may have missed an earlier change of ownership.
            # Replace affected derived data in the same transaction as the triggers.
            db.execute("""DELETE FROM query_cache WHERE preset IN
                ('dashboard_day','dashboard_part','dashboard_recent','usage_day','completed_timing','usage_summary','model_choices','thread_detail',
                 'throughput','response_list','model_routing','quota_analysis','quota_checkpoints')""")
