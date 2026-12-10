package com.example.aitask.outbox;

import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.TransactionTemplate;
import java.util.Objects;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.List;
import java.util.UUID;
import java.time.Instant;
import java.time.LocalDateTime;
import java.time.ZoneOffset;

/** DB time + version CAS. No row lock or transaction is held during broker I/O. */
public final class JdbcOutboxRepository implements OutboxRepository {
    public static final String INSERT = """
            INSERT INTO ai_task_outbox
                (event_id, task_id, event_type, status, attempts, next_attempt_at, created_at, updated_at, version)
            VALUES (?, ?, 'TASK_SUBMITTED', 'PENDING', 0, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), 0)
            """;
    private static final String DUE = """
            ((status IN ('PENDING','RETRY') AND next_attempt_at <= UTC_TIMESTAMP(6))
             OR (status = 'DISPATCHING' AND locked_until <= UTC_TIMESTAMP(6)))
            """;
    private static final String OWNED = """
            WHERE event_id = ? AND status = 'DISPATCHING' AND claim_token = ?
                  AND locked_until > UTC_TIMESTAMP(6)
            """;
    private final JdbcTemplate jdbc;
    private final TransactionTemplate transaction;
    private final OutboxSettings settings;
    private final UUID taskScope;
    private final String acceptancePrefix;
    private final boolean failPendingOnIsolation;
    private record Candidate(UUID id, UUID taskId, String type, int attempts, long version, Instant createdAt, Instant readyAt) {
        Claim claim(UUID token) { return new Claim(id, taskId, type, attempts + 1, token, createdAt, readyAt); }
    }

    public JdbcOutboxRepository(JdbcTemplate jdbc, PlatformTransactionManager manager, OutboxSettings settings) {
        this(jdbc, manager, settings, null);
    }

    /** Optional narrow scope for targeted dispatch/data-isolated acceptance; the production scheduler uses no scope. */
    public JdbcOutboxRepository(JdbcTemplate jdbc, PlatformTransactionManager manager, OutboxSettings settings, UUID taskScope) {
        this(jdbc, manager, settings, taskScope, "");
    }

    public JdbcOutboxRepository(JdbcTemplate jdbc, PlatformTransactionManager manager, OutboxSettings settings,
                               UUID taskScope, String acceptancePrefix) {
        this(jdbc, manager, settings, taskScope, acceptancePrefix, false);
    }

    public JdbcOutboxRepository(JdbcTemplate jdbc, PlatformTransactionManager manager, OutboxSettings settings,
                               UUID taskScope, String acceptancePrefix, boolean failPendingOnIsolation) {
        this.acceptancePrefix = com.example.aitask.service.TaskInputRules.validateAcceptancePrefix(acceptancePrefix);
        this.jdbc = jdbc;
        this.settings = settings;
        this.taskScope = taskScope;
        this.failPendingOnIsolation = failPendingOnIsolation;
        transaction = new TransactionTemplate(manager);
        transaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
        transaction.setIsolationLevel(TransactionDefinition.ISOLATION_READ_COMMITTED);
        transaction.setTimeout(10);
    }

    public void verifySchema() {
        // Read-only startup gate: missing/unmigrated schema cannot fall back to direct publishing.
        jdbc.queryForList("""
                SELECT event_id, task_id, event_type, status, attempts, next_attempt_at, claim_token,
                       locked_until, sent_at, isolated_at, last_error_code, created_at, updated_at, version
                FROM ai_task_outbox WHERE 1 = 0
                """);
    }

    public record Backlog(long pending, long retry, long dispatching, long isolated) { }

    public Backlog backlog() {
        String filter = acceptancePrefix.isEmpty() ? "" :
                " AND task_id IN (SELECT task_id FROM ai_text_task WHERE idempotency_key LIKE ?)";
        Object[] args = acceptancePrefix.isEmpty() ? new Object[0] : new Object[]{acceptancePrefix + "%"};
        return jdbc.queryForObject("""
                SELECT COUNT(CASE WHEN status='PENDING' THEN 1 END), COUNT(CASE WHEN status='RETRY' THEN 1 END),
                       COUNT(CASE WHEN status='DISPATCHING' THEN 1 END), COUNT(CASE WHEN status='ISOLATED' THEN 1 END)
                FROM ai_task_outbox WHERE status IN ('PENDING','RETRY','DISPATCHING','ISOLATED')
                """ + filter, (row, number) -> new Backlog(row.getLong(1), row.getLong(2), row.getLong(3), row.getLong(4)), args);
    }

