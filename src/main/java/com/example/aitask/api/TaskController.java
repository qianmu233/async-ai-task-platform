package com.example.aitask.api;

import com.example.aitask.domain.TaskStatus;
import com.example.aitask.domain.TaskHistory;
import com.example.aitask.domain.TextTask;
import com.example.aitask.service.TaskException;
import com.example.aitask.service.TaskService;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import java.net.URI;
import java.time.Instant;
import java.time.DateTimeException;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.List;
import java.util.UUID;

@RestController
@RequestMapping("/api/tasks")
public class TaskController {
    public record SubmitRequest(String idempotencyKey, String input) { }
    public record SubmitResponse(UUID taskId, TaskStatus status, boolean created) { }
    public record StatusResponse(UUID taskId, TaskStatus status, String errorCode,
                                 Instant createdAt, Instant startedAt, Instant completedAt) { }
    public record ResultResponse(UUID taskId, TaskStatus status, String output, String errorCode) { }
    public record HistoryResponse(List<TaskHistory.Entry> items, String nextCursor) { }

    private final TaskService service;

    public TaskController(TaskService service) {
        this.service = service;
    }

    @PostMapping
    public ResponseEntity<SubmitResponse> submit(@RequestBody SubmitRequest request) {
        var registration = service.submit(request.idempotencyKey(), request.input());
        TextTask task = registration.task();
        HttpStatus responseStatus = !registration.created() ? HttpStatus.OK
                : task.status() == TaskStatus.FAILED ? HttpStatus.SERVICE_UNAVAILABLE : HttpStatus.ACCEPTED;
        return ResponseEntity.status(responseStatus)
                .location(URI.create("/api/tasks/" + task.id()))
                .body(new SubmitResponse(task.id(), task.status(), registration.created()));
    }

    @GetMapping
    public HistoryResponse history(@RequestParam(required = false) TaskStatus status,
                                   @RequestParam(defaultValue = "25") int limit,
                                   @RequestParam(required = false) String cursor) {
        if (limit < 1 || limit > 100) {
            throw new TaskException(TaskException.Kind.INVALID_REQUEST, "limit must be between 1 and 100");
        }
        var rows = service.history(status, decodeCursor(cursor), limit + 1);
        if (rows.size() <= limit) { return new HistoryResponse(rows, null); }
        var last = rows.get(limit - 1);
        var next = Base64.getUrlEncoder().withoutPadding().encodeToString(
                (last.createdAt() + "/" + last.taskId()).getBytes(StandardCharsets.US_ASCII));
        return new HistoryResponse(rows.subList(0, limit), next);
    }

    private static TaskHistory.Cursor decodeCursor(String cursor) {
        if (cursor == null) { return null; }
        try {
            if (cursor.length() > 128) { throw new IllegalArgumentException(); }
            String[] parts = new String(Base64.getUrlDecoder().decode(cursor), StandardCharsets.US_ASCII).split("/", -1);
            if (parts.length != 2 || parts[1].length() != 36) { throw new IllegalArgumentException(); }
            var createdAt = Instant.parse(parts[0]);
            if (createdAt.isBefore(Instant.parse("1000-01-01T00:00:00Z"))
                    || createdAt.isAfter(Instant.parse("9999-12-31T23:59:59.999999Z"))) { throw new IllegalArgumentException(); }
            return new TaskHistory.Cursor(createdAt, UUID.fromString(parts[1]));
        } catch (IllegalArgumentException | DateTimeException invalid) {
            throw new TaskException(TaskException.Kind.INVALID_REQUEST, "Invalid history cursor");
        }
    }

    @GetMapping("/{taskId}")
    public StatusResponse status(@PathVariable UUID taskId) {
        TextTask task = service.get(taskId);
        return new StatusResponse(task.id(), task.status(), task.errorCode(),
                task.createdAt(), task.startedAt(), task.completedAt());
    }

    @GetMapping("/{taskId}/result")
    public ResponseEntity<ResultResponse> result(@PathVariable UUID taskId) {
        TextTask task = service.get(taskId);
        HttpStatus status = switch (task.status()) {
            case PENDING, RUNNING -> HttpStatus.ACCEPTED;
            case SUCCESS -> HttpStatus.OK;
            case FAILED -> HttpStatus.CONFLICT;
        };
        return ResponseEntity.status(status).body(
                new ResultResponse(task.id(), task.status(), task.output(), task.errorCode()));
    }
}
