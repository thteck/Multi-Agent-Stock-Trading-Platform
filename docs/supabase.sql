-- Run as the database owner. Safe for a new project or an existing DR1 archive.
-- Keep the transport contract intact so old clients and recovery keep working.
begin;
set local lock_timeout = '5s';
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
revoke all on public.dr1_training from public, anon, authenticated, service_role;
grant select,insert,update on public.dr1_training to service_role;

-- One positive run ID within a particular SQLite archive. The first upload may
-- be an input backup or a trial, before the first checkpoint supplies settings.
create table if not exists public.dr1_runs (
  source_id uuid not null,
  run_id bigint not null check (run_id > 0),
  first_seen_at timestamptz not null default now(),
  latest_revision bigint not null default 0,
  code_version text,
  data_source text,
  mode text,
  seed bigint,
  start_date date,
  validation_start date,
  validation_end date,
  test_start date,
  end_date date,
  session_cuts integer[],
  included_count integer,
  excluded_count integer,
  cost_bps numeric,
  min_trades integer,
  max_drawdown numeric,
  target_sharpe numeric,
  trainable_rules text[],
  primary key (source_id, run_id)
);

-- Compressed replay data stays in the recovery row. Only the fingerprints
-- and membership are expanded, without scoring the reserved window.
create table if not exists public.dr1_inputs (
  source_id uuid not null,
  run_id bigint not null,
  recorded_at timestamptz not null default now(),
  code_version text not null,
  format_version integer not null,
  manifest_sha256 text not null,
  development_sha256 text not null,
  test_sha256 text not null,
  primary key (source_id, run_id),
  foreign key (source_id, run_id) references public.dr1_runs
);

create table if not exists public.dr1_symbols (
  source_id uuid not null,
  run_id bigint not null,
  symbol text not null,
  included boolean not null,
  exclusion_reason text,
  primary key (source_id, run_id, symbol),
  foreign key (source_id, run_id) references public.dr1_inputs,
  check (included = (exclusion_reason is null))
);

-- The grid has many candidates at cycle zero. Risk is a multiple of the
-- standard DR1 budget, not a fraction of total portfolio value.
create table if not exists public.dr1_comparisons (
  source_id uuid not null,
  run_id bigint not null,
  entry_rule text not null,
  risk_multiplier numeric not null,
  target_r numeric not null,
  validation_rank integer not null,
  method text not null,
  training_sharpe double precision,
  validation_sharpe double precision,
  roi double precision,
  drawdown double precision,
  fills integer,
  closed_trades integer,
  eligible boolean,
  primary key (source_id, run_id, entry_rule, risk_multiplier, target_r),
  foreign key (source_id, run_id) references public.dr1_runs
);

create table if not exists public.dr1_trials (
  source_id uuid not null,
  run_id bigint not null,
  cycle bigint not null check (cycle > 0),
  recorded_at timestamptz not null default now(),
  method text not null,
  entry_rule text,
  arrangement text,
  training_sharpe double precision,
  validation_sharpe double precision,
  selected_sharpe double precision,
  roi double precision,
  drawdown double precision,
  fills integer,
  closed_trades integer,
  eligible boolean,
  primary key (source_id, run_id, cycle),
  foreign key (source_id, run_id) references public.dr1_runs
);
create index if not exists dr1_trials_by_score
  on public.dr1_trials (source_id, run_id, method, validation_sharpe desc nulls last)
  where eligible;

-- Fold N pairs the Nth window's scores with the Nth deterministic policy.
create table if not exists public.dr1_folds (
  source_id uuid not null,
  run_id bigint not null,
  cycle bigint not null,
  fold integer not null check (fold > 0),
  training_sharpe double precision,
  reward double precision not null,
  validation_sharpe double precision,
  closed_trades integer,
  policy jsonb not null,
  primary key (source_id, run_id, cycle, fold),
  foreign key (source_id, run_id, cycle) references public.dr1_trials
);

