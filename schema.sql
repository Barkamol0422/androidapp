-- FRIDGEWISE database (Supabase / Postgres)
-- Run the whole file once in Supabase → SQL Editor → New query → Run.
-- Safe to run again: it only creates what's missing and replaces its own rules and functions.
--
-- Every table has a few real columns the database needs for searching and security,
-- plus one JSON column "d" where the app keeps everything else (name, qty, unit, dates, …).
-- So new fields in the app never need a database change.

-- ---------------------------------------------------------------- tables
create table if not exists public.profiles   (id text primary key, email text, d jsonb not null default '{}');
create table if not exists public.households (id text primary key, name text, owner text, code text unique, at bigint, d jsonb not null default '{}');
create table if not exists public.members    (id text primary key, hid text references public.households(id) on delete cascade, uid text, email text, role text, status text, hname text, d jsonb not null default '{}');
create table if not exists public.products   (id text primary key, gtin text, d jsonb not null default '{}');
create table if not exists public.items      (id text primary key, hid text references public.households(id) on delete cascade, d jsonb not null default '{}');
create table if not exists public.shopping   (id text primary key, hid text references public.households(id) on delete cascade, d jsonb not null default '{}');
create table if not exists public.activity   (id text primary key, hid text references public.households(id) on delete cascade, at bigint, d jsonb not null default '{}');
create table if not exists public.notifs     (id text primary key, uid text, hid text references public.households(id) on delete cascade, d jsonb not null default '{}');
create table if not exists public.saved      (id text primary key, uid text, d jsonb not null default '{}');

create index if not exists members_hid_idx  on public.members (hid);
create index if not exists members_uid_idx  on public.members (uid);
create index if not exists members_mail_idx on public.members (lower(email));
create index if not exists products_gtin_idx on public.products (gtin);
create index if not exists items_hid_idx    on public.items (hid);
create index if not exists shopping_hid_idx on public.shopping (hid);
create index if not exists activity_hid_idx on public.activity (hid, at);
create index if not exists notifs_uid_idx   on public.notifs (uid);
create index if not exists saved_uid_idx    on public.saved (uid);

-- ---------------------------------------------------------------- helpers (used by the security rules)
create or replace function public.me() returns text language sql stable as $$ select auth.uid()::text $$;
create or replace function public.my_email() returns text language sql stable as $$ select lower(coalesce(auth.jwt()->>'email','')) $$;

-- "security definer" lets these look at members without tripping over members' own rules
create or replace function public.is_member(p_hid text) returns boolean
language sql stable security definer set search_path = public as $$
  select exists(select 1 from members where hid = p_hid and uid = auth.uid()::text and status = 'accepted')
$$;
create or replace function public.is_owner(p_hid text) returns boolean
language sql stable security definer set search_path = public as $$
  select exists(select 1 from households where id = p_hid and owner = auth.uid()::text)
$$;
create or replace function public.shares_household(p_uid text) returns boolean
language sql stable security definer set search_path = public as $$
  select exists(select 1 from members a join members b on a.hid = b.hid
                where a.uid = auth.uid()::text and a.status = 'accepted' and b.uid = p_uid)
$$;
create or replace function public.invited_to(p_hid text) returns boolean
language sql stable security definer set search_path = public as $$
  select exists(select 1 from members where hid = p_hid and status = 'pending'
                and lower(email) = lower(coalesce(auth.jwt()->>'email','')))
$$;

-- ---------------------------------------------------------------- functions the app calls
-- Join with a 6-character invite code. Returns the household id.
create or replace function public.join_household(p_code text) returns text
language plpgsql security definer set search_path = public as $$
declare h households; uid_ text := auth.uid()::text; em text := lower(coalesce(auth.jwt()->>'email',''));
begin
  if uid_ is null then raise exception 'Please log in first'; end if;
  select * into h from households where upper(code) = upper(trim(p_code));
  if not found then raise exception 'No household with that code'; end if;
  delete from members where hid = h.id and status = 'pending' and lower(email) = em;
  if not exists(select 1 from members where hid = h.id and uid = uid_) then
    insert into members(id, hid, uid, email, role, status, hname)
    values (substr(md5(random()::text || clock_timestamp()::text), 1, 12), h.id, uid_, em, 'member', 'accepted', h.name);
  else
    update members set status = 'accepted' where hid = h.id and uid = uid_;
  end if;
  return h.id;
end $$;

-- Owner hands the household to another member.
create or replace function public.transfer_ownership(p_hid text, p_uid text) returns void
language plpgsql security definer set search_path = public as $$
begin
  if not exists(select 1 from households where id = p_hid and owner = auth.uid()::text) then
    raise exception 'Only the owner can transfer the household'; end if;
  if not exists(select 1 from members where hid = p_hid and uid = p_uid and status = 'accepted') then
    raise exception 'That person is not a member of this household'; end if;
  update households set owner = p_uid where id = p_hid;
  update members set role = 'member' where hid = p_hid and uid = auth.uid()::text;
  update members set role = 'owner'  where hid = p_hid and uid = p_uid;
end $$;

-- Members can't promote themselves: only the owner (or the two functions above) may change roles.
create or replace function public.guard_member_role() returns trigger
language plpgsql set search_path = public as $$  -- runs as the caller on purpose
begin
  if new.role is distinct from old.role and current_user not in ('postgres','supabase_admin')
     and not exists(select 1 from households where id = old.hid and owner = auth.uid()::text) then
    raise exception 'Only the household owner can change roles';
  end if;
  return new;
