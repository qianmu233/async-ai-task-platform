package com.example.aitask.service;

import com.example.aitask.domain.TextTask;
import com.example.aitask.domain.TaskHistory;
import com.example.aitask.domain.TaskStatus;
import com.example.aitask.model.ModelClient;
import com.example.aitask.repository.TaskRepository;
import com.example.aitask.repository.TaskStateConflictException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.ObjectProvider;
import java.util.UUID;
import java.util.List;
import java.util.concurrent.Executor;
import java.util.concurrent.RejectedExecutionException;

@Service
public class TaskService {
    private static final Logger log = LoggerFactory.getLogger(TaskService.class);
    private final TaskRepository repository;
    private final TaskDispatcher dispatcher;
    private final TaskMetrics metrics;

    @Autowired
    public TaskService(TaskRepository repository, TaskDispatcher dispatcher, ObjectProvider<TaskMetrics> metrics) {
        this(repository, dispatcher, metrics.getIfAvailable(() -> TaskMetrics.NOOP));
    }

    public TaskService(TaskRepository repository, TaskDispatcher dispatcher) {
        this(repository, dispatcher, TaskMetrics.NOOP);
    }

    private TaskService(TaskRepository repository, TaskDispatcher dispatcher, TaskMetrics metrics) {
        this.repository = repository;
        this.dispatcher = dispatcher;
        this.metrics = metrics;
    }

    /** Keep the local-mode constructor contract used by existing tests and callers. */
    public TaskService(TaskRepository repository, ModelClient model, Executor taskExecutor) {
        this(repository, new LocalTaskDispatcher(taskExecutor, new TaskWorker(repository, model)));
    }

    public TaskRepository.Registration submit(String key, String input) {
        long started = System.nanoTime();
        try {
            input = TaskInputRules.normalizeInput(input);
            TaskInputRules.validate(key, input);
        } finally {
            metrics.stage("submit.validation", System.nanoTime() - started);
        }
        TaskRepository.Registration registration;
        started = System.nanoTime();
        try {
            registration = repository.createOrGet(key, input);
        } catch (TaskException failure) {
            metrics.count("submissions", failure.kind().name(), 1);
            throw failure;
        }
        metrics.stage(registration.task().id(), "submit.storage", System.nanoTime() - started);
        if (dispatcher.shouldDispatch(registration)) {
            try {
                dispatcher.dispatch(registration.task().id());
            } catch (RejectedExecutionException ex) {
                try {
                    repository.fail(registration.task().id(), TaskStatus.PENDING, "EXECUTION_REJECTED");
                } catch (TaskStateConflictException conflict) {
                    log.warn("Task {} changed state before execution rejection was recorded", registration.task().id());
                }
                metrics.count("submissions", "execution_rejected", 1);
                return new TaskRepository.Registration(get(registration.task().id()), true);
            }
        }
        metrics.count("submissions", registration.created() ? "created" : "reused", 1);
        return registration;
    }

    public TextTask get(UUID id) {
        return repository.findById(id).orElseThrow(() -> new TaskException(
                TaskException.Kind.TASK_NOT_FOUND, "Task not found"));
    }

    public List<TaskHistory.Entry> history(TaskStatus status, TaskHistory.Cursor after, int limit) {
        return repository.history(status, after, limit);
    }

}