-- Keep each distinct checkpoint received, including later state transitions
-- and a final decision at the same cycle. Only the raw row holds Adam/GP state.
create table if not exists public.dr1_checkpoints (
  source_id uuid not null,
  run_id bigint not null,
  revision bigint not null check (revision > 0),
  recorded_at timestamptz not null default now(),
  state text not null,
  completed_cycles bigint not null check (completed_cycles >= 0),
  cycle_limit bigint,
  elapsed_seconds double precision,
  best_cycle bigint not null check (best_cycle between 0 and completed_cycles),
  best_method text not null,
  best_entry_rule text,
  best_risk_multiplier numeric,
  best_target_r numeric,
  best_validation_sharpe double precision,
  deflated_sharpe_probability double precision,
  promoted boolean,
  message text,
  primary key (source_id, run_id, revision),
  foreign key (source_id, run_id) references public.dr1_runs
);

create table if not exists public.dr1_final_results (
  source_id uuid not null,
  run_id bigint not null,
  revision bigint not null,
  comparison text not null check (comparison in ('baseline', 'selected', 'incumbent')),
  model_run_id bigint not null,
  model_cycle bigint not null,
  method text not null,
  test_sharpe double precision,
  roi double precision,
  drawdown double precision,
  fills integer,
  closed_trades integer,
  primary key (source_id, run_id, comparison),
  foreign key (source_id, run_id, revision) references public.dr1_checkpoints
);

-- Early pilots saved only the fixed run mode. A trial can arrive before the
-- corresponding checkpoint, so the rule can be unknown until then.
alter table public.dr1_trials alter column entry_rule drop not null;
alter table public.dr1_checkpoints alter column best_entry_rule drop not null;

-- Expose only read access to the derived records. The trigger owns writes.
do $permissions$
declare
  t text;
begin
  foreach t in array array['dr1_runs', 'dr1_inputs', 'dr1_symbols', 'dr1_comparisons',
                            'dr1_trials', 'dr1_folds', 'dr1_checkpoints', 'dr1_final_results']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from public, anon, authenticated, service_role', t);
    execute format('grant select on public.%I to service_role', t);
  end loop;
end
$permissions$;

create schema if not exists dr1_private;
revoke all on schema dr1_private from public, anon, authenticated, service_role;

-- Both new writes and existing rows use exactly the same mapping.
create or replace function dr1_private.record_training(item public.dr1_training)
returns void language plpgsql set search_path = pg_catalog as $function$
declare
  src uuid := item.source_id;
  rid bigint := abs(item.run_id);
  r jsonb := item.result;
  best jsonb := r->'best';
  manifest jsonb;
  rev bigint;
  previous_cycles bigint;
  completed bigint;
