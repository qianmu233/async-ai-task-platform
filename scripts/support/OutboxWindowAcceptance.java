package lease;

import com.example.aitask.domain.TaskStatus;
import com.example.aitask.messaging.ConfirmedRabbitPublisher;
import com.example.aitask.messaging.TaskMessages;
import com.example.aitask.messaging.TaskQueueNames;
import com.example.aitask.outbox.JdbcOutboxRepository;
import com.example.aitask.outbox.OutboxRepository;
import com.example.aitask.outbox.OutboxSettings;
import com.example.aitask.repository.JdbcTaskRepository;
import com.zaxxer.hikari.HikariDataSource;
import org.springframework.amqp.rabbit.connection.CachingConnectionFactory;
import org.springframework.amqp.rabbit.core.RabbitTemplate;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;

import java.util.List;
import java.util.UUID;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/** Real two-session CAS plus RabbitMQ Confirm and a forced expiry of only a fresh test event. */
public final class OutboxWindowAcceptance {
    public static void main(String[] args) throws Exception {
        String prefix = args[0] + ":";
        require(prefix.matches("outbox-window-[0-9a-f]{12}:"), "invalid test namespace");
        require("mysql".equals(System.getenv("AI_TASK_DB_HOST")) && "ai_task_lab".equals(System.getenv("AI_TASK_DB_USERNAME")),
                "isolated MySQL lab required");
        require("p1.upgrade.lab".equals(System.getenv("TASK_QUEUE_PREFIX")), "isolated RabbitMQ lab required");
        try (var left = source(); var right = source()) {
            var rendezvous = new CyclicBarrier(2);
            var a = new AlignedRead(left, rendezvous);
            var b = new AlignedRead(right, rendezvous);
            var leftManager = new DataSourceTransactionManager(left);
            var rightManager = new DataSourceTransactionManager(right);
            var tasks = new JdbcTaskRepository(a, leftManager, true, 20000, prefix);
            var settings = new OutboxSettings(16, 4, 30000, 250, 5000);
            var first = new JdbcOutboxRepository(a, leftManager, settings, null, prefix);
            var second = new JdbcOutboxRepository(b, rightManager, settings, null, prefix);
            long sessionA = a.queryForObject("SELECT CONNECTION_ID()", Long.class);
            long sessionB = b.queryForObject("SELECT CONNECTION_ID()", Long.class);
            require(sessionA != sessionB, "expected distinct database sessions");
            for (int index = 0; index < 16; index++) {
                tasks.createOrGet(prefix + index, "Analyze synthetic Outbox task " + prefix + index);
            }
            List<OutboxRepository.Claim> winners;
            var executor = Executors.newFixedThreadPool(2);
            try {
                var aResult = executor.submit(() -> first.claimBatch(16));
                var bResult = executor.submit(() -> second.claimBatch(16));
                var aClaims = aResult.get(20, TimeUnit.SECONDS).claims();
                var bClaims = bResult.get(20, TimeUnit.SECONDS).claims();
                require(Math.max(aClaims.size(), bClaims.size()) == 16 && Math.min(aClaims.size(), bClaims.size()) == 0,
                        "the same snapshot must have a single claimant");
                winners = aClaims.isEmpty() ? bClaims : aClaims;
            } finally { executor.shutdownNow(); }
            require(winners.stream().map(OutboxRepository.Claim::eventId).distinct().count() == 16, "duplicate ownership");

            var factory = new CachingConnectionFactory(System.getenv("RABBITMQ_HOST"), Integer.parseInt(System.getenv("RABBITMQ_PORT")));
            factory.setUsername(System.getenv("RABBITMQ_USERNAME"));
            factory.setPassword(System.getenv("RABBITMQ_PASSWORD"));
            factory.setVirtualHost("/ai-task-platform");
            factory.setPublisherConfirmType(CachingConnectionFactory.ConfirmType.CORRELATED);
            factory.setPublisherReturns(true);
            try {
                var template = new RabbitTemplate(factory);
                template.setMandatory(true);
                var publisher = new ConfirmedRabbitPublisher(template, new TaskQueueNames("p1.upgrade.lab"), 5000);
                publish(publisher, winners);
                var held = winners.get(0);
                require(first.markSentBatch(winners.subList(1, 16)) == 15, "confirmed peers must be marked");
                waitForSuccess(tasks, held.taskId());
                require(a.update("""
                        UPDATE ai_task_outbox SET locked_until=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND
                        WHERE event_id=? AND claim_token=? AND status='DISPATCHING'
                        """, held.eventId().toString(), held.token().toString()) == 1, "controlled expiry must affect only the test row");
                var reclaimed = second.claimBatch(16).claims();
                require(reclaimed.size() == 1 && reclaimed.get(0).eventId().equals(held.eventId())
                        && !reclaimed.get(0).token().equals(held.token()) && reclaimed.get(0).attempts() == 2,
                        "expired event must be reclaimed as a new attempt");
                require(first.markSentBatch(List.of(held)) == 0, "stale owner must not mark SENT");
                publish(publisher, reclaimed);
                require(second.markSentBatch(reclaimed) == 1, "replayed event must confirm and settle");
                for (var claim : winners) { waitForSuccess(tasks, claim.taskId()); }
                require(a.queryForObject("SELECT version FROM ai_task_outbox WHERE event_id=?", Long.class,
                        held.eventId().toString()) == 3, "claim, reclaim and final write must retain CAS version");
                System.out.printf("WINDOW_RESULT {\"threads\":2,\"sessions\":[%d,%d],\"initialDistinctClaims\":16,"
                        + "\"confirmations\":17,\"replayed\":1,\"staleRejected\":true,\"success\":16}%n", sessionA, sessionB);
            } finally { factory.destroy(); }
        }
    }

