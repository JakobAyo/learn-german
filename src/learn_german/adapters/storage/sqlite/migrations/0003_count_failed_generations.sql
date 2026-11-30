-- Count unusable answers per chunk, so sync can skip a chunk that keeps failing (decision
-- 0052). Errors recorded before this migration start at zero.

ALTER TABLE chunk_errors ADD COLUMN failed_generations INTEGER NOT NULL DEFAULT 0;