begin
  insert into public.dr1_runs(source_id, run_id) values (src, rid) on conflict do nothing;

  if item.kind = 'trial' then
    if item.run_id <= 0 or item.cycle is distinct from (r->>'cycle')::bigint
       or not (r ?& array['sharpe','train_sharpe','eligible'])
       or jsonb_typeof(r->'folds') is distinct from 'array'
       or jsonb_typeof(item.models) is distinct from 'array'
       or jsonb_array_length(r->'folds') <> jsonb_array_length(item.models)
       or jsonb_array_length(item.models) = 0 then
      raise exception 'Invalid trial or mismatched policy count in DR1 run %, cycle %', rid, item.cycle;
    end if;
    if exists (
      select from jsonb_array_elements(r->'folds') with ordinality as folds(f,n)
      where jsonb_typeof(f->'reward') is distinct from 'number'
         or not (f ?& array['training','validation','closed'])
         or jsonb_typeof(item.models->(n::int - 1)) is distinct from 'object'
         or (item.models->(n::int - 1)->>'method') is distinct from (r->>'method')
    ) then
      raise exception 'Missing reward, metrics or matching policy in DR1 run %, cycle %', rid, item.cycle;
    end if;
    insert into public.dr1_trials
      (source_id, run_id, cycle, method, entry_rule, arrangement, training_sharpe,
       validation_sharpe, selected_sharpe, roi, drawdown, fills, closed_trades, eligible)
    values
      (src, rid, item.cycle, r->>'method', coalesce(r->>'entry_rule',
         (select mode from public.dr1_runs where source_id=src and run_id=rid and mode <> 'search')),
       r->>'arrangement',
       (r->>'train_sharpe')::float8, (r->>'sharpe')::float8, (r->>'selected_sharpe')::float8,
       (r->>'roi')::float8, (r->>'drawdown')::float8, (r->>'fills')::int,
       (r->>'closed')::int, (r->>'eligible')::boolean)
    on conflict do nothing;
    insert into public.dr1_folds
      (source_id, run_id, cycle, fold, training_sharpe, reward, validation_sharpe, closed_trades, policy)
    select src, rid, item.cycle, n, (f->>'training')::float8, (f->>'reward')::float8,
           (f->>'validation')::float8, (f->>'closed')::int, item.models->(n::int - 1)
    from jsonb_array_elements(r->'folds') with ordinality as folds(f, n)
    on conflict do nothing;
    return;
  end if;

  if item.cycle <> 0 then
    raise exception 'Invalid checkpoint key in DR1 run %', rid;
  end if;
  if item.run_id < 0 then
    manifest := (item.models->>'manifest')::jsonb;
    if jsonb_typeof(manifest->'accepted') is distinct from 'array'
       or jsonb_typeof(manifest->'excluded') is distinct from 'object' then
      raise exception 'Invalid symbol manifest in DR1 run %', rid;
    end if;
    insert into public.dr1_inputs
      (source_id, run_id, code_version, format_version, manifest_sha256, development_sha256, test_sha256)
    values (src, rid, r->>'version', (r->>'format')::int, r->'hashes'->>0, r->'hashes'->>1, r->'hashes'->>2);
    insert into public.dr1_symbols(source_id, run_id, symbol, included, exclusion_reason)
    select src, rid, symbol, true, null from jsonb_array_elements_text(manifest->'accepted') as a(symbol)
    union all
    select src, rid, key, false, value from jsonb_each_text(manifest->'excluded');
    return;
  end if;

  if rid is distinct from (r->>'id')::bigint then
    raise exception 'Mismatched DR1 run ID %', rid;
  end if;
  -- Check only the newly published interval. Each positive cycle is unique
  -- and the trigger inserts its fold rewards in the same transaction.
  completed := (r->>'cycles')::bigint;
  select coalesce(c.completed_cycles, 0) into previous_cycles
  from public.dr1_runs u left join public.dr1_checkpoints c
    on (c.source_id,c.run_id,c.revision) = (u.source_id,u.run_id,u.latest_revision)
  where u.source_id = src and u.run_id = rid;
  if (select count(*) from public.dr1_trials where source_id = src and run_id = rid
      and cycle > previous_cycles and cycle <= completed) <> completed - previous_cycles then
    raise exception 'Missing DR1 cycle scores through cycle % in run %', completed, rid;
  end if;
  update public.dr1_runs set
    latest_revision = latest_revision + 1,
    code_version = r->>'version', data_source = r->>'source', mode = r->>'mode', seed = (r->>'seed')::bigint,
    start_date = (r->>'start')::date, end_date = (r->>'end')::date,
    validation_start = (r->>'validation_start')::date, validation_end = (r->>'validation_end')::date,
    test_start = (r->>'test_start')::date,
    session_cuts = array(select jsonb_array_elements_text(r->'cuts')::int),
    included_count = (r->>'symbols')::int, excluded_count = (r->>'excluded')::int,
    cost_bps = (r->>'cost_bps')::numeric, min_trades = (r->>'min_trades')::int,
    max_drawdown = (r->>'max_drawdown')::numeric, target_sharpe = (r->>'target')::numeric,
    trainable_rules = array(select jsonb_array_elements_text(r->'trainable'))
  where source_id = src and run_id = rid returning latest_revision into rev;

  if rev = 1 then
    if r->>'mode' <> 'search' then
      update public.dr1_trials set entry_rule = r->>'mode'
      where source_id = src and run_id = rid and entry_rule is null;
    end if;
    insert into public.dr1_comparisons
      (source_id, run_id, entry_rule, risk_multiplier, target_r, validation_rank, method,
       training_sharpe, validation_sharpe, roi, drawdown, fills, closed_trades, eligible)
    select src, rid, c->>'entry_rule', (c->>'risk')::numeric, (c->>'target_r')::numeric, n,
           c->>'method', (c->>'train_sharpe')::float8, (c->>'sharpe')::float8, (c->>'roi')::float8,
           (c->>'drawdown')::float8, (c->>'fills')::int, (c->>'closed')::int, (c->>'eligible')::boolean
    from jsonb_array_elements(r->'comparisons') with ordinality as grid(c, n);
  end if;
  insert into public.dr1_checkpoints
    (source_id, run_id, revision, state, completed_cycles, cycle_limit, elapsed_seconds,
     best_cycle, best_method, best_entry_rule, best_risk_multiplier, best_target_r,
     best_validation_sharpe, deflated_sharpe_probability, promoted, message)
  values
    (src, rid, rev, r->>'state', (r->>'cycles')::bigint, (r->>'limit')::bigint, (r->>'elapsed')::float8,
     (best->>'cycle')::bigint, best->>'method', coalesce(best->>'entry_rule', nullif(r->>'mode','search')),
     (best->>'risk')::numeric,
     (best->>'target_r')::numeric, (best->>'sharpe')::float8, (r->>'dsr')::float8,
     (r->>'promoted')::boolean, r->>'message');
  if jsonb_typeof(r->'test') = 'object' then
    insert into public.dr1_final_results
      (source_id, run_id, revision, comparison, model_run_id, model_cycle, method,
       test_sharpe, roi, drawdown, fills, closed_trades)
    select src, rid, rev, label, coalesce((score->>'run_id')::bigint, rid), (score->>'cycle')::bigint,
           score->>'method', (score->>'sharpe')::float8, (score->>'roi')::float8,
           (score->>'drawdown')::float8, (score->>'fills')::int, (score->>'closed')::int
    from (values ('baseline', r->'test_baseline'), ('selected', r->'test'),
                 ('incumbent', r->'test_incumbent')) as scores(label, score)
    where jsonb_typeof(score) = 'object';
  end if;
