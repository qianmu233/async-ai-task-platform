-- Manual execution after a separate approval on the same schema that applied 004.
USE ai_task_platform;
ALTER TABLE ai_text_task
    DROP INDEX idx_task_history_created,
    DROP INDEX idx_task_recent_completion,
    ALGORITHM=INPLACE, LOCK=NONE;
