package com.example.aitask.domain;

import java.time.Instant;
import java.util.Comparator;
import java.util.UUID;

public final class TaskHistory {
    public record Cursor(Instant createdAt, UUID taskId) { }

    public record Entry(UUID taskId, TaskStatus status, String errorCode, Instant createdAt,
                        Instant startedAt, Instant completedAt) {
        public Entry(TextTask task) {
            this(task.id(), task.status(), task.errorCode(), task.createdAt(), task.startedAt(), task.completedAt());
        }
        public Cursor cursor() { return new Cursor(createdAt, taskId); }
    }

    // MySQL stores UUIDs as ascii_bin CHAR, so ordering must use their string representation.
    public static final Comparator<Cursor> NEWEST_FIRST = Comparator.comparing(Cursor::createdAt)
            .thenComparing(cursor -> cursor.taskId().toString()).reversed();

    private TaskHistory() { }
}
