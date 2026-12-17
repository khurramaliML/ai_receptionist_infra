select cron.unschedule('weekly-report-enqueue');

select cron.schedule(
    'weekly-report-enqueue',
    '0 12-14 * * 1',
    $$select public.enqueue_weekly_report_tick()$$
);
