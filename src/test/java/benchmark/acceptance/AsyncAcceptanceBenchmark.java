package benchmark.acceptance;

import com.example.aitask.AiTaskPlatformApplication;
import com.example.aitask.api.TaskController;
import com.example.aitask.domain.TaskStatus;
import com.example.aitask.model.ModelClient;
import com.example.aitask.model.OpenAiCompatibleModelClient;
import com.example.aitask.repository.TaskRepository;
import com.example.aitask.service.TaskService;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import org.springframework.boot.SpringApplication;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

import java.io.*;
import java.net.*;
import java.net.http.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.time.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Collectors;

/** Opt-in standalone benchmark. Not discovered as a JUnit test or by production component scanning. */
public final class AsyncAcceptanceBenchmark {
    static final ObjectMapper JSON = new ObjectMapper();
    static final String INPUT = "请概括异步任务受理与完整执行的区别。Benchmark fixed input v1.";
    static final String OUTPUT = "[BENCH HTTP] " + INPUT;
    static final String TOKEN = "local-benchmark-only";
    static final int POLL_MS = 10;

    public static void main(String[] args) throws Exception {
        switch (args[0]) {
            case "provider" -> provider(Path.of(args[1]));
            case "server" -> server(args[1], args[2], Path.of(args[3]));
            case "suite" -> new Suite(Path.of(args[1]), Integer.parseInt(args[2]),
                    Integer.parseInt(args[3]), Integer.parseInt(args[4])).run();
            default -> throw new IllegalArgumentException("Unknown benchmark command");
        }
    }

    @Configuration(proxyBeanMethods = false)
    @Import(SynchronousController.class)
    public static class SynchronousFixture { }

    @RestController
    public static class SynchronousController {
        private final TaskService synchronous;
        public SynchronousController(TaskRepository repository, ModelClient model) {
            // Existing public constructor; original validation, registration and TaskWorker run inline.
            synchronous = new TaskService(repository, model, Runnable::run);
        }
        @PostMapping("/benchmark/sync/tasks")
        public ResponseEntity<TaskController.SubmitResponse> submit(@RequestBody TaskController.SubmitRequest request) {
            var registered = synchronous.submit(request.idempotencyKey(), request.input());
            var finished = synchronous.get(registered.task().id());
            return ResponseEntity.status(finished.status() == TaskStatus.SUCCESS ? 200 : 503)
                    .location(URI.create("/api/tasks/" + finished.id()))
                    .body(new TaskController.SubmitResponse(finished.id(), finished.status(), registered.created()));
        }
    }

    static void server(String mode, String modelUrl, Path ready) throws Exception {
        require(Set.of("sync", "asyn").contains(mode), "Invalid server mode");
        URI uri = URI.create(modelUrl);
        require("127.0.0.1".equals(uri.getHost()) && "http".equals(uri.getScheme()), "Loopback model required");
        var sources = mode.equals("sync")
                ? new Class<?>[]{AiTaskPlatformApplication.class, SynchronousFixture.class}
                : new Class<?>[]{AiTaskPlatformApplication.class};
        var app = new SpringApplication(sources);
        var context = app.run("--spring.config.location=classpath:/application.yml", "--debug=false",
                "--spring.main.banner-mode=off", "--logging.level.root=WARN",
                "--server.address=127.0.0.1", "--server.port=0", "--server.forward-headers-strategy=NONE",
                "--server.tomcat.threads.max=" + Integer.getInteger("benchmark.tomcat.threads", 32),
                "--server.tomcat.threads.min-spare=8",
                "--server.tomcat.accept-count=128", "--server.tomcat.max-connections=1024",
                "--platform.storage.mode=memory", "--platform.messaging.mode=local",
                "--platform.outbox.enabled=false", "--platform.rate-limit.enabled=false",
                "--platform.acceptance.key-prefix=", "--platform.execution.workers=" + Integer.getInteger("benchmark.local.workers", 2),
                "--platform.execution.queue-capacity=" + Integer.getInteger("benchmark.local.queue", 64),
                "--platform.execution.timeout-enabled=true",
                "--platform.execution.timeout-ms=60000", "--platform.execution.timeout-check-ms=1000",
                "--platform.model.mode=openai-compatible", "--platform.model.base-url=" + modelUrl,
                "--platform.model.api-key=" + TOKEN, "--platform.model.name=benchmark-local",
                "--platform.model.connect-timeout-ms=500", "--platform.model.request-timeout-ms=5000",
                "--platform.model.max-response-bytes=4096");
        require(context.getBean(ModelClient.class) instanceof OpenAiCompatibleModelClient, "Real HTTP adapter required");
        writeJson(ready, Map.of("pid", ProcessHandle.current().pid(), "port",
                context.getEnvironment().getProperty("local.server.port"), "mode", mode, "modelUrl", modelUrl));
    }

