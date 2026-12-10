package lease;

import com.example.aitask.messaging.TaskMessages;
import com.rabbitmq.client.AMQP;
import com.rabbitmq.client.ConnectionFactory;

import java.util.UUID;
import java.util.concurrent.atomic.AtomicBoolean;

/** Inject the same AMQP field types used by the Java publisher. */
public final class DuplicateTaskMessages {
    public static void main(String[] args) throws Exception {
        var taskId = UUID.fromString(args[0]);
        int copies = Integer.parseInt(args[1]);
        if (copies < 1 || copies > 10 || !"p1.upgrade.lab".equals(System.getenv("TASK_QUEUE_PREFIX"))) {
            throw new IllegalArgumentException("Dedicated lab and 1-10 messages required");
        }
        var factory = new ConnectionFactory();
        factory.setHost(System.getenv("RABBITMQ_HOST"));
        factory.setPort(Integer.parseInt(System.getenv("RABBITMQ_PORT")));
        factory.setUsername(System.getenv("RABBITMQ_USERNAME"));
        factory.setPassword(System.getenv("RABBITMQ_PASSWORD"));
        factory.setVirtualHost("/ai-task-platform");
        try (var connection = factory.newConnection(); var channel = connection.createChannel()) {
            var returned = new AtomicBoolean();
            channel.addReturnListener(message -> returned.set(true));
            channel.confirmSelect();
            for (int index = 0; index < copies; index++) {
                var message = TaskMessages.task(taskId);
                var headers = message.getMessageProperties();
                var properties = new AMQP.BasicProperties.Builder().deliveryMode(2)
                        .contentType(headers.getContentType()).contentEncoding(headers.getContentEncoding())
                        .headers(headers.getHeaders()).messageId(headers.getMessageId()).build();
                channel.basicPublish("p1.upgrade.lab.exchange", "task", true, properties, message.getBody());
            }
            channel.waitForConfirmsOrDie(5000);
            if (returned.get()) { throw new IllegalStateException("Duplicate was unroutable"); }
            System.out.println("CONFIRMED " + copies);
        }
    }
}
