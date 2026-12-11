-- Enable automated inquiry decisions when the matching ticket UI is deployed.
CREATE OR REPLACE TRIGGER ticket_inquiry_intake BEFORE INSERT ON public.ticket
    FOR EACH ROW EXECUTE FUNCTION voc.mark_inquiry_intake();

-- Preserve the original audit event and add a distinct, idempotent migration event.
INSERT INTO public.event_type(code) VALUES ('ticket_manual_completion_reset') ON CONFLICT (code) DO NOTHING;
WITH changed AS (
    UPDATE public.ticket t SET status='미처리'
    FROM public.channel c
    WHERE t.company_id=c.company_id AND t.channel_id=c.channel_id AND c.type IN ('gmail','discord')
      AND t.csv_import_kind IS NULL AND t.status='답변완료'
      AND EXISTS (SELECT FROM public.ticket_event e JOIN public.event_type et USING(event_type_id)
                  WHERE e.ticket_id=t.ticket_id AND et.code='ticket_manually_completed')
      AND NOT EXISTS (SELECT FROM public.ticket_event e JOIN public.event_type et USING(event_type_id)
                      WHERE e.ticket_id=t.ticket_id AND et.code='ticket_manual_completion_reset')
      AND NOT EXISTS (SELECT FROM public.ticket_message m WHERE m.ticket_id=t.ticket_id
                      AND m.message_type='reply' AND m.delivery_status='sent')
    RETURNING t.ticket_id
)
INSERT INTO public.ticket_event(ticket_id,event_type_id,from_status,to_status)
SELECT changed.ticket_id,e.event_type_id,'답변완료','미처리'
FROM changed JOIN public.event_type e ON e.code='ticket_manual_completion_reset';
