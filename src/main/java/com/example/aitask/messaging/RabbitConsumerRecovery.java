package com.example.aitask.messaging;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.amqp.rabbit.listener.RabbitListenerEndpointRegistry;

import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/** Stop from outside the listener thread, releasing unacknowledged deliveries at the broker. */
public final class RabbitConsumerRecovery implements ConsumerPause, AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(RabbitConsumerRecovery.class);
    private final RabbitListenerEndpointRegistry registry;
    private final long cooldownMillis;
    private final AtomicBoolean requested = new AtomicBoolean();
    private final ScheduledExecutorService executor = Executors.newSingleThreadScheduledExecutor(runnable -> {
        var thread = new Thread(runnable, "task-consumer-recovery");
        thread.setDaemon(true);
        return thread;
    });

    public RabbitConsumerRecovery(RabbitListenerEndpointRegistry registry, long cooldownMillis) {
        if (cooldownMillis < 0 || (cooldownMillis > 0 && cooldownMillis < 500) || cooldownMillis > 60000) {
            throw new IllegalArgumentException("Rabbit recovery cooldown must be 0 or 500-60000ms");
        }
        this.registry = registry;
        this.cooldownMillis = cooldownMillis;
    }

    @Override
    public synchronized void pause() {
        if (executor.isShutdown() || !requested.compareAndSet(false, true)) { return; }
        executor.execute(() -> {
            var container = registry.getListenerContainer(RabbitTaskConsumer.LISTENER_ID);
            if (container == null) { requested.set(false); return; }
            try {
                container.stop();
            } finally {
                scheduleRestart();
            }
        });
    }

    private synchronized void scheduleRestart() {
        if (cooldownMillis == 0 || executor.isShutdown()) { return; }
        executor.schedule(this::restart, cooldownMillis, TimeUnit.MILLISECONDS);
    }

    private void restart() {
        requested.set(false);
        var container = registry.getListenerContainer(RabbitTaskConsumer.LISTENER_ID);
        if (container == null || !container.isAutoStartup()) { return; }
        try {
            container.start();
            log.info("Rabbit listener restarted after recovery cooldown");
        } catch (RuntimeException unavailable) {
            log.warn("Rabbit listener restart failed type={}", unavailable.getClass().getSimpleName());
            if (requested.compareAndSet(false, true)) { scheduleRestart(); }
        }
    }

    @Override
    public synchronized void close() { executor.shutdownNow(); }
}
