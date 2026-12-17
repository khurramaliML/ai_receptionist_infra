-- Replace the weekly report cron schedule. enqueue_weekly_report_tick() still
-- reads the Vault bearer secret, and email_deliveries stays unique on
-- (workspace_id, period_start_date).

do $$
declare
    job_ids bigint[];
    job_id bigint;
begin
    select coalesce(array_agg(jobid), '{}'::bigint[])
    into job_ids
    from cron.job
    where jobname = 'weekly-report-enqueue';

    foreach job_id in array job_ids loop
        perform cron.unschedule(job_id);
    end loop;
end
$$;

select cron.schedule(
    'weekly-report-enqueue',
    '0 13-15 * * 1',
    $$select public.enqueue_weekly_report_tick()$$
);

do $$
declare
    registered bigint;
begin
    select count(*)
    into registered
    from cron.job
    where jobname = 'weekly-report-enqueue'
        and schedule = '0 13-15 * * 1'
        and command = 'select public.enqueue_weekly_report_tick()'
        and active;

    if registered is distinct from 1
        or exists (
            select 1
            from cron.job
            where jobname = 'weekly-report-enqueue'
                and (
                    schedule is distinct from '0 13-15 * * 1'
                    or command is distinct from 'select public.enqueue_weekly_report_tick()'
                    or not active
                )
        )
    then
        raise exception 'weekly-report-enqueue schedule was not replaced'
            using errcode = 'P0001';
    end if;
end
$$;
