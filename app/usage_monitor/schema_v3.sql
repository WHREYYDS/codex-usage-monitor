CREATE TABLE IF NOT EXISTS response_witnesses (
 response_id TEXT PRIMARY KEY,
 observed_at REAL NOT NULL,
 payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_response_identity ON usage(response_id);
