-- The runtime login is provisioned separately from the collector database.
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'voc_live_classifier') THEN
        GRANT SELECT (manually_closed_at) ON public.ticket TO voc_live_classifier;
        GRANT SELECT (manually_closed_at) ON public.visible_ticket TO voc_live_classifier;
        GRANT SELECT (sentiment_base, sentiment_base_status),
              UPDATE (sentiment, sentiment_status, sentiment_base, sentiment_base_status, updated_at)
              ON public.ticket TO voc_live_classifier;
        GRANT SELECT (body_version) ON public.ticket_message TO voc_live_classifier;
        GRANT SELECT (event_id, context_json) ON voc.bronze_message TO voc_live_classifier;
        GRANT SELECT (ticket_id, stored_sentiment, sentiment_status) ON voc.ticket_display TO voc_live_classifier;
        GRANT SELECT (company_id, event_id, preprocess_version, body_version, sentiment_state,
                      sentiment_attempt_base, sentiment_reviewed_at, softening_state),
              UPDATE (sentiment_state, sentiment, softening_state, softening_ready_at)
              ON voc.ticket_message_analysis TO voc_live_classifier;
    END IF;
END $$;