    private static HikariDataSource source() {
        var pool = new HikariDataSource();
        pool.setJdbcUrl("jdbc:mysql://mysql:3306/ai_task_platform?connectionTimeZone=UTC&forceConnectionTimeZoneToSession=true");
        pool.setUsername(System.getenv("AI_TASK_DB_USERNAME"));
        pool.setPassword(System.getenv("AI_TASK_DB_PASSWORD"));
        pool.setMaximumPoolSize(1);
        pool.setMinimumIdle(0);
        return pool;
    }

    private static void publish(ConfirmedRabbitPublisher publisher, List<OutboxRepository.Claim> claims) {
        var statuses = publisher.publishWindow(claims.stream().map(claim -> TaskMessages.task(claim.taskId())).toList(), "task");
        require(statuses.stream().allMatch(result -> result.status() == ConfirmedRabbitPublisher.PublicationStatus.CONFIRMED),
                "real Broker must confirm each routed publication");
    }

    private static void waitForSuccess(JdbcTaskRepository tasks, UUID id) throws InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (System.nanoTime() < deadline) {
            var state = tasks.findById(id).orElseThrow().status();
            if (state == TaskStatus.SUCCESS) { return; }
            require(state != TaskStatus.FAILED, "task unexpectedly failed");
            Thread.sleep(50);
        }
        throw new AssertionError("task did not complete");
    }

    private static void require(boolean condition, String detail) {
        if (!condition) { throw new AssertionError(detail); }
    }

    private static final class AlignedRead extends JdbcTemplate {
        private final CyclicBarrier rendezvous;
        private boolean first = true;

        AlignedRead(HikariDataSource source, CyclicBarrier rendezvous) {
            super(source);
            this.rendezvous = rendezvous;
        }

        @Override
        public <T> List<T> query(String sql, RowMapper<T> mapper, Object... arguments) {
            var rows = super.query(sql, mapper, arguments);
            if (first && sql.startsWith("SELECT event_id, task_id") && !rows.isEmpty()) {
                first = false;
                try { rendezvous.await(8, TimeUnit.SECONDS); }
                catch (Exception failure) { throw new IllegalStateException("could not align candidate reads", failure); }
            }
            return rows;
        }
    }
}
