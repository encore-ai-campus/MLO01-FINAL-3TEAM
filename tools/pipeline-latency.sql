-- Ticketed events only. Set ticket_no locally to isolate one synthetic test.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '10s';
WITH params AS (
    SELECT NULL::text AS ticket_no, now() - interval '7 days' AS since_at, now() AS until_at
), stamps AS (
    SELECT CASE WHEN b.origin IN ('discord_history','discord_gateway','discord_form_bridge','gmail_api','mcp_tool')
                THEN b.origin ELSE 'other' END AS origin,
           b.received_at, x.published_at AS bronze_mark,
           s.standardized_at AS first_save, q.queued_at AS replay_start,
           q.auto_customer_confirmed_at AS confirmed, q.queue_claimed_at AS claimed,
           q.queue_result_at AS result, q.queue_completed_at AS completed,
           q.queue_attempts, q.queue_save_failures, a.kinds, a.first_queue, a.last_queue
    FROM params p
    JOIN voc.bronze_message b ON b.received_at >= p.since_at AND b.received_at < p.until_at
    JOIN public.ticket t ON t.source_event_id=b.event_id
    LEFT JOIN voc.capture_outbox x ON x.event_id=b.event_id::text
    LEFT JOIN voc.standardize_outbox q ON q.event_id=b.event_id AND q.target_schema_version=4
    LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
        AND s.body_version=q.body_version
    LEFT JOIN LATERAL (
        SELECT count(*) AS kinds, min(o.queued_at) AS first_queue, max(o.queued_at) AS last_queue
        FROM voc.ticket_analysis_outbox o
        WHERE o.company_id=t.company_id AND o.event_id=b.event_id
          AND o.body_version=s.body_version AND o.preprocess_version=1
          AND o.analysis_kind IN ('sentiment','category','embedding')
    ) a ON true
    WHERE p.ticket_no IS NULL OR t.ticket_number=p.ticket_no
), classified AS (
    SELECT *, CASE
        WHEN bronze_mark IS NULL THEN 'no_capture_mark'
        WHEN confirmed IS NULL THEN 'no_auto_confirmation'
        WHEN result IS NULL OR completed IS NULL OR claimed IS NULL THEN 'incomplete'
        WHEN kinds<>3 OR first_queue<>last_queue THEN 'different_analysis_set'
        WHEN queue_attempts<>1 OR queue_save_failures<>0 THEN 'retry'
        WHEN origin IN ('discord_history','discord_gateway') AND first_queue=first_save
            AND received_at<=bronze_mark AND bronze_mark<=claimed AND claimed<=result
            AND result<=first_save AND first_save<=confirmed AND confirmed<=completed
            THEN 'auto_single_pass'
        WHEN first_save IS NULL OR replay_start IS DISTINCT FROM first_save
            OR NOT (received_at<=bronze_mark AND bronze_mark<=first_save AND first_save<=confirmed
                    AND confirmed<=claimed AND claimed<=result AND result<=first_queue AND first_queue<=completed)
            THEN 'other_timeline'
        ELSE 'auto_replay'
    END AS path
    FROM stamps
)
SELECT origin, path, stage, count(*) AS tickets,
       round(min(ms),3) AS min_ms,
       round((percentile_cont(.50) WITHIN GROUP (ORDER BY ms))::numeric,3) AS p50_ms,
       round((percentile_cont(.95) WITHIN GROUP (ORDER BY ms))::numeric,3) AS p95_ms,
       round(max(ms),3) AS max_ms
FROM classified
CROSS JOIN LATERAL (
    SELECT stage, 1000*extract(epoch FROM duration) AS ms
    FROM (VALUES
        ('01_capture_to_bronze_mark', bronze_mark-received_at),
        ('02_bronze_to_first_save_start', first_save-bronze_mark),
        ('03_first_save_to_confirm', confirmed-first_save),
        ('04_confirm_to_claim', claimed-confirmed),
        ('05_replay_flink', result-claimed),
        ('06_result_to_analysis_tx', first_queue-result),
        ('07_analysis_tx_to_save_mark', completed-first_queue),
        ('08_capture_to_analysis_tx', first_queue-received_at),
        ('09_capture_to_save_mark', completed-received_at)
    ) steps(stage,duration)
    WHERE path='auto_replay'
    UNION ALL
    SELECT stage, 1000*extract(epoch FROM duration) AS ms
    FROM (VALUES
        ('01_capture_to_bronze_mark', bronze_mark-received_at),
        ('02_bronze_to_claim', claimed-bronze_mark),
        ('03_first_flink', result-claimed),
        ('04_result_to_first_save', first_save-result),
        ('05_first_save_to_confirm', confirmed-first_save),
        ('06_confirm_to_save_mark', completed-confirmed),
        ('09_capture_to_save_mark', completed-received_at)
    ) single_steps(stage,duration)
    WHERE path='auto_single_pass'
    UNION ALL SELECT 'excluded', NULL::numeric WHERE path NOT IN ('auto_replay','auto_single_pass')
) elapsed
GROUP BY origin, path, stage ORDER BY origin, path, stage;
ROLLBACK;
