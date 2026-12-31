INSERT INTO public.permission (code, name)
VALUES ('ticket.read.all', '전체 티켓 보기')
ON CONFLICT (code) DO NOTHING;
