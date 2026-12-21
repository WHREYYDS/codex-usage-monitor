CREATE TABLE IF NOT EXISTS tool_calls (
 thread_id TEXT NOT NULL, call_id TEXT NOT NULL, turn_id TEXT, tool_name TEXT,
 started_at REAL, completed_at REAL, conflict INTEGER NOT NULL DEFAULT 0,
 start_source TEXT, start_ordinal INTEGER, end_source TEXT, end_ordinal INTEGER,
 PRIMARY KEY(thread_id,call_id)
);
CREATE INDEX IF NOT EXISTS tool_calls_turn ON tool_calls(thread_id,turn_id,started_at);
CREATE INDEX IF NOT EXISTS usage_thread_turn ON usage(thread_id,turn_id);
CREATE TABLE IF NOT EXISTS model_activity (
 thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(thread_id,turn_id,at)
);
