create extension if not exists pg_cron with schema pg_catalog;

grant usage on schema cron to postgres;
grant all privileges on all tables in schema cron to postgres;

create schema if not exists extensions;
create extension if not exists pg_net with schema extensions;

alter table public.email_deliveries alter column retell_call_id drop not null;

alter table public.email_deliveries add column send_payload jsonb;
alter table public.email_deliveries add column workspace_id uuid;
alter table public.email_deliveries add column period_start_date date;

alter table public.email_deliveries
    add constraint email_deliveries_report_period_key
    unique (workspace_id, period_start_date);

alter table public.email_deliveries
    add constraint email_deliveries_report_shape_check
    check (
        (
            workspace_id is null
            and period_start_date is null
        )
        or (
            workspace_id is not null
            and period_start_date is not null
            and send_payload is not null
            and retell_call_id is null
        )
    );

comment on column public.email_deliveries.send_payload is
    'Resend request body. Null for non-email markers such as Slack-accepted rows.';

comment on column public.email_deliveries.workspace_id is
    'Workspace the weekly report covers. Null for call mail.';

comment on column public.email_deliveries.period_start_date is
    'America/New_York Monday that opens the report week. Null for call mail.';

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

create or replace function public.record_receptionist_call(
    p_call jsonb, p_jobs jsonb, p_saved_email text
) returns void
language plpgsql security invoker set search_path = ''
as $$
declare
    tenant uuid := (p_call->>'tenant_id')::uuid;
    call_id text := p_call->>'retell_call_id';
    details jsonb := p_call->'notification_data';
    phone text := details->>'caller_phone_e164';
    contact_email text := details->>'caller_email';
    caller_name text := nullif(left(btrim(details->>'caller_name'), 200), '');
    request_type text := details->>'request_type';
    confirmed boolean := (p_call->>'booking_confirmed')::boolean;
    call_workspace uuid := nullif(p_call->>'workspace_id', '')::uuid;
    reason text := nullif(left(btrim(coalesce(p_call->>'disconnection_reason', '')), 64), '');
    matches bigint;
    exact_match boolean;
    saved_email text;
begin
    if request_type = 'booking' and confirmed and phone is not null and contact_email is not null then
        perform pg_advisory_xact_lock(hashtextextended(tenant::text, 0));
        select count(*), bool_and(c.phone_number = phone and lower(c.email) = lower(contact_email))
        into matches, exact_match
        from public.clients c
        where c.tenant_id = tenant and (c.phone_number = phone or lower(c.email) = lower(contact_email));
        if matches > 1 or (matches = 1 and not exact_match) then
            details := details || '{"contact_conflict": true}'::jsonb;
        end if;
    end if;

    insert into public.retell_calls (
        tenant_id, retell_call_id, booking_confirmed, call_summary, call_status,
        ended_at, notification_data, disconnection_reason, workspace_id
    ) values (
        tenant, call_id, confirmed, p_call->>'call_summary', p_call->>'call_status',
        (p_call->>'ended_at')::timestamptz, details, reason, call_workspace
    )
    on conflict (retell_call_id) do nothing;
    if not found then
        return;
    end if;

    if matches = 0 then
        insert into public.clients (tenant_id, phone_number, email, name)
        values (tenant, phone, contact_email, caller_name);
    end if;

    if request_type in ('rescheduling', 'cancellation') and contact_email is null and phone is not null then
        select c.email into saved_email
        from public.clients c where c.tenant_id = tenant and c.phone_number = phone;
        if saved_email is distinct from p_saved_email then
            raise exception 'Saved contact changed while preparing notification' using errcode = '40001';
        end if;
    end if;

    insert into public.email_deliveries (
        tenant_id, retell_call_id, email_kind, recipient_role, recipient_email, status, next_attempt_at,
        idempotency_key, last_error, send_payload
    )
    select tenant, call_id, job.email_kind, job.recipient_role, job.recipient_email,
        case when job.recipient_email is null then 'needs_review' else 'pending' end,
        case when job.recipient_email is not null then now() end,
        concat('retell/', tenant, '/', call_id, '/', job.email_kind, '/', job.recipient_role),
        case when job.recipient_email is null then 'missing_recipient' end,
        job.send_payload
    from jsonb_to_recordset(p_jobs) as job(
        email_kind text, recipient_role text, recipient_email text, send_payload jsonb
    );
end;
$$;

create function public.enqueue_weekly_report_tick()
returns void
language plpgsql
security invoker
set search_path = ''
as $$
declare
    report_url text;
    report_secret text;
begin
    begin
        select s.decrypted_secret into strict report_url
        from vault.decrypted_secrets as s
        where s.name = 'weekly_report_url';
        select s.decrypted_secret into strict report_secret
        from vault.decrypted_secrets as s
        where s.name = 'weekly_report_secret';
    exception
        when no_data_found or too_many_rows then
            raise exception 'weekly report vault secrets are missing or duplicated'
                using errcode = 'P0001';
    end;
    if report_url is null or btrim(report_url) = ''
        or report_secret is null or btrim(report_secret) = '' then
        raise exception 'weekly report vault secrets are missing or duplicated'
            using errcode = 'P0001';
    end if;
    perform net.http_post(
        url := report_url,
        body := '{}'::jsonb,
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'Authorization', 'Bearer ' || report_secret
        ),
        timeout_milliseconds := 300000
    );
end;
$$;

revoke execute on function public.enqueue_weekly_report_tick() from public, anon, authenticated;
grant execute on function public.enqueue_weekly_report_tick() to current_user;

select cron.schedule(
    'weekly-report-enqueue',
    '0 12,13 * * 1',
    $$select public.enqueue_weekly_report_tick()$$
);
