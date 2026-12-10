package com.example.aitask.outbox;

import com.example.aitask.service.TaskMetrics;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.scheduling.annotation.Scheduled;

public final class OutboxPoller {
    private final OutboxDispatcher dispatcher;
    private final ObjectProvider<TaskMetrics> metrics;
    public OutboxPoller(OutboxDispatcher dispatcher, ObjectProvider<TaskMetrics> metrics) {
        this.dispatcher = dispatcher;
        this.metrics = metrics;
    }
    @Scheduled(fixedDelayString = "${platform.outbox.poll-interval-ms:1000}",
               initialDelayString = "${platform.outbox.poll-interval-ms:1000}")
    public void poll() {
        var result = dispatcher.dispatchBatch();
        metrics.ifAvailable(meter -> {
            meter.count("outbox", "claimed", result.claimed());
            meter.count("outbox", "sent", result.markedSent());
            meter.count("outbox", "unconfirmed", result.publicationFailures());
            meter.count("outbox", "isolated", result.isolated());
            meter.count("outbox", "ownership_lost", result.ownershipLost());
            meter.count("outbox", "storage_failure", result.storageFailures());
        });
    }
}
