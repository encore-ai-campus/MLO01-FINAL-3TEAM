BEGIN READ ONLY;
SET LOCAL ROLE voc_monitor_reader;
DO $$
BEGIN
    ASSERT has_table_privilege(current_user, 'voc_monitor.diagnostics', 'SELECT');
    ASSERT has_table_privilege(current_user, 'voc_monitor.data_quality', 'SELECT');
    ASSERT has_table_privilege(current_user, 'voc_monitor.queue_backlog', 'SELECT');
    ASSERT has_table_privilege(current_user, 'voc_monitor.training_quality', 'SELECT');
    ASSERT NOT EXISTS (SELECT stage FROM voc_monitor.queue_backlog GROUP BY stage HAVING count(*)>1);
    ASSERT NOT EXISTS (SELECT FROM voc_monitor.queue_backlog WHERE pending < 0);
    ASSERT NOT EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='voc' AND c.relname IN ('training_run','embedding_index_outbox','classification_job')
          AND has_table_privilege(current_user,c.oid,'SELECT')
    );
    ASSERT NOT EXISTS (
        SELECT FROM voc_monitor.data_quality
        WHERE status NOT IN ('stored','review','pending') OR (reason IS NOT NULL) <> (status='review')
    );
    ASSERT NOT EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE (n.nspname,c.relname) IN (('voc','bronze_message'),('voc','silver_message'),
                                       ('public','ticket'),('public','ticket_message'))
          AND has_table_privilege(current_user,c.oid,'SELECT')
    );
    ASSERT NOT has_schema_privilege(current_user, 'voc_monitor', 'CREATE');
    ASSERT NOT EXISTS (SELECT FROM voc_monitor.inference WHERE applied AND
                       (ended_at IS NULL OR error IS NOT NULL));
END $$;
SELECT * FROM voc_monitor.inventory;
ROLLBACK;
