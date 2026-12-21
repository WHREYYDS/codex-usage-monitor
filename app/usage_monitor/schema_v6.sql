CREATE TABLE IF NOT EXISTS zero_usage_decisions (
 usage_id TEXT PRIMARY KEY, decided_at REAL NOT NULL
);

-- Keep observed counters in usage. Any later observed counter supersedes the
-- whole assumption, including for fields the provider still hasn't supplied.
CREATE VIEW IF NOT EXISTS accounted_usage AS
SELECT u.id,u.response_id,u.thread_id,u.turn_id,u.at,u.configured_model,u.observed_model,
       u.model_basis,u.service_tier,u.kind,u.counter_key,
       CASE WHEN z.usage_id IS NULL THEN u.input_tokens ELSE 0 END AS input_tokens,
       CASE WHEN z.usage_id IS NULL THEN u.cached_input_tokens ELSE 0 END AS cached_input_tokens,
       CASE WHEN z.usage_id IS NULL THEN u.cache_write_input_tokens ELSE 0 END AS cache_write_input_tokens,
       CASE WHEN z.usage_id IS NULL THEN u.output_tokens ELSE 0 END AS output_tokens,
       CASE WHEN z.usage_id IS NULL THEN u.reasoning_output_tokens ELSE 0 END AS reasoning_output_tokens,
       CASE WHEN z.usage_id IS NULL THEN u.total_tokens ELSE 0 END AS total_tokens,
       u.source_path,u.source_ordinal,z.usage_id IS NOT NULL AS user_assumed_zero
FROM usage u LEFT JOIN zero_usage_decisions z ON z.usage_id=u.id
  AND coalesce(u.input_tokens,u.cached_input_tokens,u.cache_write_input_tokens,
               u.output_tokens,u.reasoning_output_tokens,u.total_tokens) IS NULL;

CREATE TRIGGER IF NOT EXISTS zero_usage_decision_insert AFTER INSERT ON zero_usage_decisions
BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
CREATE TRIGGER IF NOT EXISTS zero_usage_decision_delete AFTER DELETE ON zero_usage_decisions
BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;
CREATE TRIGGER IF NOT EXISTS zero_usage_decision_move AFTER UPDATE OF usage_id ON zero_usage_decisions
BEGIN UPDATE data_revisions SET revision=revision+1 WHERE name='usage'; END;

-- An adapter can resolve a placeholder to a response ID before it gets counters.
CREATE TRIGGER IF NOT EXISTS zero_usage_follow_response AFTER UPDATE OF usage_id ON external_requests
WHEN OLD.usage_id <> NEW.usage_id AND EXISTS (SELECT 1 FROM zero_usage_decisions WHERE usage_id=OLD.usage_id)
BEGIN
 UPDATE OR IGNORE zero_usage_decisions SET usage_id=NEW.usage_id WHERE usage_id=OLD.usage_id;
 DELETE FROM zero_usage_decisions WHERE usage_id=OLD.usage_id;
END;