    @Override
    public Acquisition claim() {
        return Objects.requireNonNull(transaction.execute(tx -> {
            var rows = candidates(1);
            if (rows.isEmpty()) { return Acquisition.empty(); }
            Candidate row = rows.get(0);
            if (row.attempts() >= settings.maxAttempts()) {
                return new Acquisition(null, isolateExpired(row));
            }
            UUID token = UUID.randomUUID();
            int count = jdbc.update("""
                    UPDATE ai_task_outbox SET status = 'DISPATCHING', attempts = attempts + 1, claim_token = ?,
                        locked_until = TIMESTAMPADD(MICROSECOND, ?, UTC_TIMESTAMP(6)),
                        updated_at = UTC_TIMESTAMP(6), version = version + 1
                    WHERE event_id = ? AND version = ? AND
                    """ + DUE, token.toString(), settings.leaseMillis() * 1000, row.id().toString(), row.version());
            return changed(count) ? new Acquisition(row.claim(token), false)
                    : Acquisition.empty();
        }));
    }

    public Batch claimBatch(int limit) {
        validateBatchSize(limit);
        return Objects.requireNonNull(transaction.execute(tx -> {
            var rows = candidates(limit);
            var eligible = rows.stream().filter(row -> row.attempts() < settings.maxAttempts()).toList();
            int isolated = 0;
            // Exhausted rows are rare. Keep their owner/task transition atomic using the existing CAS.
            for (var row : rows.stream().filter(r -> r.attempts() >= settings.maxAttempts())
                    .sorted(Comparator.comparing(r -> r.id().toString())).toList()) {
                if (isolateExpired(row)) { isolated++; }
            }
            if (eligible.isEmpty()) { return new Batch(List.of(), isolated); }

            UUID token = UUID.randomUUID();
            var arguments = new ArrayList<Object>();
            arguments.add(token.toString());
            arguments.add(settings.leaseMillis() * 1000);
            eligible.forEach(row -> arguments.add(row.id().toString()));
            for (var row : eligible) {
                arguments.add(row.id().toString());
                arguments.add(row.version());
            }
            int affected = jdbc.update("""
                    UPDATE ai_task_outbox SET status='DISPATCHING', attempts=attempts+1, claim_token=?,
                        locked_until=TIMESTAMPADD(MICROSECOND, ?, UTC_TIMESTAMP(6)),
                        updated_at=UTC_TIMESTAMP(6), version=version+1
                    WHERE event_id IN (
                    """ + placeholders(eligible.size(), "?") + ") AND (event_id, version) IN ("
                    + placeholders(eligible.size(), "(?,?)") + ") AND " + DUE, arguments.toArray());
            if (affected < 0 || affected > eligible.size()) {
                throw new DataIntegrityViolationException("Invalid Outbox batch claim count");
            }
            if (affected == eligible.size()) { return new Batch(eligible.stream().map(row -> row.claim(token)).toList(), isolated); }
            if (affected == 0) { return new Batch(List.of(), isolated); }

            // A competitor won part of the snapshot. Only publish rows bearing this transaction's token.
            var ids = new ArrayList<Object>();
            ids.add(token.toString());
            eligible.forEach(row -> ids.add(row.id().toString()));
            var owned = new java.util.HashSet<>(jdbc.queryForList(
                    "SELECT event_id FROM ai_task_outbox WHERE claim_token=? AND event_id IN ("
                            + placeholders(eligible.size(), "?") + ")", String.class, ids.toArray()));
            if (owned.size() != affected) { throw new DataIntegrityViolationException("Outbox batch ownership mismatch"); }
            return new Batch(eligible.stream().filter(row -> owned.contains(row.id().toString()))
                    .map(row -> row.claim(token)).toList(), isolated);
        }));
    }

    private boolean isolateExpired(Candidate row) {
        boolean isolated = changed(jdbc.update("""
                UPDATE ai_task_outbox SET status = 'ISOLATED', claim_token = NULL, locked_until = NULL,
                    isolated_at = UTC_TIMESTAMP(6), last_error_code = 'ATTEMPTS_EXHAUSTED',
                    updated_at = UTC_TIMESTAMP(6), version = version + 1
                WHERE event_id = ? AND version = ? AND
                """ + DUE, row.id().toString(), row.version()));
        if (isolated) { failPendingTask(row.taskId()); }
        return isolated;
    }

    private List<Candidate> candidates(int limit) {
        var arguments = new ArrayList<Object>();
        String pending = candidateFor("PENDING", "next_attempt_at", limit, arguments);
        String retry = candidateFor("RETRY", "next_attempt_at", limit, arguments);
        String expired = candidateFor("DISPATCHING", "locked_until", limit, arguments);
        arguments.add(limit);
        // Each branch uses its time index and sorts at most three bounded lists combined.
        return jdbc.query("SELECT event_id, task_id, event_type, attempts, version, created_at, ready_at FROM ("
                        + pending + " UNION ALL " + retry + " UNION ALL " + expired
                        + ") ready ORDER BY ready_at, event_id LIMIT ?", (row, number) -> new Candidate(
                UUID.fromString(row.getString("event_id")), UUID.fromString(row.getString("task_id")),
                row.getString("event_type"), row.getInt("attempts"), row.getLong("version"),
                row.getObject("created_at", LocalDateTime.class).toInstant(ZoneOffset.UTC),
                row.getObject("ready_at", LocalDateTime.class).toInstant(ZoneOffset.UTC)), arguments.toArray());
    }

