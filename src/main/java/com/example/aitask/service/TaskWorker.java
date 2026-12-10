package com.example.aitask.service;

import com.example.aitask.domain.TaskStatus;
import com.example.aitask.domain.TextTask;
import com.example.aitask.model.ModelClient;
import com.example.aitask.model.ModelCallException;
import com.example.aitask.repository.TaskRepository;
import com.example.aitask.repository.TaskStateConflictException;
import org.springframework.dao.DataAccessException;
import org.springframework.stereotype.Component;
import org.springframework.transaction.TransactionException;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.slf4j.MDC;

import java.time.Duration;
import java.util.UUID;

/** Shared execution semantics; the transport decides when/how to acknowledge failures. */
@Component
public class TaskWorker {
    private static final org.slf4j.Logger log = org.slf4j.LoggerFactory.getLogger(TaskWorker.class);
    private static void storageDiagnostic(Stage stage, RuntimeException failure) {
        String state = "NONE"; int vendor = 0;
        Throwable current = failure;
        for (int depth = 0; current != null && depth < 10; depth++, current = current.getCause()) {
            if (current instanceof java.sql.SQLException sql) {
                String candidate = sql.getSQLState();
                state = candidate != null && candidate.matches("[A-Z0-9]{5}") ? candidate : "UNKNOWN";
                vendor = sql.getErrorCode(); break;
            }
        }
        log.error("TASK_STORAGE_FAILURE stage={} type={} sqlState={} vendorCode={}", stage,
                failure.getClass().getSimpleName(), state, vendor); // No raw messages, SQL, input or causes.
    }
    public enum Outcome { COMPLETED, TERMINAL_DUPLICATE, IN_PROGRESS }
    public enum Stage { CLAIM, COMPLETION }

    public static class StorageFailure extends RuntimeException {
        private final Stage stage;
        public StorageFailure(Stage stage) {
            super("Task storage failed during " + stage);
            this.stage = stage;
        }
        public Stage stage() { return stage; }
    }

    private final TaskRepository repository;
    private final ModelClient model;
    private final TaskMetrics metrics;

    public TaskWorker(TaskRepository repository, ModelClient model) {
        this(repository, model, TaskMetrics.NOOP);
    }

    @Autowired
    public TaskWorker(TaskRepository repository, ModelClient model, ObjectProvider<TaskMetrics> metrics) {
        this(repository, model, metrics.getIfAvailable(() -> TaskMetrics.NOOP));
    }

    private TaskWorker(TaskRepository repository, ModelClient model, TaskMetrics metrics) {
        this.repository = repository;
        this.model = model;
        this.metrics = metrics;
    }

    public Outcome execute(UUID id) {
        try (var ignored = MDC.putCloseable("task.id", id.toString())) {
            var outcome = executeTask(id);
            metrics.count("worker.deliveries", outcome.name(), 1);
            return outcome;
        }
    }

    public Outcome executeLocal(UUID id, long enqueuedAt) {
        metrics.stage(id, "worker.local.queue", System.nanoTime() - enqueuedAt);
        return execute(id);
    }

    private Outcome executeTask(UUID id) {
        TaskRepository.Execution running;
        long claimStarted = System.nanoTime();
        try {
            try {
                running = repository.claimExecution(id);
            } catch (TaskStateConflictException conflict) {
                return observedOutcome(id);
            }
        } catch (DataAccessException | TransactionException failure) {
            storageDiagnostic(Stage.CLAIM, failure);
            throw new StorageFailure(Stage.CLAIM);
        } finally {
            metrics.stage(id, "worker.claim.transaction", System.nanoTime() - claimStarted);
        }

        metrics.count("executions", "started", 1);
        metrics.time("queue.duration", "claimed", Duration.between(running.task().createdAt(), running.task().startedAt()));
        long modelStarted = System.nanoTime();
        String output = null;
        String error = null;
        try {
            output = model.process(running.task().input());
            TextTask.validateOutput(output);
        } catch (ModelCallException modelFailure) {
            error = modelFailure.errorCode();
        } catch (RuntimeException modelFailure) {
            error = "MODEL_CALL_FAILED";
        }
        metrics.time("model.duration", error == null ? "success" : error, Duration.ofNanos(System.nanoTime() - modelStarted));
        metrics.stage(id, "worker.model", System.nanoTime() - modelStarted);
        return finish(running, output, error);
    }

    private Outcome finish(TaskRepository.Execution execution, String output, String error) {
        long completed = System.nanoTime();
        try {
            try {
                var task = error == null ? repository.succeedExecution(execution, output)
                        : repository.failExecution(execution, error);
                metrics.count("executions", task.status().name(), 1);
                metrics.time("end.to.end", task.status().name(), Duration.between(task.createdAt(), task.completedAt()));
                return Outcome.COMPLETED;
            } catch (TaskStateConflictException conflict) {
                return observedOutcome(execution.task().id());
            }
        } catch (DataAccessException | TransactionException failure) {
            storageDiagnostic(Stage.COMPLETION, failure);
            // No model retry: the model may have run and the terminal commit may be ambiguous.
            throw new StorageFailure(Stage.COMPLETION);
        } finally {
            metrics.stage(execution.task().id(), "worker.result.transaction", System.nanoTime() - completed);
        }
    }

    private Outcome observedOutcome(UUID id) {
        var task = repository.findById(id).orElseThrow(() ->
                new TaskException(TaskException.Kind.TASK_NOT_FOUND, "Task not found"));
        return switch (task.status()) {
            case SUCCESS, FAILED -> Outcome.TERMINAL_DUPLICATE;
            case RUNNING -> Outcome.IN_PROGRESS;
            case PENDING -> throw new IllegalStateException("Conflicting task remains pending");
        };
    }
}
