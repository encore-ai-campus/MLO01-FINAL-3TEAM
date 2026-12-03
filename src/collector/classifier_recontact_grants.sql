-- The runtime login is provisioned separately from the collector database.
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'voc_live_classifier') THEN
        GRANT SELECT (manually_closed_at) ON public.ticket TO voc_live_classifier;
        GRANT SELECT (manually_closed_at) ON public.visible_ticket TO voc_live_classifier;
    END IF;
END $$;
