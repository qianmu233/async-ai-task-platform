package com.example.aitask.ratelimit;

import com.example.aitask.api.TaskController;
import com.example.aitask.service.TaskMetrics;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.web.method.HandlerMethod;
import org.springframework.web.servlet.HandlerInterceptor;

public final class SubmissionRateLimitInterceptor implements HandlerInterceptor {
    private final SubmissionRateLimiter limiter;
    private final TaskMetrics metrics;

    public SubmissionRateLimitInterceptor(SubmissionRateLimiter limiter) { this(limiter, TaskMetrics.NOOP); }

    public SubmissionRateLimitInterceptor(SubmissionRateLimiter limiter, TaskMetrics metrics) {
        this.limiter = limiter;
        this.metrics = metrics;
    }

    @Override
    public boolean preHandle(HttpServletRequest request, HttpServletResponse response, Object handler) {
        if ("POST".equals(request.getMethod()) && handler instanceof HandlerMethod method
                && method.getBeanType() == TaskController.class && method.getMethod().getName().equals("submit")) {
            // Only the direct transport peer. Forwarded/X-Forwarded-For/client identity headers are ignored.
            long started = System.nanoTime();
            try {
                var decision = limiter.acquire(request.getRemoteAddr());
                metrics.count("admission", decision.allowed() ? "allowed" : "limited", 1);
                if (!decision.allowed()) { throw RateLimitException.exceeded(decision.retryAfterSeconds()); }
            } catch (RateLimitException failure) {
                if (failure.retryAfterSeconds() <= 0) { metrics.count("admission", "redis_unavailable", 1); }
                throw failure;
            } finally {
                metrics.stage("submit.redis", System.nanoTime() - started);
            }
        }
        return true;
    }
}
