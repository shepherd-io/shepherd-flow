-- 008: cache_metrics — add cached_tokens + cache_hit_rate to token_budget
ALTER TABLE token_budget ADD COLUMN cached_tokens INTEGER DEFAULT 0;
ALTER TABLE token_budget ADD COLUMN cache_hit_rate REAL DEFAULT 0.0;
