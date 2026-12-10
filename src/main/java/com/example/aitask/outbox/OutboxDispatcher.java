package com.example.aitask.outbox;

import com.example.aitask.messaging.ConfirmedRabbitPublisher;
import com.example.aitask.messaging.TaskMessages;
import com.example.aitask.service.TaskMetrics;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.amqp.core.MessageBuilder;
import org.springframework.dao.DataAccessException;
import org.springframework.transaction.TransactionException;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.UUID;

public final class OutboxDispatcher {
    private static final Logger log = LoggerFactory.getLogger(OutboxDispatcher.class);
    @FunctionalInterface
    public interface Publisher { void publish(UUID eventId, UUID taskId); }
    public record Result(int claimed, int confirmed, int markedSent, int publicationFailures,
                         int isolated, int ownershipLost, int storageFailures, int unexpectedFailures) { }
    private final OutboxRepository repository;
    private final Publisher publisher;
    private final OutboxSettings settings;
    private final JdbcOutboxRepository batchRepository;
    private final ConfirmedRabbitPublisher batchPublisher;
    private final int window;
    private final TaskMetrics metrics;

    public OutboxDispatcher(OutboxRepository repository, Publisher publisher, OutboxSettings settings) {
        this.repository = repository;
        this.publisher = publisher;
        this.settings = settings;
        batchRepository = null;
        batchPublisher = null;
        window = 1;
        metrics = TaskMetrics.NOOP;
    }

    public OutboxDispatcher(JdbcOutboxRepository repository, ConfirmedRabbitPublisher publisher,
                            OutboxSettings settings, int window, TaskMetrics metrics) {
        if (window < 1 || window > 100) { throw new IllegalArgumentException("Outbox publish window must be 1-100"); }
        this.repository = repository;
        this.publisher = (eventId, taskId) -> publisher.publish(message(eventId, taskId), "task");
        this.settings = settings;
        this.batchRepository = repository;
        this.batchPublisher = publisher;
        this.window = window;
        this.metrics = metrics;
    }

    private static org.springframework.amqp.core.Message message(UUID eventId, UUID taskId) {
        return MessageBuilder.fromMessage(TaskMessages.task(taskId)).setMessageId(eventId.toString()).build();
    }

    public Result dispatchBatch() {
        if (window > 1) { return dispatchWindows(); }
        int claimed = 0, confirmed = 0, sent = 0, failures = 0, isolated = 0, lost = 0, storage = 0, unexpected = 0;
        for (int i = 0; i < settings.batchSize() && !Thread.currentThread().isInterrupted(); i++) {
            try {
                var acquisition = repository.claim(); // Short transaction ends before publication.
                if (acquisition.isolated()) { isolated++; continue; }
                var event = acquisition.claim();
                if (event == null) { break; } // Lost CAS/no due work: next fixed-delay poll, no hot loop.
                claimed++;
                if (!OutboxRepository.TASK_SUBMITTED.equals(event.eventType())) {
                    if (repository.markFailure(event, "INVALID_EVENT_TYPE", 0, true)) { isolated++; }
                    else { lost++; }
                    continue;
                }
                boolean publicationSucceeded;
                try {
                    publisher.publish(event.eventId(), event.taskId());
                    publicationSucceeded = true;
                    confirmed++;
                } catch (RuntimeException notConfirmed) {
                    publicationSucceeded = false;
                    failures++;
                }
                if (publicationSucceeded) {
                    // If this commit fails/has unknown outcome, leave the lease for expiry. Never mark retry on that assumption.
                    if (repository.markSent(event)) { sent++; } else { lost++; }
                } else {
                    boolean exhausted = event.attempts() >= settings.maxAttempts();
                    if (repository.markFailure(event, "PUBLISH_UNCONFIRMED", settings.backoffMillis(event.attempts()), exhausted)) {
                        if (exhausted) { isolated++; }
                    } else { lost++; }
                }
                log.info("OUTBOX event={} task={} attempt={} confirmed={} type=TASK_SUBMITTED",
                        event.eventId(), event.taskId(), event.attempts(), publicationSucceeded);
            } catch (DataAccessException | TransactionException unavailable) {
                storage++;
                log.error("OUTBOX_STORAGE_UNAVAILABLE type={}: batch stopped; persisted event/claim will be revisited",
                        unavailable.getClass().getSimpleName());
                break;
            } catch (RuntimeException unexpectedFailure) {
                unexpected++; // No success claim; an unresolved persisted claim remains eligible after expiry.
                log.error("OUTBOX_DISPATCH_UNEXPECTED: batch stopped; unresolved event retained");
                break;
            }
        }
        return new Result(claimed, confirmed, sent, failures, isolated, lost, storage, unexpected);
    }

