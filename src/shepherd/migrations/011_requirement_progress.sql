-- 011: requirement_tickets progress tracking (Phase 4)
-- Adds progress tracking fields for session recovery.
ALTER TABLE requirement_tickets ADD COLUMN progress REAL DEFAULT 0.0;
ALTER TABLE requirement_tickets ADD COLUMN progress_summary TEXT DEFAULT '';
ALTER TABLE requirement_tickets ADD COLUMN current_step TEXT DEFAULT '';
ALTER TABLE requirement_tickets ADD COLUMN key_conclusions TEXT DEFAULT '';
