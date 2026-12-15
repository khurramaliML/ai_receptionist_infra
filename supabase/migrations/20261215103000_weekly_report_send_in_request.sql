-- Weekly reports are sent by POST /internal/weekly-reports. The worker must not claim them.
create or replace function public.claim_receptionist_delivery(
    p_max_attempts bigint, p_replay_seconds integer, p_claim_seconds integer
) returns setof jsonb
language plpgsql security invoker set search_path = ''
as $$
declare
    delivery public.email_deliveries%rowtype;
    payload jsonb;
    uncertain boolean;
    lease_until timestamptz;
begin
    -- Bound cleanup so a backlog of terminal rows cannot hold a long transaction.
    for cleanup in 1..25 loop
        select d.* into delivery
        from public.email_deliveries d
        where d.status in ('pending', 'retry', 'retry_uncertain', 'sending')
            and d.next_attempt_at <= now()
            and d.email_kind <> 'weekly-report.html'
        order by d.next_attempt_at, d.id
        limit 1 for update of d skip locked;
        if not found then
            return;
        end if;

        payload := delivery.send_payload;

        uncertain := delivery.status in ('sending', 'retry_uncertain');
        if jsonb_typeof(payload) is distinct from 'object'
            or delivery.attempt_count >= p_max_attempts
            or (delivery.first_attempt_at is not null
                and now() >= delivery.first_attempt_at + make_interval(secs => p_replay_seconds))
        then
            update public.email_deliveries
            set status = case when uncertain then 'needs_review' else 'failed' end,
                next_attempt_at = null, updated_at = now(),
                last_error = case
                    when jsonb_typeof(payload) is distinct from 'object' then 'missing_send_payload'
                    when delivery.attempt_count >= p_max_attempts then 'attempts_exhausted'
                    else 'replay_deadline' end
            where id = delivery.id;
        else
            lease_until := clock_timestamp() + make_interval(secs => p_claim_seconds);
            update public.email_deliveries
            set status = 'sending', attempt_count = delivery.attempt_count + 1,
                first_attempt_at = coalesce(delivery.first_attempt_at, clock_timestamp()),
                next_attempt_at = lease_until, updated_at = clock_timestamp()
            where id = delivery.id
            returning * into delivery;
            return next to_jsonb(delivery) || jsonb_build_object(
                'lease_until', lease_until,
                'send_payload', payload, 'outcome_uncertain', uncertain
            );
            return;
        end if;
    end loop;
end;
$$;
