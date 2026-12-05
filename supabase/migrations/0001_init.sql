-- PanelWatch on Supabase: profiles (plan), Interested/Want marks, Pro favorites and alerts.
-- Row Level Security: every table is readable only by its owner. The plan columns can only be written by the
-- backend (service role: Stripe webhook), never by the browser.

-- ---------------------------------------------------------------- profiles
create table public.profiles (
  user_id uuid primary key references auth.users (id) on delete cascade,
  display_name text not null default '' check (char_length(display_name) <= 60),
  plan text not null default 'free' check (plan in ('free', 'basic', 'pro')),
  sub_status text not null default '',
  stripe_customer_id text unique,
  stripe_subscription_id text,
  current_period_end bigint,
  cancel_at_period_end boolean not null default false,
  stripe_event_ts bigint not null default 0,
  created_at timestamptz not null default now()
);
alter table public.profiles enable row level security;
revoke all on public.profiles from anon, authenticated;
grant select on public.profiles to authenticated;
grant update (display_name) on public.profiles to authenticated;
create policy profiles_select_own on public.profiles for select to authenticated using (auth.uid() = user_id);
create policy profiles_update_own on public.profiles for update to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

create function public.handle_new_user() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  insert into public.profiles (user_id) values (new.id) on conflict do nothing;
  return new;
end $$;
create trigger on_auth_user_created after insert on auth.users
  for each row execute function public.handle_new_user();

-- ---------------------------------------------------------------- Interested / Want marks (Basic and Pro)
create table public.marks (
  user_id uuid not null references auth.users (id) on delete cascade,
  comic_id text not null check (comic_id ~ '^pw_[a-f0-9]{6,32}$'),
  data jsonb not null,
  updated_at timestamptz not null default now(),
  primary key (user_id, comic_id)
);
alter table public.marks enable row level security;
revoke all on public.marks from anon, authenticated;
grant select on public.marks to authenticated;
create policy marks_select_own on public.marks for select to authenticated using (auth.uid() = user_id);

-- The browser replaces its whole set in one transaction; unknown keys and bad values are dropped here.
create function public.replace_marks(p jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  pl text;
  k text;
  v jsonb;
  clean jsonb;
  covers jsonb;
  result jsonb := '{}'::jsonb;
  n int := 0;
begin
  if uid is null then raise exception 'Sign in required' using errcode = '28000'; end if;
  select plan into pl from public.profiles where user_id = uid;
  if pl is null or pl = 'free' then
    raise exception 'Marks are part of the Basic and Pro plans' using errcode = '42501';
  end if;
  if jsonb_typeof(p) is distinct from 'object' then
    raise exception 'marks must be an object' using errcode = '22023';
  end if;

  delete from public.marks where user_id = uid;
  for k, v in select * from jsonb_each(p) loop
    exit when n >= 2000;
    continue when k !~ '^pw_[a-f0-9]{6,32}$' or jsonb_typeof(v) is distinct from 'object';
    clean := '{}'::jsonb;
    if v -> 'starred' = 'true'::jsonb then clean := clean || '{"starred": true}'::jsonb; end if;
    if v -> 'subscribed' = 'true'::jsonb then clean := clean || '{"subscribed": true}'::jsonb; end if;
    if jsonb_typeof(v -> 'want_covers') = 'array' then
      select coalesce(jsonb_agg(left(c, 40)), '[]'::jsonb) into covers
        from (select jsonb_array_elements_text(v -> 'want_covers') as c limit 20) s;
      if jsonb_array_length(covers) > 0 then clean := clean || jsonb_build_object('want_covers', covers); end if;
    end if;
    if jsonb_typeof(v -> 'user_note') = 'string' and btrim(v ->> 'user_note') <> '' then
      clean := clean || jsonb_build_object('user_note', left(btrim(v ->> 'user_note'), 500));
    end if;
    continue when clean = '{}'::jsonb;
    insert into public.marks (user_id, comic_id, data) values (uid, k, clean);
    result := result || jsonb_build_object(k, clean);
    n := n + 1;
  end loop;
  return result;
end $$;
revoke all on function public.replace_marks(jsonb) from public, anon;
grant execute on function public.replace_marks(jsonb) to authenticated;

-- ---------------------------------------------------------------- Pro: favorites, alert rules, alert events
-- Written by the `account` edge function (it checks the plan and records the silent baseline); read by the owner.
create table public.favorites (
  user_id uuid not null references auth.users (id) on delete cascade,
  type text not null check (type in ('creators', 'characters')),
  name text not null check (char_length(name) between 2 and 60),
  name_fold text not null,
  created_at timestamptz not null default now(),
  primary key (user_id, type, name_fold)
);
alter table public.favorites enable row level security;
revoke all on public.favorites from anon, authenticated;
grant select on public.favorites to authenticated;
create policy favorites_select_own on public.favorites for select to authenticated using (auth.uid() = user_id);

create table public.alert_rules (
  user_id uuid not null references auth.users (id) on delete cascade,
  kind text not null check (kind in ('favorites', 'hype', 'invest', 'art', 'overall')),
  threshold numeric check (threshold is null or (threshold >= 1 and threshold <= 10)),
  on_page boolean not null default true,
  email boolean not null default false,
  enabled boolean not null default true,
  updated_at timestamptz not null default now(),
  primary key (user_id, kind)
);
alter table public.alert_rules enable row level security;
revoke all on public.alert_rules from anon, authenticated;
grant select on public.alert_rules to authenticated;
create policy alert_rules_select_own on public.alert_rules for select to authenticated using (auth.uid() = user_id);

create table public.alert_events (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  kind text not null,
  comic_id text not null,
  title text not null,
  message text not null,
  baseline boolean not null default false,   -- recorded silently when a rule/favorite was saved
  want_page boolean not null default true,
  want_email boolean not null default false,
  created_at timestamptz not null default now(),
  read_at timestamptz,
  emailed_at timestamptz,
  unique (user_id, kind, comic_id)
);
create index alert_events_user on public.alert_events (user_id, created_at desc);
alter table public.alert_events enable row level security;
revoke all on public.alert_events from anon, authenticated;
grant select on public.alert_events to authenticated;
grant update (read_at) on public.alert_events to authenticated;
create policy alert_events_select_own on public.alert_events for select to authenticated using (auth.uid() = user_id);
create policy alert_events_update_own on public.alert_events for update to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- ---------------------------------------------------------------- private bucket for the paid datasets
-- No storage policies: only the service role (pipeline + edge functions) can read or write it.
insert into storage.buckets (id, name, public) values ('datasets', 'datasets', false) on conflict (id) do nothing;
