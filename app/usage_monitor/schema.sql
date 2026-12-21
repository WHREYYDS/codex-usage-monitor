CREATE TABLE IF NOT EXISTS threads (
 id TEXT PRIMARY KEY, session_id TEXT, parent_id TEXT, forked_from_id TEXT,
 title TEXT, cwd TEXT, provider TEXT, account_scope TEXT, configured_model TEXT,
 source TEXT, created_at REAL, updated_at REAL, archived INTEGER DEFAULT 0,
 desktop_project_id TEXT, official_project_id TEXT, metadata_source TEXT
);
CREATE TABLE IF NOT EXISTS sources (
 path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, head_hash TEXT,
 offset INTEGER NOT NULL DEFAULT 0, line INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT '{}', last_seen REAL, error TEXT,
 available INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS usage (
 id TEXT PRIMARY KEY, response_id TEXT, thread_id TEXT NOT NULL, turn_id TEXT,
 at REAL, configured_model TEXT, observed_model TEXT, model_basis TEXT,
 service_tier TEXT, kind TEXT NOT NULL, counter_key TEXT,
 input_tokens INTEGER, cached_input_tokens INTEGER, cache_write_input_tokens INTEGER,
 output_tokens INTEGER, reasoning_output_tokens INTEGER, total_tokens INTEGER,
 source_path TEXT, source_ordinal INTEGER
);
CREATE INDEX IF NOT EXISTS usage_thread_at ON usage(thread_id, at);
CREATE INDEX IF NOT EXISTS usage_model_at ON usage(configured_model, at);
CREATE INDEX IF NOT EXISTS usage_counter ON usage(counter_key);
CREATE TABLE IF NOT EXISTS counter_snapshots (
 thread_id TEXT PRIMARY KEY, at REAL NOT NULL, totals TEXT NOT NULL,
 usage_id TEXT, source_path TEXT
);
CREATE TABLE IF NOT EXISTS turns (
 id TEXT NOT NULL, thread_id TEXT NOT NULL, started_at REAL, completed_at REAL,
 status TEXT, PRIMARY KEY(thread_id,id)
);
CREATE TABLE IF NOT EXISTS projects (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, roots TEXT NOT NULL DEFAULT '[]',
 source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assignments (
 thread_id TEXT NOT NULL, effective_from REAL NOT NULL, project_id TEXT,
 basis TEXT NOT NULL, PRIMARY KEY(thread_id,effective_from)
);
CREATE TABLE IF NOT EXISTS project_changes (
 id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, old_project_id TEXT,
 new_project_id TEXT, observed_at REAL NOT NULL, resolved_at REAL, resolution TEXT
);
CREATE TABLE IF NOT EXISTS pricing_rules (
 id TEXT PRIMARY KEY, model TEXT NOT NULL, effective_from REAL NOT NULL,
 rule TEXT NOT NULL, UNIQUE(model,effective_from)
);
CREATE TABLE IF NOT EXISTS snapshots (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshots_kind_at ON snapshots(kind,at);
CREATE TABLE IF NOT EXISTS issues (
 id TEXT PRIMARY KEY, source_path TEXT, source_line INTEGER, code TEXT NOT NULL,
 detail TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY,value TEXT NOT NULL);
