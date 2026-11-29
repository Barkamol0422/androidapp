-- FRIDGEWISE: send every new notification to the "push" Edge Function (run AFTER schema.sql).
-- 1. Replace PASTE-YOUR-PUSH-SECRET below with the same text you saved as the PUSH_SECRET secret.
-- 2. If your project address is different, change the URL too (Project Settings → API).
-- 3. Run this whole file in Supabase → SQL Editor. Safe to run again.

create extension if not exists pg_net with schema extensions;

create or replace function public.fw_push_notif() returns trigger
language plpgsql security definer set search_path = public, extensions as $$
begin
  perform net.http_post(
    url := 'https://uzkusxysdwklvkawmslr.supabase.co/functions/v1/push',
    body := jsonb_build_object('type', 'INSERT', 'table', 'notifs', 'record', to_jsonb(new)),
    headers := jsonb_build_object('Content-Type', 'application/json', 'x-fw-secret', 'PASTE-YOUR-PUSH-SECRET'),
    timeout_milliseconds := 8000
  );
  return new;
end $$;

drop trigger if exists fw_push on public.notifs;
create trigger fw_push after insert on public.notifs
  for each row execute function public.fw_push_notif();
