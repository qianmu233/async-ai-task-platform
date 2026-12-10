package com.example.aitask.messaging;

import com.example.aitask.domain.TaskStatus;
import com.example.aitask.repository.TaskRepository;
import com.example.aitask.service.TaskDispatcher;
import com.example.aitask.service.TaskDispatchException;
import org.springframework.amqp.core.Message;
import org.springframework.amqp.rabbit.connection.CorrelationData;
import org.springframework.amqp.rabbit.core.RabbitTemplate;
import org.springframework.amqp.rabbit.core.RabbitOperations;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

/** Confirm + mandatory return checks; deliberately no claim of a MySQL/MQ transaction. */
public class ConfirmedRabbitPublisher implements TaskDispatcher {
    public static final String PUBLISHED_AT = "x-task-published-at-ms";
    public enum PublicationStatus { CONFIRMED, RETURNED, NACK, UNCONFIRMED }
    public record Publication(PublicationStatus status, long sendNanos, long confirmNanos) { }
    private final RabbitTemplate template;
    private final TaskQueueNames names;
    private final long timeoutMillis;

    public ConfirmedRabbitPublisher(RabbitTemplate template, TaskQueueNames names, long timeoutMillis) {
        if (timeoutMillis < 100 || timeoutMillis > 30000) {
            throw new IllegalArgumentException("Rabbit confirm timeout must be 100-30000 ms");
        }
        this.template = template;
        this.names = names;
        this.timeoutMillis = timeoutMillis;
    }

    @Override
    public boolean shouldDispatch(TaskRepository.Registration registration) {
        // A retry under the same key repairs a failed/ambiguous publish without a new row.
        return registration.task().status() == TaskStatus.PENDING;
    }

    @Override
    public void dispatch(UUID id) {
        try { publish(TaskMessages.task(id), "task"); }
        catch (PublicationFailure failure) { throw new TaskDispatchException(id); }
    }

    public void publish(Message message, String route) {
        CorrelationData correlation = new CorrelationData(UUID.randomUUID().toString());
        try {
            template.send(names.exchange(), route, message, correlation);
            var confirm = correlation.getFuture().get(timeoutMillis, TimeUnit.MILLISECONDS);
            if (!confirm.isAck() || correlation.getReturned() != null) { throw new PublicationFailure(); }
        } catch (InterruptedException failure) {
            Thread.currentThread().interrupt();
            throw new PublicationFailure();
        } catch (Exception failure) {
            // No original exception body, credentials, input, or broker diagnostic in API/log/report.
            throw new PublicationFailure();
        }
    }

    public List<Publication> publishWindow(List<Message> messages, String route) {
        if (messages.isEmpty() || messages.size() > 100) {
            throw new IllegalArgumentException("Rabbit publish window must be 1-100");
        }
        List<CompletableFuture<Publication>> pending = new ArrayList<>(messages.size());
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis);
        try {
            template.invoke(operations -> {
                for (var message : messages) {
                    if (Thread.currentThread().isInterrupted() || System.nanoTime() >= deadline) { break; }
                    var callback = send(operations, message, route, deadline);
                    pending.add(callback);
                    var result = callback.getNow(null);
                    if (result != null && result.status() == PublicationStatus.UNCONFIRMED) { break; }
                }
                awaitWindow(pending, deadline);
                return null;
            });
        } catch (RuntimeException unavailable) {
            // Inspect any callback already received. Unknown outcomes remain eligible for compensation.
        }
        var outcomes = new ArrayList<Publication>(messages.size());
        for (int index = 0; index < messages.size(); index++) {
            var unavailable = new Publication(PublicationStatus.UNCONFIRMED, 0, 0);
            outcomes.add(index < pending.size() ? pending.get(index).getNow(unavailable) : unavailable);
        }
        return outcomes;
    }

    private CompletableFuture<Publication> send(RabbitOperations operations, Message message, String route, long deadline) {
        var correlation = new CorrelationData(UUID.randomUUID().toString());
        long started = System.nanoTime();
        message.getMessageProperties().setHeader(PUBLISHED_AT, System.currentTimeMillis());
        try {
            operations.send(names.exchange(), route, message, correlation);
        } catch (RuntimeException unavailable) {
            return CompletableFuture.completedFuture(new Publication(PublicationStatus.UNCONFIRMED,
                    System.nanoTime() - started, 0));
        }
        long sendNanos = System.nanoTime() - started;
        return correlation.getFuture().handle((confirm, failure) -> {
            long observed = System.nanoTime();
            var status = failure != null || observed > deadline ? PublicationStatus.UNCONFIRMED : correlation.getReturned() != null
                    ? PublicationStatus.RETURNED : confirm.isAck() ? PublicationStatus.CONFIRMED : PublicationStatus.NACK;
            return new Publication(status, sendNanos, observed - started);
        });
    }

    private void awaitWindow(List<CompletableFuture<Publication>> pending, long deadline) {
        try {
            CompletableFuture.allOf(pending.toArray(CompletableFuture[]::new))
                    .get(Math.max(0, deadline - System.nanoTime()), TimeUnit.NANOSECONDS);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (java.util.concurrent.ExecutionException | java.util.concurrent.TimeoutException unknown) {
            // The caller snapshots each result independently after the shared deadline.
        }
    }

    public static class PublicationFailure extends RuntimeException {
        public PublicationFailure() { super("Rabbit publication not confirmed or not routed"); }
    }
}
