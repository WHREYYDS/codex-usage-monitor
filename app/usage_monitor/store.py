import json
import pathlib
import sqlite3
import threading
import time
from contextlib import contextmanager,closing
from .common import digest
from .limits import ResourceLimits


class Store:
    def __init__(self, path, limits=None):
        self.path = pathlib.Path(path)
        self.limits=limits or ResourceLimits()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.read_context=threading.local()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute(f"PRAGMA cache_size=-{self.limits.query_sqlite_cache_kib}")
        self.db.execute("PRAGMA temp_store=FILE")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4, 5, 6):
            raise RuntimeError(f"Unsupported monitor database version {version}")
        self.migration_backup=None
        if version in (1,2,3,4,5):
            self.migration_backup=self.path.with_name(self.path.stem+f".before-v6-{time.time_ns()}.sqlite")
            with closing(sqlite3.connect(self.migration_backup)) as backup:self.db.backup(backup)
        if version<2:
            schema=pathlib.Path(__file__).with_name("schema.sql").read_text(encoding='utf-8')
            schema+=pathlib.Path(__file__).with_name("schema_v2.sql").read_text(encoding='utf-8')
            try:
                self.db.executescript("BEGIN IMMEDIATE;\n"+schema)
                for table in ("usage","threads","turns","counter_snapshots","assignments","projects",
                              "project_changes","pricing_rules","snapshots","speed_intervals","speed_daily"):
                    self.db.execute("INSERT OR IGNORE INTO data_revisions(name) VALUES (?)",(table,))
                    columns=[r[1] for r in self.db.execute(f'PRAGMA table_info({table})')]
                    changed=" OR ".join(f'OLD."{k}" IS NOT NEW."{k}"' for k in columns)
                    for operation in ("INSERT","UPDATE","DELETE"):
                        condition=f"WHEN {changed}" if operation=="UPDATE" else ""
                        self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{operation.lower()}
                            AFTER {operation} ON {table} {condition} BEGIN
                            UPDATE data_revisions SET revision=revision+1 WHERE name='{table}'; END""")
                self.db.execute("PRAGMA user_version=2");self.db.commit()
            except BaseException:
                self.db.rollback();raise
        if version<3:
            try:
                self.db.executescript('BEGIN IMMEDIATE;\n'+pathlib.Path(__file__).with_name('schema_v3.sql').read_text(encoding='utf-8'))
                self.db.execute("INSERT OR IGNORE INTO data_revisions(name) VALUES ('response_witnesses')")
                for operation in ('INSERT','UPDATE','DELETE'):
                    condition='WHEN OLD.payload IS NOT NEW.payload' if operation=='UPDATE' else ''
                    self.db.execute(f"CREATE TRIGGER IF NOT EXISTS revision_response_witnesses_{operation.lower()} AFTER {operation} ON response_witnesses {condition} BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='response_witnesses'; END")
                self.db.execute('PRAGMA user_version=3');self.db.commit()
            except BaseException:self.db.rollback();raise
        if version<4:
            try:
                self.db.executescript('BEGIN IMMEDIATE;\n'+pathlib.Path(__file__).with_name('schema_v4.sql').read_text(encoding='utf-8'))
                for table in ('tool_calls','model_activity'):
                    self.db.execute('INSERT OR IGNORE INTO data_revisions(name) VALUES (?)',(table,))
                    columns=[r[1] for r in self.db.execute(f'PRAGMA table_info({table})')]
                    changed=' OR '.join(f'OLD."{k}" IS NOT NEW."{k}"' for k in columns)
                    for operation in ('INSERT','UPDATE','DELETE'):
                        condition=f'WHEN {changed}' if operation=='UPDATE' else ''
                        self.db.execute(f"CREATE TRIGGER IF NOT EXISTS revision_{table}_{operation.lower()} AFTER {operation} ON {table} {condition} BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='{table}'; END")
                self.db.execute('PRAGMA user_version=4');self.db.commit()
            except BaseException:self.db.rollback();raise
        if version<5:
            try:
                self.db.executescript('BEGIN IMMEDIATE;\n'+pathlib.Path(__file__).with_name('schema_v5.sql').read_text(encoding='utf-8'))
                self.db.execute("INSERT OR IGNORE INTO data_revisions(name) VALUES ('external_requests')")
                for operation in ('INSERT','UPDATE','DELETE'):
                    columns=[r[1] for r in self.db.execute('PRAGMA table_info(external_requests)')]
                    changed=' OR '.join(f'OLD."{k}" IS NOT NEW."{k}"' for k in columns)
                    condition=f'WHEN {changed}' if operation=='UPDATE' else ''
                    self.db.execute(f"CREATE TRIGGER IF NOT EXISTS revision_external_requests_{operation.lower()} AFTER {operation} ON external_requests {condition} BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='external_requests'; END")
                self.db.execute('PRAGMA user_version=5');self.db.commit()
            except BaseException:self.db.rollback();raise
        if version<6:
            try:
                self.db.executescript('BEGIN IMMEDIATE;\n'+pathlib.Path(__file__).with_name('schema_v6.sql').read_text(encoding='utf-8'))
                self.db.execute('PRAGMA user_version=6');self.db.commit()
            except BaseException:self.db.rollback();raise

        # Additive metadata kept apart from observed token counters.
        self.db.executescript("""CREATE TABLE IF NOT EXISTS usage_funding(
            usage_id TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('included','credits','api','chatgpt')));
            CREATE TRIGGER IF NOT EXISTS funding_insert AFTER INSERT ON usage_funding BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
            CREATE TRIGGER IF NOT EXISTS funding_update AFTER UPDATE ON usage_funding BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
            CREATE TRIGGER IF NOT EXISTS funding_delete AFTER DELETE ON usage_funding BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
            CREATE TABLE IF NOT EXISTS included_usage_confirmations (
                usage_id TEXT PRIMARY KEY, confirmed_at REAL NOT NULL,
                source_basis TEXT NOT NULL CHECK(source_basis IN ('subscription_request','session_account','same_turn')));
            CREATE TRIGGER IF NOT EXISTS included_confirmation_insert AFTER INSERT ON included_usage_confirmations BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
            CREATE TRIGGER IF NOT EXISTS included_confirmation_delete AFTER DELETE ON included_usage_confirmations BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
            CREATE TRIGGER IF NOT EXISTS included_confirmation_update AFTER UPDATE ON included_usage_confirmations BEGIN
                UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;""")
        # Additive indexes and dictionary, compatible with a running v6 writer.
        self.db.executescript("""
            CREATE INDEX IF NOT EXISTS usage_time_id ON usage(at,id);
            CREATE INDEX IF NOT EXISTS witness_time_id ON response_witnesses(observed_at,response_id);
            CREATE INDEX IF NOT EXISTS witness_native_turn ON response_witnesses(
              json_extract(payload,'$.thread_id_hint'),json_extract(payload,'$.turn_id_hint')
            ) WHERE json_extract(payload,'$.source_app') IS NULL
                AND json_extract(payload,'$.thread_id_hint') IS NOT NULL
                AND json_extract(payload,'$.turn_id_hint') IS NOT NULL;
            CREATE INDEX IF NOT EXISTS active_source_lookup ON sources(
              json_extract(state,'$.root.id'), json_extract(state,'$.turn_id'),
              json_extract(state,'$.mtime_ns') DESC
            ) WHERE available=1;
            CREATE TABLE IF NOT EXISTS account_series(
              digest TEXT PRIMARY KEY, payload TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS question_replies(
              thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, call_id TEXT NOT NULL,
              replied_at REAL NOT NULL, PRIMARY KEY(thread_id,turn_id,call_id)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS peer_checks(
              thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, call_id TEXT NOT NULL,
              peer_key TEXT, progress TEXT, response_id TEXT, unchanged INTEGER NOT NULL,
              PRIMARY KEY(thread_id,turn_id,call_id)
            ) WITHOUT ROWID;
        """)

    @contextmanager
    def transaction(self):
        with self.lock:
            if self.db.in_transaction:
                yield self.db
            else:
                with self.db:
                    yield self.db

    def rows(self, query, params=()):
        conn=getattr(self.read_context,"connection",None)
        if conn is not None:return [dict(r) for r in conn.execute(query,params).fetchall()]
        with self.lock:
            return [dict(r) for r in self.db.execute(query, params).fetchall()]

    def one(self, query, params=()):
        rows = self.rows(query, params)
        return rows[0] if rows else None

    def iter_rows(self, query, params=()):
        """A separate bounded read connection avoids holding the writer lock."""
        conn=getattr(self.read_context,"connection",None)
        owned=conn is None
        if owned:conn=self._reader()
        try:
            cursor=conn.execute(query,params)
            while rows:=cursor.fetchmany(self.limits.query_batch_rows):
                for row in rows:yield dict(row)
        finally:
            if owned:conn.close()

    def _reader(self):
        conn=sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
        conn.row_factory=sqlite3.Row
        conn.execute(f"PRAGMA cache_size=-{self.limits.query_sqlite_cache_kib}")
        conn.execute("PRAGMA temp_store=FILE")
        return conn

    @contextmanager
    def read_snapshot(self):
        if getattr(self.read_context,"connection",None) is not None:
            yield;return
        conn=self._reader();conn.execute("BEGIN")
        self.read_context.connection=conn
        try:yield
        finally:
            self.read_context.connection=None;conn.rollback();conn.close()

    def release_cache(self):
        with self.lock:
            self.db.execute("PRAGMA shrink_memory")

    def state(self, key, default=None):
        row = self.one("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_state(self, key, value):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))

    def issue(self, source, line, code, detail):
        now = time.time()
        with self.transaction() as db:
            db.execute("""INSERT INTO issues VALUES (?,?,?,?,?,?,?) ON CONFLICT(id)
                       DO UPDATE SET detail=excluded.detail,last_seen=excluded.last_seen""",
                       (digest([source,line,code]), source, line, code, detail, now, now))

    def snapshot(self, kind, value, at=None):
        with self.transaction() as db:
            if kind=='account' and isinstance(value,dict) and isinstance(value.get('daily_usage'),list):
                value=dict(value)
                series=value.pop('daily_usage')
                key=digest(series)
                db.execute("INSERT OR IGNORE INTO account_series VALUES(?,?)",
                           (key,json.dumps(series,separators=(',',':'))))
                value['daily_usage_key']=key
            db.execute("INSERT INTO snapshots(kind,at,payload) VALUES (?,?,?)",
                       (kind, at if at is not None else time.time(), json.dumps(value)))

    def account_payloads(self,rows):
        """Expand new dictionary references and old inline snapshots, once per series/page."""
        series={}
        for row in rows:
            value=json.loads(row['payload'])
            key=value.pop('daily_usage_key',None)
            if key is not None:
                if key not in series:
                    found=self.one('SELECT payload FROM account_series WHERE digest=?',(key,))
                    series[key]=json.loads(found['payload']) if found else None
                value['daily_usage']=series[key]
            yield value

    def latest_daily_usage(self):
        row=self.one("""SELECT at,payload FROM snapshots WHERE kind='account'
            AND (json_type(payload,'$.daily_usage')='array' OR json_type(payload,'$.daily_usage_key')='text')
            ORDER BY at DESC,id DESC LIMIT 1""")
        if not row:return None,[]
        return row['at'],next(self.account_payloads([row])).get('daily_usage') or []

    def backup(self, destination):
        with self.lock, closing(sqlite3.connect(destination)) as target:
            self.db.backup(target)

    def close(self):
        with self.lock:
            self.db.close()
