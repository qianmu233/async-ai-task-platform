-- Reviewed additive index for all-status keyset pagination. Apply only to the intended schema.
USE ai_task_platform;
ALTER TABLE ai_text_task
    ADD INDEX idx_task_history_created (created_at, task_id),
    ADD INDEX idx_task_recent_completion (completed_at, status),
    ALGORITHM=INPLACE, LOCK=NONE;
