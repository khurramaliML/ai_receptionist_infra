create table public.email_deliveries (
    id uuid primary key default gen_random_uuid(),
    tenant_id uuid not null,
    retell_call_id text not null,
    email_kind text not null,
    recipient_role text not null,
    recipient_email text,
    status text not null check (status in (
        'pending', 'retry', 'retry_uncertain', 'sending', 'accepted', 'failed', 'needs_review'
    )),
    attempt_count integer not null default 0 check (attempt_count >= 0),
    next_attempt_at timestamptz,
    first_attempt_at timestamptz,
    idempotency_key text not null unique check (char_length(idempotency_key) between 1 and 256),
    provider_message_id text,
    last_error text,
    sent_at timestamptz,
    alert_acknowledged_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    foreign key (tenant_id, retell_call_id) references public.retell_calls (tenant_id, retell_call_id)
        deferrable initially immediate,
    unique (tenant_id, retell_call_id, email_kind, recipient_role),
    check ((status in ('pending', 'retry', 'retry_uncertain', 'sending')) = (next_attempt_at is not null)),
    check (status not in ('retry_uncertain', 'sending') or first_attempt_at is not null),
    check (alert_acknowledged_at is null or status in ('failed', 'needs_review'))
);

alter table public.email_deliveries enable row level security;
revoke all on public.email_deliveries from public, anon, authenticated;
grant select, insert, update on public.email_deliveries to service_role;

create index email_deliveries_claim_idx on public.email_deliveries (next_attempt_at, id)
    where status in ('pending', 'retry', 'retry_uncertain', 'sending');
create index email_deliveries_unacknowledged_idx on public.email_deliveries (status)
    where status in ('failed', 'needs_review') and alert_acknowledged_at is null;

create function public.email_outbox_health() returns jsonb
language sql stable security invoker set search_path = ''
as $$
    with due as (
        select count(*) filter (where status <> 'sending') as due_count,
            extract(epoch from now() - min(next_attempt_at)) as oldest_due_seconds,
            count(*) filter (where status = 'sending') as expired_leases
        from public.email_deliveries
        where status in ('pending', 'retry', 'retry_uncertain', 'sending')
            and next_attempt_at <= now()
    ), terminal as (
        select count(*) filter (where status = 'failed') as unacknowledged_failed,
            count(*) filter (where status = 'needs_review') as unacknowledged_review
        from public.email_deliveries
        where status in ('failed', 'needs_review') and alert_acknowledged_at is null
    )
    select jsonb_build_object(
        'due_count', due.due_count,
        'oldest_due_seconds', due.oldest_due_seconds,
        'expired_leases', due.expired_leases,
        'unacknowledged_failed', terminal.unacknowledged_failed,
        'unacknowledged_review', terminal.unacknowledged_review
    )
    from due cross join terminal
$$;
revoke execute on function public.email_outbox_health() from public, anon, authenticated;
grant execute on function public.email_outbox_health() to service_role;

create function public.record_receptionist_call(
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
    request_type text := details->>'request_type';
    confirmed boolean := (p_call->>'booking_confirmed')::boolean;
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
        ended_at, notification_data
    ) values (
        tenant, call_id, confirmed, p_call->>'call_summary', p_call->>'call_status',
        (p_call->>'ended_at')::timestamptz, details
    )
    on conflict (retell_call_id) do nothing;
    if not found then
        return;
    end if;

    if matches = 0 then
        insert into public.clients (tenant_id, phone_number, email) values (tenant, phone, contact_email);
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
        idempotency_key, last_error
    )
    select tenant, call_id, job.email_kind, job.recipient_role, job.recipient_email,
        case when job.recipient_email is null then 'needs_review' else 'pending' end,
        case when job.recipient_email is not null then now() end,
        concat('retell/', tenant, '/', call_id, '/', job.email_kind, '/', job.recipient_role),
        case when job.recipient_email is null then 'missing_recipient' end
    from jsonb_to_recordset(p_jobs) as job(email_kind text, recipient_role text, recipient_email text);
end;
$$;

create function public.claim_receptionist_delivery(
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

        select c.notification_data -> 'email_payloads' -> delivery.email_kind into payload
        from public.retell_calls c
        where c.tenant_id = delivery.tenant_id and c.retell_call_id = delivery.retell_call_id;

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

revoke execute on function public.record_receptionist_call(jsonb, jsonb, text) from public, anon, authenticated;
revoke execute on function public.claim_receptionist_delivery(bigint, integer, integer) from public, anon, authenticated;
grant execute on function public.record_receptionist_call(jsonb, jsonb, text) to service_role;
grant execute on function public.claim_receptionist_delivery(bigint, integer, integer) to service_role;
