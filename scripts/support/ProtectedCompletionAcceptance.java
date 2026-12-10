package lease;

import com.example.aitask.domain.TaskStatus;
import com.example.aitask.repository.JdbcTaskRepository;
import com.example.aitask.repository.TaskRepository;
import com.example.aitask.repository.TaskStateConflictException;
import com.zaxxer.hikari.HikariDataSource;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;

import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/** Isolated lab acceptance using two physical connections and the production repository. */
public final class ProtectedCompletionAcceptance {
    private static HikariDataSource source() {
        if (!"mysql".equals(System.getenv("AI_TASK_DB_HOST")) || !"ai_task_lab".equals(System.getenv("AI_TASK_DB_USERNAME"))) {
            throw new IllegalStateException("Dedicated lab database account required");
        }
        var pool = new HikariDataSource();
        pool.setJdbcUrl("jdbc:mysql://mysql:3306/ai_task_platform?connectionTimeZone=UTC&forceConnectionTimeZoneToSession=true");
        pool.setUsername(System.getenv("AI_TASK_DB_USERNAME"));
        pool.setPassword(System.getenv("AI_TASK_DB_PASSWORD"));
        pool.setMinimumIdle(0);
        pool.setMaximumPoolSize(1);
        pool.setConnectionTimeout(5000);
        return pool;
    }

    public static void main(String[] args) throws Exception {
        try (var left = source(); var right = source()) {
            var jdbc = new JdbcTemplate(left);
            var otherJdbc = new JdbcTemplate(right);
            long firstSession = jdbc.queryForObject("SELECT CONNECTION_ID()", Long.class);
            long secondSession = otherJdbc.queryForObject("SELECT CONNECTION_ID()", Long.class);
            require(firstSession != secondSession, "physical sessions must be distinct");
            var first = new JdbcTaskRepository(jdbc, new DataSourceTransactionManager(left), false, 1500);
            var second = new JdbcTaskRepository(otherJdbc, new DataSourceTransactionManager(right), false, 1500);
            var id = first.createOrGet("lease-lab:" + UUID.randomUUID(), "Check stale model completion").task().id();
            var threads = Executors.newFixedThreadPool(2);
            TaskRepository.Execution winner;
            try {
                var start = new CountDownLatch(1);
                var a = threads.submit(() -> compete(first, id, start));
                var b = threads.submit(() -> compete(second, id, start));
                start.countDown();
                var aResult = a.get(10, TimeUnit.SECONDS);
                var bResult = b.get(10, TimeUnit.SECONDS);
                require((aResult == null) != (bResult == null), "exactly one Worker can win");
                winner = aResult != null ? aResult : bResult;
            } finally {
                threads.shutdownNow();
            }
            var foreign = new TaskRepository.Execution(winner.task(), UUID.randomUUID(), winner.deadline());
            requireConflict(() -> second.succeedExecution(foreign, "wrong token"));
            Thread.sleep(1700);
            require(first.findById(id).orElseThrow().status() == TaskStatus.RUNNING, "scanner ran before the guard check");
            requireConflict(() -> first.succeedExecution(winner, "late before scan"));
            require(second.expireRunning(1, id) == 1 && first.expireRunning(1, id) == 0, "timeout must win once");
            requireConflict(() -> first.succeedExecution(winner, "late after scan"));
            var terminal = first.findById(id).orElseThrow();
            int version = jdbc.queryForObject("SELECT version FROM ai_text_task WHERE task_id=?", Integer.class, id.toString());
            require(terminal.status() == TaskStatus.FAILED && "TASK_TIMEOUT".equals(terminal.errorCode())
                    && terminal.output() == null && version == 2, "terminal state changed");
            System.out.printf("LEASE_RESULT {\"taskId\":\"%s\",\"sessions\":[%d,%d],\"claimWinners\":1,"
                    + "\"badTokenRejected\":true,\"staleBeforeScanRejected\":true,\"staleAfterScanRejected\":true,"
                    + "\"status\":\"FAILED\",\"error\":\"TASK_TIMEOUT\",\"version\":2}%n", id, firstSession, secondSession);
        }
    }

    private static TaskRepository.Execution compete(TaskRepository tasks, UUID taskId, CountDownLatch gate) throws Exception {
        gate.await();
        try { return tasks.claimExecution(taskId); }
        catch (TaskStateConflictException expected) { return null; }
    }

    private static void requireConflict(Runnable update) {
        try { update.run(); }
        catch (TaskStateConflictException expected) { return; }
        throw new AssertionError("stale or foreign update was accepted");
    }

    private static void require(boolean condition, String failure) {
        if (!condition) { throw new AssertionError(failure); }
    }
}
