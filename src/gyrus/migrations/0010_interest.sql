-- Interestingness for the knowledge tier (Ken 2026-10-20). Both are scored
-- offline by worker._interest_sweeper; NULL = not yet scored.
--   relevance: max cosine of the memory to the profile anchors (interest.py)
--   interest : 0..1 blend of relevance, source authority, novelty, specificity
ALTER TABLE memories ADD COLUMN IF NOT EXISTS relevance DOUBLE PRECISION;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS interest DOUBLE PRECISION;
CREATE INDEX IF NOT EXISTS memories_interest_pending_idx
    ON memories (id) WHERE tier = 'knowledge' AND retired_at IS NULL AND interest IS NULL;
