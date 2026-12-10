package com.example.aitask.api;

import com.example.aitask.model.MockModelClient;
import com.example.aitask.repository.InMemoryTaskRepository;
import com.example.aitask.service.TaskService;
import com.example.aitask.domain.TaskStatus;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import static org.assertj.core.api.Assertions.assertThat;
import java.util.concurrent.RejectedExecutionException;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class TaskControllerTest {
    private MockMvc mvc;
    private TaskService service;
    private final List<Runnable> queue = new ArrayList<>();

    @BeforeEach
    void setup() {
        service = new TaskService(new InMemoryTaskRepository(), new MockModelClient(), queue::add);
        mvc = MockMvcBuilders.standaloneSetup(new TaskController(service))
                .setControllerAdvice(new ApiExceptionHandler()).build();
    }

    @Test
    void submissionAndDuplicateUseDifferentHttpCodes() throws Exception {
        String body = "{\"idempotencyKey\":\"api-test\",\"input\":\"hello\"}";
        mvc.perform(post("/api/tasks").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isAccepted()).andExpect(header().exists("Location"))
                .andExpect(jsonPath("$.created").value(true)).andExpect(jsonPath("$.status").value("PENDING"));
        mvc.perform(post("/api/tasks").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isOk()).andExpect(jsonPath("$.created").value(false));
        mvc.perform(post("/api/tasks").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"idempotencyKey\":\"api-test\",\"input\":\"different\"}"))
                .andExpect(status().isConflict()).andExpect(jsonPath("$.code").value("IDEMPOTENCY_CONFLICT"));
    }

    @Test
    void resultMovesFromAcceptedToSuccess() throws Exception {
        var id = service.submit("result", "hello").task().id();
        mvc.perform(get("/api/tasks/{id}/result", id)).andExpect(status().isAccepted())
                .andExpect(jsonPath("$.status").value("PENDING"));
        queue.get(0).run();
        mvc.perform(get("/api/tasks/{id}", id)).andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("SUCCESS"));
        mvc.perform(get("/api/tasks/{id}/result", id)).andExpect(status().isOk())
                .andExpect(jsonPath("$.output").value("[MOCK] hello"));
    }

    @Test
    void failedResultHasStableErrorCode() throws Exception {
        var id = service.submit("fail", "[MOCK_FAIL]").task().id();
        queue.get(0).run();
        mvc.perform(get("/api/tasks/{id}/result", id)).andExpect(status().isConflict())
                .andExpect(jsonPath("$.status").value("FAILED"))
                .andExpect(jsonPath("$.errorCode").value("MODEL_CALL_FAILED"));
    }

    @Test
    void validatesBodyAndTaskId() throws Exception {
        for (String body : List.of("{}", "null", "{", "{\"idempotencyKey\":\"key\",\"input\":\" \"}")) {
            mvc.perform(post("/api/tasks").contentType(MediaType.APPLICATION_JSON).content(body))
                    .andExpect(status().isBadRequest()).andExpect(jsonPath("$.code").value("INVALID_REQUEST"));
        }
        mvc.perform(get("/api/tasks/not-a-uuid")).andExpect(status().isBadRequest());
        mvc.perform(get("/api/tasks/{id}", UUID.randomUUID())).andExpect(status().isNotFound());
        mvc.perform(get("/api/tasks/{id}/result", UUID.randomUUID())).andExpect(status().isNotFound());
    }

    @Test
    void historyUsesStableCursorForTiedTimestampsAndFiltersStatus() throws Exception {
        var repository = new InMemoryTaskRepository(Clock.fixed(Instant.parse("2026-12-05T00:00:00Z"), ZoneOffset.UTC));
        var first = repository.createOrGet("a", "alpha").task().id();
        var second = repository.createOrGet("b", "beta").task().id();
        var failed = repository.createOrGet("c", "gamma").task().id();
        repository.fail(failed, TaskStatus.PENDING, "TEST_FAILURE");
        var controller = new TaskController(new TaskService(repository, new MockModelClient(), queue::add));
        var http = MockMvcBuilders.standaloneSetup(controller).setControllerAdvice(new ApiExceptionHandler()).build();
        var response = http.perform(get("/api/tasks").param("status", "PENDING").param("limit", "1"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.items[0].status").value("PENDING"))
                .andExpect(jsonPath("$.items[0].input").doesNotExist()).andReturn().getResponse();
        var payload = new ObjectMapper().readTree(response.getContentAsString());
        var next = controller.history(TaskStatus.PENDING, 1, payload.get("nextCursor").asText());
        assertThat(List.of(payload.at("/items/0/taskId").asText(), next.items().get(0).taskId().toString()))
                .containsExactlyElementsOf(java.util.stream.Stream.of(first, second).map(UUID::toString)
                        .sorted(java.util.Comparator.reverseOrder()).toList());
        assertThat(next.nextCursor()).isNull();
        http.perform(get("/api/tasks").param("cursor", "invalid!"))
                .andExpect(status().isBadRequest()).andExpect(jsonPath("$.code").value("INVALID_REQUEST"));
        http.perform(get("/api/tasks").param("limit", "101")).andExpect(status().isBadRequest());
    }

    @Test
    void rejectionReturnsQueryableTaskWith503() throws Exception {
        var rejecting = new TaskService(new InMemoryTaskRepository(), new MockModelClient(), command -> {
            throw new RejectedExecutionException();
        });
        var rejectingMvc = MockMvcBuilders.standaloneSetup(new TaskController(rejecting))
                .setControllerAdvice(new ApiExceptionHandler()).build();
        rejectingMvc.perform(post("/api/tasks").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"idempotencyKey\":\"full\",\"input\":\"hello\"}"))
                .andExpect(status().isServiceUnavailable()).andExpect(header().exists("Location"))
                .andExpect(jsonPath("$.status").value("FAILED"));
    }
}