    static void provider(Path output) throws Exception {
        AtomicInteger delay = new AtomicInteger(300), active = new AtomicInteger(), calls = new AtomicInteger(), errors = new AtomicInteger();
        var executor = Executors.newFixedThreadPool(16);
        var log = Files.newBufferedWriter(output.resolve("provider-requests.jsonl"), StandardCharsets.UTF_8, StandardOpenOption.CREATE_NEW);
        var server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 64);
        server.setExecutor(executor);
        server.createContext("/control", exchange -> {
            try {
                if (exchange.getRequestMethod().equals("POST")) {
                    require(active.get() == 0, "Cannot change model delay with active requests");
                    int value = JSON.readTree(exchange.getRequestBody()).path("delayMs").asInt();
                    require(Set.of(300, 500, 1000).contains(value), "Unsupported delay");
                    delay.set(value);
                }
                byte[] body = JSON.writeValueAsBytes(Map.of("delayMs", delay.get(), "calls", calls.get(),
                        "active", active.get(), "errors", errors.get()));
                exchange.getResponseHeaders().set("Content-Type", "application/json");
                exchange.sendResponseHeaders(200, body.length); exchange.getResponseBody().write(body);
            } catch (Exception invalid) { exchange.sendResponseHeaders(409, -1); }
            finally { exchange.close(); }
        });
        server.createContext("/v1/chat/completions", exchange -> {
            int id = calls.incrementAndGet(), configured = delay.get();
            long begin = System.nanoTime(), sleepBegin = 0, sleepEnd = 0;
            String started = Instant.now().toString(), error = "";
            active.incrementAndGet();
            try {
                require(exchange.getRequestMethod().equals("POST"), "Invalid provider method");
                require(("Bearer " + TOKEN).equals(exchange.getRequestHeaders().getFirst("Authorization")), "Invalid local token");
                JsonNode request = JSON.readTree(exchange.getRequestBody());
                require(request.path("model").asText().equals("benchmark-local")
                        && !request.path("stream").asBoolean() && request.path("n").asInt() == 1
                        && request.path("messages").size() == 1
                        && request.path("messages").get(0).path("content").asText().equals(INPUT), "Provider payload mismatch");
                sleepBegin = System.nanoTime(); Thread.sleep(configured); sleepEnd = System.nanoTime();
                byte[] body = JSON.writeValueAsBytes(Map.of("choices", List.of(Map.of("index", 0,
                        "finish_reason", "stop", "message", Map.of("role", "assistant", "content", OUTPUT)))));
                exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
                exchange.sendResponseHeaders(200, body.length); exchange.getResponseBody().write(body);
            } catch (Exception failure) {
                error = failure.getClass().getSimpleName(); errors.incrementAndGet();
                if (failure instanceof InterruptedException) { Thread.currentThread().interrupt(); }
            } finally {
                exchange.close();
                try {
                    synchronized (log) {
                        log.write(JSON.writeValueAsString(Map.of("call", id, "startedUtc", started,
                                "configuredDelayMs", configured, "actualSleepMs", sleepEnd > 0 ? (sleepEnd - sleepBegin) / 1e6 : -1,
                                "handlerMs", (System.nanoTime() - begin) / 1e6, "error", error)));
                        log.newLine(); log.flush();
                    }
                } finally { active.decrementAndGet(); }
            }
        });
        server.start();
        writeJson(output.resolve("provider-ready.json"), Map.of("pid", ProcessHandle.current().pid(), "port", server.getAddress().getPort()));
        Runtime.getRuntime().addShutdownHook(new Thread(() -> { server.stop(0); executor.shutdownNow(); try { log.close(); } catch (IOException ignored) { } }));
        new CountDownLatch(1).await();
    }

    public static final class Sample {
        public String run, mode, phase, startedUtc, key, taskId = "", finalStatus = "", error = "";
        public int delayMs, concurrency, round, index, wave, httpStatus, polls;
        public boolean httpSuccess, taskSuccess;
        public long postStartNs, postEndNs, terminalObservedNs;
        public double httpMs, observedCompletionMs = -1, serverQueueMs = -1, serverExecutionMs = -1, serverCompletionMs = -1;
        public String createdAt = "", startedAt = "", completedAt = "";
    }

    static final class Suite {
        final Path output;
        final int requests, warmup, rounds;
        final String run = UUID.randomUUID().toString();
        final ExecutorService clients = Executors.newFixedThreadPool(8);
        final HttpClient control = client(), syncClient = client(), asyncClient = client();
        final List<Process> children = new ArrayList<>();
        final List<Map<String, Object>> groups = new ArrayList<>();
        final List<Sample> all = new ArrayList<>();
        final Map<String, String> bases = new HashMap<>();
        String provider;
        Suite(Path output, int requests, int warmup, int rounds) {
            this.output = output; this.requests = requests; this.warmup = warmup; this.rounds = rounds;
            require(requests >= 8 && requests % 8 == 0 && warmup >= 8 && warmup % 8 == 0 && rounds >= 3, "Invalid sampling plan");
        }
        void run() throws Exception {
            Map<String, Object> manifest = new LinkedHashMap<>();
            manifest.put("run", run); manifest.put("startedUtc", Instant.now().toString());
            manifest.put("java", System.getProperty("java.runtime.version")); manifest.put("javaHome", System.getProperty("java.home"));
            manifest.put("os", System.getProperty("os.name")); manifest.put("osVersion", System.getProperty("os.version"));
            manifest.put("arch", System.getProperty("os.arch")); manifest.put("logicalProcessors", Runtime.getRuntime().availableProcessors());
            manifest.put("input", INPUT); manifest.put("expectedOutput", OUTPUT);
            manifest.put("delaysMs", List.of(300, 500, 1000)); manifest.put("concurrencies", List.of(1, 4, 8));
            manifest.put("requestsPerModePerRound", requests); manifest.put("warmupPerModePerRound", warmup); manifest.put("rounds", rounds);
            manifest.put("workers", 2); manifest.put("queueCapacity", 64); manifest.put("pollMs", POLL_MS);
            manifest.put("jvmHeap", "-Xms128m -Xmx256m (driver, provider, sync, async)");
            manifest.put("httpVersion", "HTTP/1.1; keep-alive; separate reused clients for sync and async; connect=2s; request=15s");
            manifest.put("modelSettings", "HTTP/1.1; connect=500ms; request=5000ms; maxResponse=4096; redirects=NEVER");
            manifest.put("tomcat", "maxThreads=32,minSpareThreads=8,acceptCount=128,maxConnections=1024");
            manifest.put("topology", "4 JVMs: driver + shared provider + independent sync Spring Boot + independent async Spring Boot; only one mode loaded at a time");
            manifest.put("statistic", "nearest-rank; pooled raw samples; successful HTTP samples; HTTP RPS=sum successes/sum per-wave HTTP windows; task RPS=sum verified completions/sum wave durations including polling/result verification");
            manifest.put("limits", List.of("Finite closed batches, drained before next wave; not sustained overload/capacity", "Synchronous inline worker versus default asynchronous two workers; concurrency resource differs", "Same response fields but SUCCESS/200 versus submission status/202", "Task observations include polling and batch coordination; server timestamps use wall clock", "No MySQL/RabbitMQ/Redis/paid provider; not model inference acceleration"));
            try {
                Files.createDirectories(output.resolve("raw"));
                var providerInfo = launch("provider", output.resolve("provider-ready.json"), output.toString());
                provider = "http://127.0.0.1:" + providerInfo.path("port").asInt();
                manifest.put("provider", providerInfo);
                for (String mode : List.of("sync", "asyn")) {
                    var info = launch("server", output.resolve(mode + "-ready.json"), mode, provider + "/v1", output.resolve(mode + "-ready.json").toString());
                    bases.put(mode, "http://127.0.0.1:" + info.path("port").asInt()); manifest.put(mode, info);
                    var readiness = call(control, bases.get(mode) + "/api/tasks/" + UUID.randomUUID(), null);
                    require(readiness.statusCode() == 404, "HTTP readiness failed");
                }
                require(children.stream().map(Process::pid).distinct().count() == 3, "Distinct child JVMs required");
                List<int[]> cells = new ArrayList<>();
                for (int d : new int[]{300, 500, 1000}) { for (int c : new int[]{1, 4, 8}) { cells.add(new int[]{d, c}); } }
                Collections.shuffle(cells, new Random(20261029L));
                manifest.put("cellOrder", cells.stream().map(v -> List.of(v[0], v[1])).toList());
                writeJson(output.resolve("manifest.json"), manifest);
                int cell = 0;
                for (int[] setting : cells) {
                    int delay = setting[0], concurrency = setting[1];
                    require(providerState().path("active").asInt() == 0, "Provider not drained");
                    require(call(control, provider + "/control", JSON.writeValueAsBytes(Map.of("delayMs", delay))).statusCode() == 200, "Delay configuration failed");
                    for (int round = 1; round <= rounds; round++) {
                        List<String> order = (cell + round) % 2 == 0 ? List.of("sync", "asyn") : List.of("asyn", "sync");
                        for (String mode : order) {
                            group(delay, concurrency, round, mode, "warm", warmup);
                            group(delay, concurrency, round, mode, "test", requests);
                        }
                    }
                    cell++;
                }
                long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
                while (providerState().path("active").asInt() != 0 && System.nanoTime() < deadline) { Thread.sleep(10); }
                var providerFinal = providerState();
                long expectedCalls = (long) 9 * 2 * rounds * (requests + warmup);
                boolean passed = all.stream().allMatch(s -> s.httpSuccess && s.taskSuccess)
                        && all.size() == expectedCalls && providerFinal.path("calls").asLong() == expectedCalls
                        && providerFinal.path("errors").asInt() == 0 && providerFinal.path("active").asInt() == 0;
                var result = new LinkedHashMap<String, Object>();
                result.put("passed", passed); result.put("run", run); result.put("expectedProviderCalls", expectedCalls);
                result.put("providerFinal", providerFinal); result.put("groups", groups);
                result.put("finishedUtc", Instant.now().toString());
                writeJson(output.resolve("result.json"), result);
                writeJson(output.resolve("failures.json"), all.stream().filter(s -> !s.httpSuccess || !s.taskSuccess).toList());
                System.out.println("BENCHMARK_FINISHED passed=" + passed + " providerCalls=" + providerFinal.path("calls") + " output=" + output);
                require(passed, "Benchmark invariants failed; raw results retained");
            } catch (Exception | AssertionError failure) {
                writeJson(output.resolve("run-error.json"), Map.of("type", failure.getClass().getSimpleName(), "message", String.valueOf(failure.getMessage()), "atUtc", Instant.now().toString()));
                throw failure;
            } finally {
                clients.shutdownNow();
                List<Map<String, Object>> stopped = new ArrayList<>();
                for (int i = children.size() - 1; i >= 0; i--) {
                    Process child = children.get(i); child.destroy();
                    if (!child.waitFor(10, TimeUnit.SECONDS)) { child.destroyForcibly(); child.waitFor(5, TimeUnit.SECONDS); }
                    stopped.add(Map.of("pid", child.pid(), "alive", child.isAlive()));
                }
                writeJson(output.resolve("cleanup.json"), stopped);
            }
        }
        JsonNode launch(String command, Path ready, String... args) throws Exception {
            String label = command.equals("provider") ? "provider" : args[0];
            var invocation = new ArrayList<>(List.of(Path.of(System.getProperty("java.home"), "bin", "java.exe").toString(),
                    "-Xms128m", "-Xmx256m", "-cp", System.getProperty("java.class.path"), AsyncAcceptanceBenchmark.class.getName(), command));
            invocation.addAll(Arrays.asList(args));
            var builder = new ProcessBuilder(invocation);
            builder.environment().keySet().removeIf(k -> k.startsWith("MODEL_") || k.startsWith("TASK_") || k.startsWith("AI_TASK_")
                    || k.startsWith("MYSQL_") || k.startsWith("RABBITMQ_") || k.startsWith("REDIS_") || k.startsWith("SPRING_")
                    || Set.of("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "DEBUG", "SERVER_PORT", "SERVER_ADDRESS").contains(k));
            builder.redirectErrorStream(true).redirectOutput(output.resolve(label + ".log").toFile());
            Process child = builder.start(); children.add(child);
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(60);
            while (!Files.exists(ready)) {
                require(child.isAlive(), label + " exited during startup; see " + label + ".log");
                require(System.nanoTime() < deadline, label + " startup deadline"); Thread.sleep(100);
            }
            var info = JSON.readTree(Files.readString(ready));
            require(info.path("pid").asLong() == child.pid(), "Child identity mismatch");
            return info;
        }
        JsonNode providerState() throws Exception { return JSON.readTree(call(control, provider + "/control", null).body()); }

        void group(int delay, int concurrency, int round, String mode, String phase, int count) throws Exception {
            List<Sample> samples = new ArrayList<>();
            long httpWindows = 0, taskWindows = 0;
            HttpClient http = mode.equals("sync") ? syncClient : asyncClient;
            Path stem = output.resolve("raw").resolve(String.format(Locale.ROOT, "d%04d-c%d-r%d-%s-%s", delay, concurrency, round, mode, phase));
            try (var csv = Files.newBufferedWriter(Path.of(stem + ".csv"), StandardCharsets.UTF_8, StandardOpenOption.CREATE_NEW);
                 var jsonl = Files.newBufferedWriter(Path.of(stem + ".jsonl"), StandardCharsets.UTF_8, StandardOpenOption.CREATE_NEW)) {
                List<String> columns = new ArrayList<>(JSON.convertValue(new Sample(), LinkedHashMap.class).keySet());
                csv.write(String.join(",", columns)); csv.newLine();
                for (int offset = 0; offset < count; offset += concurrency) {
                    CountDownLatch ready = new CountDownLatch(concurrency), release = new CountDownLatch(1);
                    List<Future<Sample>> futures = new ArrayList<>();
                    for (int j = 0; j < concurrency; j++) {
                        int index = offset + j;
                        futures.add(clients.submit(() -> submit(http, mode, delay, concurrency, round, phase, index, ready, release)));
                    }
                    require(ready.await(5, TimeUnit.SECONDS), "Client wave barrier timed out");
                    long waveBegin = System.nanoTime(); release.countDown();
                    List<Sample> wave = new ArrayList<>();
                    for (var future : futures) { wave.add(future.get(25, TimeUnit.SECONDS)); }
                    httpWindows += wave.stream().mapToLong(s -> s.postEndNs).max().orElseThrow()
                            - wave.stream().mapToLong(s -> s.postStartNs).min().orElseThrow();
                    awaitTasks(http, mode, wave);
                    taskWindows += System.nanoTime() - waveBegin;
                    for (Sample sample : wave) {
                        samples.add(sample); all.add(sample);
                        String row = JSON.writeValueAsString(sample); jsonl.write(row); jsonl.newLine();
                        Map<?, ?> values = JSON.convertValue(sample, LinkedHashMap.class);
                        csv.write(columns.stream().map(c -> csvValue(values.get(c))).collect(Collectors.joining(","))); csv.newLine();
                    }
                    csv.flush(); jsonl.flush();
                    require(wave.stream().allMatch(s -> s.httpSuccess && s.taskSuccess), "Request/task failed; group raw records retained");
                }
            }
            var summary = summarize(samples, httpWindows, taskWindows);
            summary.put("delayMs", delay); summary.put("concurrency", concurrency); summary.put("round", round);
            summary.put("mode", mode); summary.put("phase", phase); groups.add(summary);
            writeJson(Path.of(stem + "-summary.json"), summary);
            writeJson(output.resolve("progress.json"), Map.of("atUtc", Instant.now().toString(), "lastGroup", summary,
                    "completedGroups", groups.size(), "expectedGroups", 9 * rounds * 4));
            System.out.printf(Locale.ROOT, "GROUP delay=%d c=%d r=%d %s %s n=%d httpP95=%.3f completionP95=%.3f%n", delay, concurrency,
                    round, mode, phase, count, ((Number) ((Map<?, ?>) summary.get("httpLatencyMs")).get("p95")).doubleValue(),
                    ((Number) ((Map<?, ?>) summary.get("observedCompletionMs")).get("p95")).doubleValue());
        }
        Sample submit(HttpClient http, String mode, int delay, int concurrency, int round, String phase, int index,
                      CountDownLatch ready, CountDownLatch release) throws Exception {
            Sample s = new Sample(); s.run = run; s.mode = mode; s.delayMs = delay; s.concurrency = concurrency;
            s.round = round; s.phase = phase; s.index = index; s.wave = index / concurrency;
            s.key = String.format(Locale.ROOT, "p11:%s:%04d:%d:%02d:%s:%04d:%s", run, delay, concurrency, round, mode, index, phase);
            byte[] payload = JSON.writeValueAsBytes(Map.of("idempotencyKey", s.key, "input", INPUT));
            ready.countDown(); release.await(); s.startedUtc = Instant.now().toString(); s.postStartNs = System.nanoTime();
            try {
                var response = call(http, bases.get(mode) + (mode.equals("sync") ? "/benchmark/sync/tasks" : "/api/tasks"), payload);
                s.postEndNs = System.nanoTime(); s.httpStatus = response.statusCode();
                var body = JSON.readTree(response.body()); s.taskId = body.path("taskId").asText();
                s.httpSuccess = s.httpStatus == (mode.equals("sync") ? 200 : 202) && body.path("created").asBoolean()
                        && s.taskId.matches("[0-9a-f-]{36}") && (!mode.equals("sync") || body.path("status").asText().equals("SUCCESS"));
                if (!s.httpSuccess) { s.error = "HTTP_CONTRACT:" + s.httpStatus + ":" + body.path("code").asText(); }
            } catch (Exception failure) {
                if (s.postEndNs == 0) { s.postEndNs = System.nanoTime(); }
                s.error = "POST:" + failure.getClass().getSimpleName();
            }
            s.httpMs = (s.postEndNs - s.postStartNs) / 1e6;
            return s;
        }
        void awaitTasks(HttpClient http, String mode, List<Sample> samples) throws Exception {
            Set<Sample> pending = samples.stream().filter(s -> !s.taskId.isEmpty()).collect(Collectors.toCollection(LinkedHashSet::new));
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(60);
            while (!pending.isEmpty() && System.nanoTime() < deadline) {
                for (var iterator = pending.iterator(); iterator.hasNext();) {
                    Sample s = iterator.next();
                    try {
                        var response = call(http, bases.get(mode) + "/api/tasks/" + s.taskId, null); s.polls++;
                        require(response.statusCode() == 200, "Status GET failed");
                        var state = JSON.readTree(response.body()); String status = state.path("status").asText();
                        if (!Set.of("SUCCESS", "FAILED").contains(status)) { continue; }
                        s.terminalObservedNs = System.nanoTime(); s.observedCompletionMs = (s.terminalObservedNs - s.postStartNs) / 1e6;
                        s.finalStatus = status; s.createdAt = state.path("createdAt").asText();
                        s.startedAt = state.path("startedAt").asText(); s.completedAt = state.path("completedAt").asText();
                        s.serverQueueMs = between(s.createdAt, s.startedAt); s.serverExecutionMs = between(s.startedAt, s.completedAt);
                        s.serverCompletionMs = between(s.createdAt, s.completedAt);
                        var result = call(http, bases.get(mode) + "/api/tasks/" + s.taskId + "/result", null);
                        s.taskSuccess = status.equals("SUCCESS") && result.statusCode() == 200
                                && JSON.readTree(result.body()).path("output").asText().equals(OUTPUT);
                        if (!s.taskSuccess) { s.error += ";TASK:" + status + ":" + state.path("errorCode").asText(); }
                        iterator.remove();
                    } catch (Exception failure) { s.error += ";POLL:" + failure.getClass().getSimpleName(); iterator.remove(); }
                }
                if (!pending.isEmpty()) { Thread.sleep(POLL_MS); }
            }
            for (Sample s : pending) { s.error += ";TASK_OBSERVATION_TIMEOUT"; }
        }
    }

    static Map<String, Object> summarize(List<Sample> samples, long httpWindows, long taskWindows) {
        var result = new LinkedHashMap<String, Object>();
        long httpSuccess = samples.stream().filter(s -> s.httpSuccess).count(), taskSuccess = samples.stream().filter(s -> s.taskSuccess).count();
        result.put("requests", samples.size()); result.put("httpResponses", samples.stream().filter(s -> s.httpStatus > 0).count());
        result.put("httpSuccess", httpSuccess); result.put("httpFailures", samples.size() - httpSuccess);
        result.put("clientExceptions", samples.stream().filter(s -> s.httpStatus == 0).count()); result.put("taskSuccess", taskSuccess);
        result.put("taskFailures", samples.size() - taskSuccess); result.put("httpWindowNs", httpWindows); result.put("taskWindowNs", taskWindows);
        result.put("httpBatchRps", httpSuccess * 1e9 / httpWindows); result.put("completeWorkloadRps", taskSuccess * 1e9 / taskWindows);
        result.put("httpLatencyMs", stats(samples.stream().filter(s -> s.httpSuccess).mapToDouble(s -> s.httpMs).toArray()));
        result.put("observedCompletionMs", stats(samples.stream().filter(s -> s.taskSuccess).mapToDouble(s -> s.observedCompletionMs).toArray()));
        result.put("serverQueueMs", stats(samples.stream().filter(s -> s.taskSuccess).mapToDouble(s -> s.serverQueueMs).toArray()));
        result.put("serverExecutionMs", stats(samples.stream().filter(s -> s.taskSuccess).mapToDouble(s -> s.serverExecutionMs).toArray()));
        result.put("serverCompletionMs", stats(samples.stream().filter(s -> s.taskSuccess).mapToDouble(s -> s.serverCompletionMs).toArray()));
        return result;
    }
    static Map<String, Object> stats(double[] values) {
        Arrays.sort(values);
        if (values.length == 0) { return Map.of("n", 0, "mean", -1, "p50", -1, "p95", -1); }
        return Map.of("n", values.length, "mean", Arrays.stream(values).average().orElseThrow(),
                "p50", values[(int) Math.ceil(values.length * .50) - 1], "p95", values[(int) Math.ceil(values.length * .95) - 1]);
    }
    static HttpClient client() { return HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2))
            .followRedirects(HttpClient.Redirect.NEVER).version(HttpClient.Version.HTTP_1_1).build(); }
    static HttpResponse<byte[]> call(HttpClient http, String url, byte[] body) throws IOException, InterruptedException {
        URI uri = URI.create(url); require(uri.getHost().equals("127.0.0.1") && uri.getScheme().equals("http"), "Only loopback HTTP allowed");
        var builder = HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds(15));
        if (body == null) { builder.GET(); } else { builder.header("Content-Type", "application/json").POST(HttpRequest.BodyPublishers.ofByteArray(body)); }
        return http.send(builder.build(), HttpResponse.BodyHandlers.ofByteArray());
    }
    static double between(String from, String to) { return Duration.between(Instant.parse(from), Instant.parse(to)).toNanos() / 1e6; }
    static String csvValue(Object value) { String v = String.valueOf(value == null ? "" : value); return "\"" + v.replace("\"", "\"\"") + "\""; }
    static void writeJson(Path file, Object value) throws IOException { JSON.writerWithDefaultPrettyPrinter().writeValue(file.toFile(), value); }
    static void require(boolean condition, String message) { if (!condition) { throw new IllegalStateException(message); } }
}
