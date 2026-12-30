ALTER TABLE public.company ADD COLUMN IF NOT EXISTS assignment_defaults jsonb;
ALTER TABLE public.team ADD COLUMN IF NOT EXISTS assignment_overrides jsonb;
DO $rules$
DECLARE
    policy regclass := coalesce(to_regclass('public.staff_assignment_policy'), to_regclass('voc.staff_assignment_policy'));
BEGIN
    EXECUTE format('ALTER TABLE %s ADD COLUMN IF NOT EXISTS assignment_overrides jsonb', policy);
END $rules$;
INSERT INTO public.permission(code,name) VALUES
    ('assignment.team.read','소속 팀 업무 현황 조회'),
    ('assignment.team.manage','소속 팀 담당자 지정 및 재배정')
ON CONFLICT (code) DO NOTHING;
