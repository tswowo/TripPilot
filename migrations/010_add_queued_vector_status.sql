ALTER TABLE trippilot_guides
    DROP CONSTRAINT IF EXISTS trippilot_guides_vector_status_check;

ALTER TABLE trippilot_guides
    ADD CONSTRAINT trippilot_guides_vector_status_check
        CHECK (vector_status IN ('pending', 'queued', 'processing', 'completed', 'failed'));

COMMENT ON COLUMN trippilot_guides.vector_status IS
    'pending / queued / processing / completed / failed';
