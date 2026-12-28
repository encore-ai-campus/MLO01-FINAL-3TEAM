package voc;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.util.UUID;

import org.apache.flink.api.common.functions.OpenContext;
import org.apache.flink.api.common.functions.RichMapFunction;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.functions.sink.v2.DiscardingSink;

public final class PostgresQueueJob {
    public static void main(String[] args) throws Exception {
        StreamExecutionEnvironment environment = StreamExecutionEnvironment.getExecutionEnvironment();
        environment.setParallelism(1);
        environment.fromSequence(1, Long.MAX_VALUE)
            .map(new ProcessOne()).name("Claim and normalize PostgreSQL requests")
            .sinkTo(new DiscardingSink<>()).name("Release poll signal");
        environment.execute("VoC PostgreSQL queue standardization v4");
    }

    static int idleMillis(boolean production, String raw) {
        if (raw == null) {
            return production ? 250 : 40;
        }
        int value = raw.matches("[0-9]{1,4}") ? Integer.parseInt(raw) : -1;
        if (value < 100 || value > 5000) {
            throw new IllegalArgumentException("VOC_FLINK_POLL_MS must be an integer from 100 to 5000");
        }
        return value;
    }

    static final class ProcessOne extends RichMapFunction<Long, Boolean> {
        private static final String CLAIM = """
            WITH next_job AS (
                SELECT event_id FROM voc.standardize_outbox
                WHERE target_schema_version=4 AND queue_completed_at IS NULL
                  AND queue_result IS NULL AND queue_error IS NULL AND queue_attempts<3
                  AND (queue_until IS NULL OR queue_until<=clock_timestamp())
                ORDER BY queued_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED
            ), claimed AS (
                UPDATE voc.standardize_outbox o SET queue_token=?,
                    queue_until=clock_timestamp()+interval '%s seconds',queue_attempts=queue_attempts+1,
                    queue_claimed_at=clock_timestamp()%s
                FROM next_job j WHERE o.event_id=j.event_id AND o.target_schema_version=4
                RETURNING o.event_id
            )
            SELECT claimed.event_id,to_jsonb(request)::text AS payload FROM claimed
            JOIN voc.%s request ON request.event_id=claimed.event_id::text
            """;
        private static final String RESULT = """
            UPDATE voc.standardize_outbox SET queue_result=?::jsonb,queue_token=NULL,queue_until=NULL,queue_result_at=clock_timestamp()
            WHERE event_id=? AND target_schema_version=4 AND queue_token=?
              AND queue_completed_at IS NULL AND queue_error IS NULL AND queue_until>clock_timestamp()
            """;

        private transient Connection connection;
        private transient PreparedStatement claim;
        private transient PreparedStatement result;
        private transient NormalizeMessage normalizer;
        private transient int idleMillis;

        @Override
        public void open(OpenContext context) throws Exception {
            String password = Files.readString(Path.of("/run/secrets/postgres_password")).strip();
            Class.forName("org.postgresql.Driver");
            boolean production = "production".equals(System.getenv("VOC_QUEUE_MODE"));
            idleMillis = idleMillis(production, System.getenv("VOC_FLINK_POLL_MS"));
            String database = production ? "voc" : "voc_queue";
            connection = DriverManager.getConnection(
                "jdbc:postgresql://postgres:5432/" + database + "?connectTimeout=5&socketTimeout=15",
                "voc", password);
            claim = connection.prepareStatement(CLAIM.formatted(
                production ? 30 : 5,
                production ? ",published_at=COALESCE(published_at,clock_timestamp())" : "",
                production ? "standardize_queue_requests" : "queue_experiment_requests"
            ));
            result = connection.prepareStatement(RESULT);
            normalizer = new NormalizeMessage();
        }

        @Override
        public Boolean map(Long signal) throws Exception {
            UUID token = UUID.randomUUID();
            claim.setObject(1, token);
            UUID eventId;
            String payload;
            try (ResultSet rows = claim.executeQuery()) {
                if (!rows.next()) {
                    Thread.sleep(idleMillis);
                    return false;
                }
                eventId = rows.getObject("event_id", UUID.class);
                payload = rows.getString("payload");
            }
            result.setString(1, normalizer.eval(payload));
            result.setObject(2, eventId);
            result.setObject(3, token);
            return result.executeUpdate() == 1;
        }

        @Override
        public void close() throws Exception {
            if (connection != null) {
                connection.close();
            }
        }
    }
}