end $$;
drop trigger if exists members_role_guard on public.members;
create trigger members_role_guard before update on public.members for each row execute function public.guard_member_role();

grant execute on function public.join_household(text), public.transfer_ownership(text, text) to authenticated;

-- ---------------------------------------------------------------- security rules (Row Level Security)
alter table public.profiles   enable row level security;
alter table public.households enable row level security;
alter table public.members    enable row level security;
alter table public.products   enable row level security;
alter table public.items      enable row level security;
alter table public.shopping   enable row level security;
alter table public.activity   enable row level security;
alter table public.notifs     enable row level security;
alter table public.saved      enable row level security;

-- profiles: you, and people who share a household with you
drop policy if exists fw_profiles_read  on public.profiles;
drop policy if exists fw_profiles_write on public.profiles;
drop policy if exists fw_profiles_edit  on public.profiles;
create policy fw_profiles_read  on public.profiles for select to authenticated using (id = public.me() or public.shares_household(id));
create policy fw_profiles_write on public.profiles for insert to authenticated with check (id = public.me());
create policy fw_profiles_edit  on public.profiles for update to authenticated using (id = public.me()) with check (id = public.me());

-- households: members see it; invited people see its name; only the owner changes it
drop policy if exists fw_hh_read   on public.households;
drop policy if exists fw_hh_create on public.households;
drop policy if exists fw_hh_edit   on public.households;
drop policy if exists fw_hh_delete on public.households;
create policy fw_hh_read   on public.households for select to authenticated using (owner = public.me() or public.is_member(id) or public.invited_to(id));
create policy fw_hh_create on public.households for insert to authenticated with check (owner = public.me());
create policy fw_hh_edit   on public.households for update to authenticated using (owner = public.me()) with check (owner = public.me());
create policy fw_hh_delete on public.households for delete to authenticated using (owner = public.me());

-- members: see your households' members and your own invitations
drop policy if exists fw_mem_read   on public.members;
drop policy if exists fw_mem_create on public.members;
drop policy if exists fw_mem_edit   on public.members;
drop policy if exists fw_mem_delete on public.members;
create policy fw_mem_read on public.members for select to authenticated
  using (public.is_member(hid) or uid = public.me() or lower(email) = public.my_email());
create policy fw_mem_create on public.members for insert to authenticated        -- the owner adds people (and themself)
  with check (public.is_owner(hid));
create policy fw_mem_edit on public.members for update to authenticated          -- owner changes roles; you accept your invitation
  using (public.is_owner(hid) or uid = public.me() or (status = 'pending' and lower(email) = public.my_email()))
  with check (public.is_owner(hid) or uid = public.me());
create policy fw_mem_delete on public.members for delete to authenticated        -- owner removes; you leave or decline
  using (public.is_owner(hid) or uid = public.me() or (status = 'pending' and lower(email) = public.my_email()));

-- products: one shared catalogue for everyone who is logged in
drop policy if exists fw_prod_read   on public.products;
drop policy if exists fw_prod_create on public.products;
drop policy if exists fw_prod_edit   on public.products;
create policy fw_prod_read   on public.products for select to authenticated using (true);
create policy fw_prod_create on public.products for insert to authenticated with check (true);
create policy fw_prod_edit   on public.products for update to authenticated using (true) with check (true);

-- items, shopping list, activity: everything for members of that household
drop policy if exists fw_items_all    on public.items;
drop policy if exists fw_shopping_all on public.shopping;
drop policy if exists fw_activity_all on public.activity;
create policy fw_items_all    on public.items    for all to authenticated using (public.is_member(hid)) with check (public.is_member(hid));
create policy fw_shopping_all on public.shopping for all to authenticated using (public.is_member(hid)) with check (public.is_member(hid));
create policy fw_activity_all on public.activity for all to authenticated using (public.is_member(hid)) with check (public.is_member(hid));

-- notifications: you read your own; you can send them to people in your household
drop policy if exists fw_notifs_read   on public.notifs;
drop policy if exists fw_notifs_send   on public.notifs;
drop policy if exists fw_notifs_edit   on public.notifs;
drop policy if exists fw_notifs_delete on public.notifs;
create policy fw_notifs_read   on public.notifs for select to authenticated using (uid = public.me());
create policy fw_notifs_send   on public.notifs for insert to authenticated with check (uid = public.me() or (public.is_member(hid) and public.shares_household(uid)));
create policy fw_notifs_edit   on public.notifs for update to authenticated using (uid = public.me()) with check (uid = public.me());
create policy fw_notifs_delete on public.notifs for delete to authenticated using (uid = public.me());

-- saved recipes: yours only
drop policy if exists fw_saved_all on public.saved;
create policy fw_saved_all on public.saved for all to authenticated using (uid = public.me()) with check (uid = public.me());

grant usage on schema public to authenticated;
grant select, insert, update, delete on all tables in schema public to authenticated;

-- ---------------------------------------------------------------- live updates between phones (Realtime)
do $$
declare t text;
begin
  if not exists(select 1 from pg_publication where pubname = 'supabase_realtime') then
    create publication supabase_realtime;
  end if;
  foreach t in array array['profiles','households','members','products','items','shopping','activity','notifs','saved'] loop
    if not exists(select 1 from pg_publication_tables where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = t) then
      execute format('alter publication supabase_realtime add table public.%I', t);
    end if;
  end loop;
end $$;
