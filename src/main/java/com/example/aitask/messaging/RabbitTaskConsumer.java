package com.example.aitask.messaging;

import com.example.aitask.service.TaskMetrics;
import com.example.aitask.service.TaskException;
import com.example.aitask.service.TaskWorker;
import com.rabbitmq.client.Channel;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.amqp.core.*;
import org.springframework.amqp.rabbit.annotation.RabbitListener;

import java.io.IOException;
import java.util.Arrays;
import java.util.UUID;
import java.util.concurrent.TimeUnit;

public class RabbitTaskConsumer {
    public static final String LISTENER_ID = "p1TaskWorker";
    private static final Logger log = LoggerFactory.getLogger(RabbitTaskConsumer.class);
    @FunctionalInterface
    public interface Backoff { void waitBeforeRetry(long millis) throws InterruptedException; }
    private final TaskWorker worker;
    private final ConfirmedRabbitPublisher publisher;
    private final ConsumerPause pause;
    private final int attempts;
    private final long backoffMillis;
    private final Backoff backoff;
    private final boolean recoverClaimOutage;
    private final TaskMetrics metrics;

    public RabbitTaskConsumer(TaskWorker worker, ConfirmedRabbitPublisher publisher, ConsumerPause pause,
                              int attempts, long backoffMillis, Backoff backoff) {
        this(worker, publisher, pause, attempts, backoffMillis, backoff, false);
    }

    public RabbitTaskConsumer(TaskWorker worker, ConfirmedRabbitPublisher publisher, ConsumerPause pause,
                              int attempts, long backoffMillis, Backoff backoff, boolean recoverClaimOutage) {
        this(worker, publisher, pause, attempts, backoffMillis, backoff, recoverClaimOutage, TaskMetrics.NOOP);
    }

    public RabbitTaskConsumer(TaskWorker worker, ConfirmedRabbitPublisher publisher, ConsumerPause pause,
                              int attempts, long backoffMillis, Backoff backoff, boolean recoverClaimOutage,
                              TaskMetrics metrics) {
        if (attempts < 1 || attempts > 5 || backoffMillis < 100 || backoffMillis > 5000) {
            throw new IllegalArgumentException("Consumer attempts must be 1-5 and backoff 100-5000 ms");
        }
        this.worker = worker;
        this.publisher = publisher;
        this.pause = pause;
        this.attempts = attempts;
        this.backoffMillis = backoffMillis;
        this.backoff = backoff;
        this.recoverClaimOutage = recoverClaimOutage;
        this.metrics = metrics;
    }

    @RabbitListener(id = LISTENER_ID, queues = "${platform.messaging.queue-prefix:p1.ai-task}.tasks",
            containerFactory = "taskRabbitListenerContainerFactory")
    public void receive(Message message, Channel channel) {
        long tag = message.getMessageProperties().getDeliveryTag();
        String reason = "INVALID_MESSAGE";
        UUID taskId = null;
        try {
            taskId = TaskMessages.id(message);
            Object published = message.getMessageProperties().getHeaders().get(ConfirmedRabbitPublisher.PUBLISHED_AT);
            long now = System.currentTimeMillis();
            if (published instanceof Long timestamp && timestamp >= now - TimeUnit.DAYS.toMillis(7) && timestamp <= now) {
                metrics.stage(taskId, "rabbit.publish.to.receive", TimeUnit.MILLISECONDS.toNanos(now - timestamp));
            }
            for (int attempt = 1; attempt <= attempts; attempt++) {
                try {
                    var outcome = worker.execute(taskId);
                    if (outcome == TaskWorker.Outcome.IN_PROGRESS) {
                        // No ownership/lease yet: quarantine rather than silently discard a crashed RUNNING task.
                        reason = "RUNNING_UNRESOLVED";
                        break;
                    }
                    acknowledge(channel, tag, taskId);
                    return;
                } catch (TaskWorker.StorageFailure failure) {
                    if (failure.stage() == TaskWorker.Stage.COMPLETION) {
                        reason = "COMPLETION_UNKNOWN";
                        break; // The model may have run; never retry it here.
                    }
                    reason = "STORAGE_RETRY_EXHAUSTED";
                    if (attempt < attempts) {
                        backoff.waitBeforeRetry(Math.min(5000, backoffMillis * (1L << (attempt - 1))));
                    } else if (recoverClaimOutage) {
                        // No model call happened in this attempt. Container stop returns the unacked delivery.
                        log.warn("Rabbit consumer cooling down after claim storage failure task={}", taskId);
                        pause.pause();
                        return;
                    }
                }
            }
        } catch (IllegalArgumentException invalid) {
            reason = "INVALID_MESSAGE";
        } catch (TaskException missing) {
            reason = missing.kind() == TaskException.Kind.TASK_NOT_FOUND ? "TASK_NOT_FOUND" : "TASK_ERROR";
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            // Leave the delivery unacknowledged; stop rather than publish from an interrupted thread.
            pause.pause();
            return;
        } catch (RuntimeException unexpected) {
            reason = "UNEXPECTED_FAILURE";
        }
        isolate(message, channel, tag, reason, taskId);
    }

    private void isolate(Message original, Channel channel, long tag, String reason, UUID taskId) {
        // Bounded body and trusted headers only: do not forward arbitrary header graphs or stack traces.
        Message parked = MessageBuilder.withBody(Arrays.copyOf(original.getBody(), Math.min(4096, original.getBody().length)))
                .setContentType("application/octet-stream").setDeliveryMode(MessageDeliveryMode.PERSISTENT)
                .setHeader("x-task-schema", 1).setHeader("x-isolation-reason", reason)
                .setHeader("x-original-body-size", original.getBody().length).build();
        try {
            publisher.publish(parked, "park");
        } catch (ConfirmedRabbitPublisher.PublicationFailure failure) {
            log.error("P1 consumer paused: isolation publish failed; delivery remains unacknowledged");
            pause.pause(); // No basicNack(requeue=true) loop. Closing the container requeues the unacked delivery.
            return;
        }
        log.warn("P1 message isolated: {}", reason);
        acknowledge(channel, tag, taskId);
    }

    private void acknowledge(Channel channel, long tag, UUID taskId) {
        long started = System.nanoTime();
        try {
            channel.basicAck(tag, false);
            metrics.stage(taskId, "rabbit.ack.write", System.nanoTime() - started);
        }
        catch (IOException | RuntimeException failure) {
            log.error("P1 consumer paused: ACK channel failure; database results are not overwritten");
            pause.pause();
        }
    }
}
