package com.example.aitask.model;

import com.example.aitask.domain.TextTask;
import com.example.aitask.service.TaskMetrics;
import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.databind.*;
import java.io.ByteArrayOutputStream;
import java.net.http.*;
import java.nio.ByteBuffer;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.Flow;
import static com.example.aitask.model.ModelCallException.Kind.*;

/** One bounded, non-streaming Chat Completions request per invocation. No redirects or application retries. */
public final class OpenAiCompatibleModelClient implements ModelClient {
    private final OpenAiModelSettings settings;
    private final HttpClient http;
    private final ObjectMapper json;
    private final TaskMetrics metrics;
    public OpenAiCompatibleModelClient(OpenAiModelSettings settings, ObjectMapper mapper) {
        this(settings, mapper, TaskMetrics.NOOP);
    }

    public OpenAiCompatibleModelClient(OpenAiModelSettings settings, ObjectMapper mapper, TaskMetrics metrics) {
        this.settings = settings;
        this.metrics = metrics;
        this.json = mapper.copy().enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
                .enable(JsonParser.Feature.STRICT_DUPLICATE_DETECTION);
        this.http = HttpClient.newBuilder().connectTimeout(Duration.ofMillis(settings.connectTimeoutMillis()))
                .followRedirects(HttpClient.Redirect.NEVER).version(HttpClient.Version.HTTP_1_1).build();
    }
    @Override public String process(String input) {
        byte[] body;
        try {
            var payload = new LinkedHashMap<String, Object>();
            payload.put("model", settings.model());
            payload.put("stream", false);
            payload.put("n", 1);
            payload.put("messages", List.of(Map.of("role", "user", "content", input)));
            if (settings.maxOutputTokens() > 0) { payload.put("max_tokens", settings.maxOutputTokens()); }
            if (settings.deepSeekNonThinking()) { payload.put("thinking", Map.of("type", "disabled")); }
            body = json.writeValueAsBytes(payload);
        } catch (Exception invalid) { throw new ModelCallException(REQUEST_REJECTED); }
        var request = HttpRequest.newBuilder(settings.endpoint())
                .timeout(Duration.ofMillis(settings.requestTimeoutMillis()))
                .header("Authorization", "Bearer " + settings.apiKey()).header("Content-Type", "application/json")
                .header("Accept", "application/json").POST(HttpRequest.BodyPublishers.ofByteArray(body)).build();
        metrics.count("model.requests", "started", 1);
        CompletableFuture<HttpResponse<byte[]>> future = http.sendAsync(request, info -> {
            // Reject status before buffering a potentially sensitive/error response body.
            if (info.statusCode() != 200) { throw statusFailure(info.statusCode()); }
            if (!info.headers().firstValue("Content-Type").orElse("").split(";", 2)[0].strip().equalsIgnoreCase("application/json")) {
                throw new ModelCallException(RESPONSE_INVALID);
            }
            return new BoundedBody(settings.maxResponseBytes());
        });
        try {
            // This bounds the entire body, including a peer that sends headers and then stalls.
            byte[] response = future.get(settings.requestTimeoutMillis(), TimeUnit.MILLISECONDS).body();
            return parse(response);
        } catch (TimeoutException timeout) {
            future.cancel(true); throw new ModelCallException(TIMEOUT);
        } catch (InterruptedException interrupted) {
            future.cancel(true); Thread.currentThread().interrupt(); throw new ModelCallException(INTERRUPTED);
        } catch (ExecutionException failure) {
            Throwable cause = failure.getCause();
            while (cause instanceof CompletionException && cause.getCause() != null) { cause = cause.getCause(); }
            if (cause instanceof ModelCallException classified) { throw classified; }
            if (cause instanceof HttpTimeoutException) { throw new ModelCallException(TIMEOUT); }
            throw new ModelCallException(TRANSPORT_FAILED);
        }
    }
    private ModelCallException statusFailure(int status) {
        return new ModelCallException(status == 429 ? RATE_LIMITED : status == 401 || status == 403 ? AUTH_FAILED
                : status >= 500 ? UPSTREAM_UNAVAILABLE : status >= 400 ? REQUEST_REJECTED : HTTP_ERROR);
    }
    private String parse(byte[] body) {
        try {
            JsonNode root = json.readTree(body);
            recordUsage(root.path("usage"));
            JsonNode choices = root.path("choices");
            if (!root.isObject() || root.hasNonNull("error") || !choices.isArray() || choices.size() != 1) {
                throw new IllegalArgumentException();
            }
            JsonNode choice = choices.get(0), message = choice.path("message"), content = message.path("content");
            if (!"stop".equals(choice.path("finish_reason").asText()) || !message.isObject()
                    || !"assistant".equals(message.path("role").asText()) || !content.isTextual()
                    || message.hasNonNull("refusal") || message.hasNonNull("tool_calls")) { throw new IllegalArgumentException(); }
            String result = content.textValue();
            TextTask.validateOutput(result);
            return result;
        } catch (Exception invalid) { throw new ModelCallException(RESPONSE_INVALID); }
    }

    private void recordUsage(JsonNode usage) {
        var prompt = usage.path("prompt_tokens");
        var output = usage.path("completion_tokens");
        if (validTokens(prompt) && validTokens(output)) {
            metrics.count("model.usage", "reported", 1);
            metrics.count("model.tokens", "input", prompt.intValue());
            metrics.count("model.tokens", "output", output.intValue());
            var cacheHit = usage.path("prompt_cache_hit_tokens");
            if (!validTokens(cacheHit)) { cacheHit = usage.path("prompt_tokens_details").path("cached_tokens"); }
            if (validTokens(cacheHit) && cacheHit.intValue() <= prompt.intValue()) {
                metrics.count("model.tokens", "cached_input", cacheHit.intValue());
            }
        }
    }

    private static boolean validTokens(JsonNode tokens) {
        return tokens.isIntegralNumber() && tokens.canConvertToInt() && tokens.intValue() >= 0;
    }
    private static final class BoundedBody implements HttpResponse.BodySubscriber<byte[]> {
        private final int limit;
        private final ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        private final CompletableFuture<byte[]> body = new CompletableFuture<>();
        private Flow.Subscription subscription;
        private BoundedBody(int limit) { this.limit = limit; }
        @Override public CompletionStage<byte[]> getBody() { return body; }
        @Override public void onSubscribe(Flow.Subscription subscription) {
            this.subscription = subscription; subscription.request(1);
        }
        @Override public void onNext(List<ByteBuffer> chunks) {
            for (ByteBuffer chunk : chunks) {
                if (chunk.remaining() > limit - bytes.size()) {
                    subscription.cancel(); body.completeExceptionally(new ModelCallException(RESPONSE_TOO_LARGE)); return;
                }
                byte[] part = new byte[chunk.remaining()]; chunk.get(part); bytes.writeBytes(part);
            }
            subscription.request(1);
        }
        @Override public void onError(Throwable error) { body.completeExceptionally(error); }
        @Override public void onComplete() { body.complete(bytes.toByteArray()); }
    }
}
