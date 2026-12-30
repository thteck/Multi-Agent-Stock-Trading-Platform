-- Run after docs/supabase.sql. All synthetic data is rolled back.
begin;
set local role service_role;
do $test$
declare
  src uuid := gen_random_uuid();
  backup_src uuid := gen_random_uuid();
  trial jsonb := '{"cycle":1,"method":"RL","sharpe":null,"train_sharpe":null,
                   "eligible":false,"folds":[{"training":null,"validation":null,"reward":-5,"closed":0}]}';
  policies jsonb := '[{"method":"RL"}]';
  checkpoint jsonb := '{"id":1,"version":"demo","mode":"combined","state":"running",
                        "cycles":1,"best":{"cycle":0,"method":"DR1"}}';
begin
  -- The first write for this archive is an input backup. Run numbers can
  -- overlap across archives without sharing a parent.
  insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
  values (backup_src,-1,'checkpoint',0,
          '{"format":1,"version":"demo","hashes":["manifest","dev","test"]}',
          jsonb_build_object('manifest', '{"accepted":[],"excluded":{}}'::text));
  insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
  values (src,1,'trial',1,trial,policies);
  -- Same request after a lost response must be safe.
  insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
  values (src,1,'trial',1,trial,policies)
  on conflict (source_id,run_id,kind,cycle) do update set result=excluded.result, models=excluded.models;

  begin
    insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
    values (src,1,'trial',2,jsonb_set(trial,'{cycle}','2') #- '{folds,0,reward}',policies);
    raise exception 'Missing reward accepted';
  exception when raise_exception then
    if sqlerrm not like 'Missing reward,%' then raise; end if;
  end;
  begin
    insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
    values (src,1,'checkpoint',0,jsonb_set(checkpoint,'{cycles}','2'),'{}');
    raise exception 'Checkpoint with missing cycle accepted';
  exception when raise_exception then
    if sqlerrm not like 'Missing DR1 cycle scores%' then raise; end if;
  end;
  insert into public.dr1_training (source_id,run_id,kind,cycle,result,models)
  values (src,1,'checkpoint',0,checkpoint,'{}');
  if (select count(*) from public.dr1_training a
      join public.dr1_runs r on (r.source_id,r.run_id) = (a.source_id,a.parent_run_id)
      where r.run_id = 1 and ((a.source_id = src and a.run_id = 1)
                          or (a.source_id = backup_src and a.run_id = -1))) <> 3 then
    raise exception 'Missing or incorrect DR1 archive parent';
  end if;
  if not exists (select from public.dr1_trial_trace where source_id=src and checkpointed
                and entry_rule='combined' and validation_sharpe is null and fold_rewards=array[-5.0::float8])
     or not exists (select from public.dr1_score_coverage where source_id=src and recorded_cycles=1
                and recorded_rewards=1 and missing_cycles=0 and missing_rewards=0) then
    raise exception 'Unexpected normalized scores or coverage';
  end if;
  begin
    update public.dr1_training set result=jsonb_set(trial,'{sharpe}','42')
      where source_id=src and run_id=1 and kind='trial' and cycle=1;
    raise exception 'Historical score overwrite accepted';
  exception when raise_exception then
    if sqlerrm not like 'Refusing to replace immutable DR1 history%' then raise; end if;
  end;
end
$test$;
-- Force the deferred foreign key checks even though the test rolls back.
set constraints public.dr1_training_run_fk immediate;
rollback;