    private Result dispatchWindows() {
        int claimed = 0, confirmed = 0, sent = 0, failures = 0, isolated = 0, lost = 0, storage = 0, unexpected = 0;
        int remaining = settings.batchSize();
        while (remaining > 0 && !Thread.currentThread().isInterrupted()) {
            try {
                long started = System.nanoTime();
                int limit = Math.min(window, remaining);
                var batch = batchRepository.claimBatch(limit);
                metrics.stage("outbox.claim.transaction", System.nanoTime() - started);
                isolated += batch.isolated();
                claimed += batch.claims().size();
                remaining -= limit;
                if (batch.claims().isEmpty()) { break; }
                var claimedAt = Instant.now();
                var publishable = new ArrayList<OutboxRepository.Claim>();
                for (var event : batch.claims()) {
                    metrics.stage(event.taskId(), "outbox.created.to.claim", Duration.between(event.createdAt(), claimedAt).toNanos());
                    metrics.stage("outbox.eligible.to.claim", Duration.between(event.readyAt(), claimedAt).toNanos());
                    if (OutboxRepository.TASK_SUBMITTED.equals(event.eventType())) {
                        publishable.add(event);
                    } else if (repository.markFailure(event, "INVALID_EVENT_TYPE", 0, true)) {
                        isolated++;
                    } else { lost++; }
                }
                if (publishable.isEmpty()) { continue; }
                var outcomes = batchPublisher.publishWindow(publishable.stream()
                        .map(event -> message(event.eventId(), event.taskId())).toList(), "task");
                var acknowledged = new ArrayList<OutboxRepository.Claim>();
                for (int index = 0; index < outcomes.size(); index++) {
                    var observation = outcomes.get(index);
                    var event = publishable.get(index);
                    metrics.count("outbox.publish", observation.status().name(), 1);
                    if (observation.sendNanos() > 0) { metrics.stage(event.taskId(), "rabbit.publish", observation.sendNanos()); }
                    if (observation.confirmNanos() > 0) {
                        metrics.stage(event.taskId(), "rabbit.publish.to.confirm", observation.confirmNanos());
                    }
                    if (observation.status() == ConfirmedRabbitPublisher.PublicationStatus.CONFIRMED) {
                        acknowledged.add(event);
                    }
                    log.debug("OUTBOX event={} task={} attempt={} result={}", event.eventId(), event.taskId(),
                            event.attempts(), observation.status());
                }
                confirmed += acknowledged.size();
                failures += publishable.size() - acknowledged.size();

                // A failed/uncertain mark transaction leaves these leases in place for recovery.
                started = System.nanoTime();
                int marked = batchRepository.markSentBatch(acknowledged);
                metrics.stage("outbox.mark.sent.transaction", System.nanoTime() - started);
                sent += marked;
                lost += acknowledged.size() - marked;
                for (int index = 0; index < outcomes.size(); index++) {
                    if (outcomes.get(index).status() == ConfirmedRabbitPublisher.PublicationStatus.CONFIRMED) { continue; }
                    var event = publishable.get(index);
                    boolean exhausted = event.attempts() >= settings.maxAttempts();
                    if (repository.markFailure(event, "PUBLISH_UNCONFIRMED", settings.backoffMillis(event.attempts()), exhausted)) {
                        if (exhausted) { isolated++; }
                    } else { lost++; }
                }
                if (batch.claims().size() + batch.isolated() < limit) { break; }
            } catch (DataAccessException | TransactionException unavailable) {
                storage++;
                log.error("OUTBOX_STORAGE_UNAVAILABLE type={}: window stopped; unresolved claims retained",
                        unavailable.getClass().getSimpleName());
                break;
            } catch (RuntimeException failure) {
                unexpected++;
                log.error("OUTBOX_DISPATCH_UNEXPECTED type={}: window stopped; unresolved claims retained",
                        failure.getClass().getSimpleName());
                break;
            }
        }
        return new Result(claimed, confirmed, sent, failures, isolated, lost, storage, unexpected);
    }
}