end
$function$;
revoke all on function dr1_private.record_training(public.dr1_training) from public, anon, authenticated, service_role;

create or replace function dr1_private.capture_training()
returns trigger language plpgsql security definer set search_path = pg_catalog as $trigger$
begin
  if tg_op = 'UPDATE' then
    if new is not distinct from old then
      return null;
    end if;
    if (new.source_id, new.run_id, new.kind, new.cycle) is distinct from
       (old.source_id, old.run_id, old.kind, old.cycle)
       or old.kind = 'trial' or old.run_id < 0 or jsonb_typeof(old.result->'test') = 'object'
       or (new.result->>'cycles')::bigint < (old.result->>'cycles')::bigint
       or new.result->'version' is distinct from old.result->'version' then
      raise exception 'Refusing to replace immutable DR1 history for run %, cycle %', old.run_id, old.cycle;
    end if;
  end if;
  perform dr1_private.record_training(new);
  return null;
end
$trigger$;
revoke all on function dr1_private.capture_training() from public, anon, authenticated, service_role;

-- Serialize the backfill with cloud uploads. Schema changes can briefly block
-- readers too. Local SQLite training continues independently.
lock table public.dr1_training in share row exclusive mode;
create or replace trigger dr1_capture_training
after insert or update on public.dr1_training
for each row execute function dr1_private.capture_training();

do $backfill$
declare
  item public.dr1_training;
begin
  for item in
    select t.* from public.dr1_training t
    where case
      when t.kind = 'trial' then
        (select count(*) from public.dr1_folds f
         where (f.source_id,f.run_id,f.cycle) = (t.source_id,t.run_id,t.cycle))
        <> jsonb_array_length(t.result->'folds')
        or not exists (
          select from public.dr1_trials q where (q.source_id,q.run_id,q.cycle) = (t.source_id,t.run_id,t.cycle))
      when t.run_id < 0 then not exists (
        select from public.dr1_inputs i where (i.source_id,i.run_id) = (t.source_id,-t.run_id))
      else not exists (
        select from public.dr1_runs r where (r.source_id,r.run_id) = (t.source_id,t.run_id) and r.latest_revision > 0)
    end
    order by t.kind = 'checkpoint', t.run_id, t.cycle
  loop
    perform dr1_private.record_training(item);
  end loop;
end
$backfill$;
alter table public.dr1_folds alter column reward set not null;

-- The recovery protocol uses -N for run N's immutable inputs. Keep its
-- signed primary key and derive a single, source-scoped parent for every row.
alter table public.dr1_training
  add column if not exists parent_run_id bigint generated always as (abs(run_id)) stored not null;
create index if not exists dr1_training_by_parent
  on public.dr1_training (source_id, parent_run_id);

