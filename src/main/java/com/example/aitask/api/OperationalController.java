package com.example.aitask.api;

import com.example.aitask.messaging.TaskQueueNames;
import com.example.aitask.outbox.JdbcOutboxRepository;
import com.example.aitask.repository.TaskRepository;
import org.springframework.amqp.AmqpException;
import org.springframework.amqp.rabbit.core.RabbitAdmin;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

import java.time.Instant;
import java.util.concurrent.ThreadPoolExecutor;

@RestController
public class OperationalController {
    public record QueueSnapshot(int ready, int consumers, Integer parked) { }
    public record LocalPool(int active, int waiting, int workers, int queueCapacity) { }
    public record Snapshot(Instant observedAt, String mode, TaskRepository.Activity tasks,
                           JdbcOutboxRepository.Backlog outbox, QueueSnapshot rabbit, LocalPool localPool) { }

    private final TaskRepository tasks;
    private final ObjectProvider<JdbcOutboxRepository> outbox;
    private final ObjectProvider<RabbitAdmin> rabbit;
    private final ObjectProvider<TaskQueueNames> queues;
    private final ThreadPoolExecutor executor;
    private final String mode;

    public OperationalController(TaskRepository tasks, ObjectProvider<JdbcOutboxRepository> outbox,
                                 ObjectProvider<RabbitAdmin> rabbit, ObjectProvider<TaskQueueNames> queues,
                                 ThreadPoolExecutor executor, @Value("${platform.messaging.mode:local}") String mode) {
        this.tasks = tasks;
        this.outbox = outbox;
        this.rabbit = rabbit;
        this.queues = queues;
        this.executor = executor;
        this.mode = mode;
    }

    @GetMapping("/api/operations")
    public Snapshot snapshot() {
        var events = outbox.getIfAvailable();
        var local = mode.equals("local") ? new LocalPool(executor.getActiveCount(), executor.getQueue().size(),
                executor.getMaximumPoolSize(), executor.getQueue().size() + executor.getQueue().remainingCapacity()) : null;
        return new Snapshot(Instant.now(), mode, tasks.activity(), events == null ? null : events.backlog(),
                queueSnapshot(), local);
    }

    private QueueSnapshot queueSnapshot() {
        var admin = rabbit.getIfAvailable();
        var names = queues.getIfAvailable();
        if (admin == null || names == null) { return null; }
        try {
            var work = admin.getQueueInfo(names.work());
            if (work == null) { return null; }
            var parked = admin.getQueueInfo(names.parking());
            return new QueueSnapshot(work.getMessageCount(), work.getConsumerCount(),
                    parked == null ? null : parked.getMessageCount());
        } catch (AmqpException unavailable) {
            return null;
        }
    }
}
