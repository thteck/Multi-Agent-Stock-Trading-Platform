begin;
create table if not exists public.dr1_training (
  source_id uuid not null,
  run_id bigint not null,
  cycle bigint not null,
  kind text not null check (kind in ('trial','checkpoint')),
  result jsonb not null,
  models jsonb not null,
  primary key(source_id,run_id,kind,cycle)
);
alter table public.dr1_training enable row level security;
revoke all on public.dr1_training from public, anon, authenticated;
grant select,insert,update on public.dr1_training to service_role;
commit;
