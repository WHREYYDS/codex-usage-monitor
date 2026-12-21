CREATE TABLE IF NOT EXISTS data_revisions (
 name TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS query_cache (
 key TEXT PRIMARY KEY, preset TEXT NOT NULL, params TEXT NOT NULL,
 revision TEXT NOT NULL, payload TEXT NOT NULL, bytes INTEGER NOT NULL,
 created_at REAL NOT NULL, last_used REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS query_cache_lru ON query_cache(last_used);
CREATE TABLE IF NOT EXISTS speed_intervals (
 id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, message_id TEXT, configured_model TEXT,
 tokenizer TEXT, started_at REAL NOT NULL, ended_at REAL NOT NULL,
 duration_seconds REAL NOT NULL, sample_count INTEGER NOT NULL,
 visible_characters INTEGER NOT NULL, visible_tokens INTEGER,
 measurable INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
 end_reason TEXT, detail_dropped INTEGER NOT NULL DEFAULT 0,
 rolled_up INTEGER NOT NULL DEFAULT 0, timezone TEXT NOT NULL,
 time_basis TEXT NOT NULL DEFAULT 'monotonic_visible_text_arrivals',
 first_arrival_tokens_excluded INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS speed_intervals_thread_time ON speed_intervals(thread_id,ended_at);
CREATE TABLE IF NOT EXISTS speed_samples (
 interval_id TEXT NOT NULL, sequence INTEGER NOT NULL,
 observed_at REAL NOT NULL, elapsed_seconds REAL NOT NULL,
 visible_characters INTEGER NOT NULL, visible_tokens INTEGER,
 PRIMARY KEY(interval_id,sequence)
);
CREATE INDEX IF NOT EXISTS speed_samples_expiry ON speed_samples(observed_at);
CREATE TABLE IF NOT EXISTS speed_daily (
 day TEXT NOT NULL, thread_id TEXT NOT NULL, model TEXT NOT NULL, tokenizer TEXT NOT NULL,
 timezone TEXT NOT NULL, interval_count INTEGER NOT NULL,
 token_interval_count INTEGER NOT NULL, sample_count INTEGER NOT NULL,
 visible_characters INTEGER NOT NULL, visible_tokens INTEGER NOT NULL,
 duration_seconds REAL NOT NULL, token_duration_seconds REAL NOT NULL,
 min_tokens_per_second REAL, max_tokens_per_second REAL,
 first_observed_at REAL NOT NULL, last_observed_at REAL NOT NULL,
 PRIMARY KEY(day,thread_id,model,tokenizer,timezone)
);