    private String candidateFor(String status, String dueColumn, int limit, List<Object> arguments) {
        arguments.add(status);
        if (taskScope != null) { arguments.add(taskScope.toString()); }
        if (!acceptancePrefix.isEmpty()) { arguments.add(acceptancePrefix + "%"); }
        String scope = (taskScope == null ? "" : " AND task_id = ?") + (acceptancePrefix.isEmpty() ? ""
                : " AND task_id IN (SELECT task_id FROM ai_text_task WHERE idempotency_key LIKE ?)");
        arguments.add(limit);
        return "(SELECT event_id, task_id, event_type, attempts, version, created_at, " + dueColumn + " AS ready_at"
                + " FROM ai_task_outbox WHERE status = ? AND " + dueColumn + " <= UTC_TIMESTAMP(6)"
                + scope + " ORDER BY " + dueColumn + ", event_id LIMIT ?)";
    }

    public int markSentBatch(List<Claim> claims) {
        if (claims.isEmpty()) { return 0; }
        validateBatchSize(claims.size());
        UUID token = claims.get(0).token();
        if (claims.stream().anyMatch(claim -> !token.equals(claim.token()))) {
            throw new IllegalArgumentException("Confirmed claims must come from one batch");
        }
        var arguments = new ArrayList<Object>();
        arguments.add(token.toString());
        claims.forEach(claim -> arguments.add(claim.eventId().toString()));
        return Objects.requireNonNull(transaction.execute(tx -> jdbc.update("""
                UPDATE ai_task_outbox SET status='SENT', claim_token=NULL, locked_until=NULL,
                    sent_at=UTC_TIMESTAMP(6), last_error_code=NULL, updated_at=UTC_TIMESTAMP(6), version=version+1
                WHERE status='DISPATCHING' AND claim_token=? AND locked_until > UTC_TIMESTAMP(6)
                    AND event_id IN (
                """ + placeholders(claims.size(), "?") + ")", arguments.toArray())));
    }

    private static String placeholders(int count, String placeholder) {
        return String.join(",", Collections.nCopies(count, placeholder));
    }

    private static void validateBatchSize(int limit) {
        if (limit < 1 || limit > 100) { throw new IllegalArgumentException("Outbox claim window must be 1-100"); }
    }

    @Override
    public boolean markSent(Claim claim) {
        return Objects.requireNonNull(transaction.execute(tx -> changed(jdbc.update("""
                UPDATE ai_task_outbox SET status = 'SENT', claim_token = NULL, locked_until = NULL,
                    sent_at = UTC_TIMESTAMP(6), last_error_code = NULL, updated_at = UTC_TIMESTAMP(6), version = version + 1
                """ + OWNED, claim.eventId().toString(), claim.token().toString()))));
    }

    @Override
    public boolean markFailure(Claim claim, String code, long retryDelayMillis, boolean isolate) {
        if (!code.matches("[A-Z_]{1,64}") || retryDelayMillis < 0 || retryDelayMillis > settings.maxBackoffMillis()) {
            throw new IllegalArgumentException("Invalid Outbox failure code or backoff");
        }
        return Objects.requireNonNull(transaction.execute(tx -> {
            boolean updated = changed(jdbc.update("""
                UPDATE ai_task_outbox SET status = ?, claim_token = NULL, locked_until = NULL,
                    next_attempt_at = TIMESTAMPADD(MICROSECOND, ?, UTC_TIMESTAMP(6)),
                    isolated_at = CASE WHEN ? = 'ISOLATED' THEN UTC_TIMESTAMP(6) ELSE NULL END,
                    last_error_code = ?, updated_at = UTC_TIMESTAMP(6), version = version + 1
                """ + OWNED, isolate ? "ISOLATED" : "RETRY", retryDelayMillis * 1000,
                isolate ? "ISOLATED" : "RETRY", code, claim.eventId().toString(), claim.token().toString()));
            if (updated && isolate) { failPendingTask(claim.taskId()); }
            return updated;
        }));
    }

    private void failPendingTask(UUID taskId) {
        if (!failPendingOnIsolation) { return; }
        changed(jdbc.update("""
                UPDATE ai_text_task SET status='FAILED', error_code='DISPATCH_EXHAUSTED',
                    completed_at=UTC_TIMESTAMP(6), version=version+1
                WHERE task_id=? AND status='PENDING'
                """, taskId.toString()));
    }

    private boolean changed(int count) {
        if (count < 0 || count > 1) { throw new DataIntegrityViolationException("Outbox update must affect at most one event"); }
        return count == 1;
    }
}
