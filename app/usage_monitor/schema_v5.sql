CREATE TABLE IF NOT EXISTS external_requests (
 request_key TEXT PRIMARY KEY, source_app TEXT NOT NULL, source_instance TEXT NOT NULL,
 request_id TEXT NOT NULL, usage_id TEXT NOT NULL, thread_id TEXT NOT NULL,
 account_scope TEXT NOT NULL, provider TEXT NOT NULL, response_id TEXT,
 status TEXT, response_status TEXT, error_code TEXT,
 started_at REAL, finished_at REAL, updated_at REAL NOT NULL,
 source_path TEXT, source_ordinal INTEGER,
 UNIQUE(source_instance,request_id)
);
CREATE INDEX IF NOT EXISTS external_requests_usage ON external_requests(usage_id,request_key);
