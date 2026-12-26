-- Store the complete decoded FIT activity alongside the compact activity row.
-- Run once after 0013_garmin_worker_role.sql.

create table if not exists public.activity_details (
  activity_id uuid primary key references public.activities (id) on delete cascade,
  fit_data jsonb not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

alter table public.activity_details enable row level security;

drop policy if exists "active activity details" on public.activity_details;
create policy "active activity details" on public.activity_details as restrictive
  for all to authenticated using (public.is_active_member()) with check (public.is_active_member());

drop policy if exists "activity details read" on public.activity_details;
create policy "activity details read" on public.activity_details
  for select to authenticated
  using (exists (
    select 1 from public.activities a
    where a.id = activity_id
      and (public.owns_runner(a.runner_id) or public.can_manage_runner(a.runner_id))
  ));

grant select on public.activity_details to authenticated;
grant select, insert, update, delete on public.activity_details to garmin_sync;

drop policy if exists "worker all" on public.activity_details;
create policy "worker all" on public.activity_details
  for all to garmin_sync using (true) with check (true);