-- The first upload can create its own parent in the AFTER trigger. Validate
-- existing rows after backfill and check new writes at transaction commit.
do $run_link$
begin
  if not exists (
    select from pg_constraint
    where conrelid = 'public.dr1_training'::regclass and conname = 'dr1_training_run_fk'
  ) then
    alter table public.dr1_training add constraint dr1_training_run_fk
      foreign key (source_id, parent_run_id)
      references public.dr1_runs (source_id, run_id)
      deferrable initially deferred;
  end if;
end
$run_link$;

-- One row per cycle. Uploading trials can precede publishing their checkpoint.
create or replace view public.dr1_trial_trace with (security_invoker = true) as
select t.*, r.data_source, r.code_version, r.seed, r.mode, r.cost_bps, r.included_count,
       r.validation_start, r.validation_end, r.test_start, i.manifest_sha256,
       c.completed_cycles, coalesce(t.cycle <= c.completed_cycles, false) as checkpointed,
       coalesce(t.cycle = c.best_cycle, false) as selected,
       case when t.cycle = c.best_cycle then f.test_sharpe end as selected_test_sharpe,
       coalesce(t.cycle = c.best_cycle and c.promoted, false) as promoted,
       array(select s.reward from public.dr1_folds s
             where (s.source_id,s.run_id,s.cycle) = (t.source_id,t.run_id,t.cycle)
             order by s.fold) as fold_rewards
from public.dr1_trials t
join public.dr1_runs r using (source_id, run_id)
left join public.dr1_inputs i using (source_id, run_id)
left join public.dr1_checkpoints c on (c.source_id,c.run_id,c.revision) = (r.source_id,r.run_id,r.latest_revision)
left join public.dr1_final_results f on (f.source_id,f.run_id,f.comparison) = (r.source_id,r.run_id,'selected');
revoke all on public.dr1_trial_trace from public, anon, authenticated, service_role;
grant select on public.dr1_trial_trace to service_role;

-- Compare against the raw archive as well as the latest checkpoint. A trial
-- can legitimately precede its checkpoint. A NULL Sharpe is still a record.
create or replace view public.dr1_score_coverage with (security_invoker = true) as
with scores as (
  select a.source_id, a.run_id, max(a.cycle) as last_cycle,
         count(t.cycle) as recorded_cycles,
         count(t.cycle) filter (where t.validation_sharpe is null) as undefined_sharpe_cycles,
         sum(jsonb_array_length(a.result->'folds')) as expected_rewards,
         sum(f.rewards)::bigint as recorded_rewards
  from public.dr1_training a
  left join public.dr1_trials t using (source_id,run_id,cycle)
  cross join lateral (
    select count(*) as rewards from public.dr1_folds s
    where (s.source_id,s.run_id,s.cycle) = (a.source_id,a.run_id,a.cycle)
      and s.fold <= jsonb_array_length(a.result->'folds') and s.reward is not null
  ) f
  where a.kind = 'trial'
  group by a.source_id, a.run_id
)
select r.source_id, r.run_id, c.completed_cycles as checkpoint_cycles,
       coalesce(s.last_cycle,0) as last_cycle,
       coalesce(s.recorded_cycles,0) as recorded_cycles,
       greatest(c.completed_cycles,s.last_cycle,0) - coalesce(s.recorded_cycles,0) as missing_cycles,
       coalesce(s.undefined_sharpe_cycles,0) as undefined_sharpe_cycles,
       coalesce(s.recorded_rewards,0) as recorded_rewards,
       coalesce(s.expected_rewards - s.recorded_rewards,0) as missing_rewards
from public.dr1_runs r
left join scores s using (source_id,run_id)
left join public.dr1_checkpoints c on (c.source_id,c.run_id,c.revision) = (r.source_id,r.run_id,r.latest_revision);
revoke all on public.dr1_score_coverage from public, anon, authenticated, service_role;
grant select on public.dr1_score_coverage to service_role;

do $verify$
begin
  if exists (select from public.dr1_score_coverage where missing_cycles <> 0 or missing_rewards <> 0) then
    raise exception 'DR1 backfill incomplete. Check the source archive and re-run the migration.';
  end if;
end
$verify$;
notify pgrst, 'reload schema';
commit;
