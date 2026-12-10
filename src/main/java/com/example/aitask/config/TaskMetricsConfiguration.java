package com.example.aitask.config;

import io.micrometer.core.instrument.binder.MeterBinder;
import io.micrometer.core.instrument.binder.jvm.ExecutorServiceMetrics;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import java.util.List;
import java.util.concurrent.ThreadPoolExecutor;

@Configuration(proxyBeanMethods = false)
public class TaskMetricsConfiguration {
    @Bean
    MeterBinder localTaskPoolMetrics(ThreadPoolExecutor taskExecutor) {
        return new ExecutorServiceMetrics(taskExecutor, "task-local", List.of());
    }
}
