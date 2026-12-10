package com.example.aitask.api;

import com.example.aitask.service.TaskMetrics;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;
import java.util.UUID;

@Component
public class SubmissionTimingFilter extends OncePerRequestFilter {
    private static final String API_PATH = "/api/tasks";
    private final TaskMetrics metrics;

    public SubmissionTimingFilter(ObjectProvider<TaskMetrics> metrics) {
        this.metrics = metrics.getIfAvailable(() -> TaskMetrics.NOOP);
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        return !"POST".equals(request.getMethod()) || !(request.getContextPath() + API_PATH).equals(request.getRequestURI());
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        long started = System.nanoTime();
        try { chain.doFilter(request, response); }
        finally {
            var location = response.getHeader("Location");
            long elapsed = System.nanoTime() - started;
            if (location != null && location.startsWith(API_PATH + "/")) {
                metrics.stage(UUID.fromString(location.substring(API_PATH.length() + 1)), "submit.http", elapsed);
            } else {
                metrics.stage("submit.http", elapsed);
            }
        }
    }
}
