package com.example.aitask.service;

import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Timer;
import io.micrometer.core.instrument.composite.CompositeMeterRegistry;
import org.springframework.stereotype.Component;

import java.time.Duration;
import java.util.UUID;

@Component
public class TaskMetrics {
    private static final org.slf4j.Logger trace = org.slf4j.LoggerFactory.getLogger("com.example.aitask.trace");
    public static final TaskMetrics NOOP = new TaskMetrics(new CompositeMeterRegistry());
    private final MeterRegistry registry;

    public TaskMetrics(MeterRegistry registry) { this.registry = registry; }

    public void count(String metric, String outcome, int amount) {
        if (amount > 0) { registry.counter("task." + metric, "outcome", outcome).increment(amount); }
    }

    public void time(String metric, String outcome, Duration duration) {
        if (!duration.isNegative()) {
            Timer.builder("task." + metric).tag("outcome", outcome).publishPercentileHistogram()
                    .register(registry).record(duration);
        }
    }

    public void stage(String stage, long durationNanos) {
        if (durationNanos >= 0) {
            Timer.builder("task.stage.duration").tag("stage", stage).publishPercentileHistogram()
                    .register(registry).record(durationNanos, java.util.concurrent.TimeUnit.NANOSECONDS);
        }
    }

    public void stage(UUID taskId, String stage, long durationNanos) {
        stage(stage, durationNanos);
        trace.debug("TASK_PHASE task={} stage={} elapsedNanos={}", taskId, stage, durationNanos);
    }
}
