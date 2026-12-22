-- Outbound appointment reminders. This file is for review only until a manual
-- deploy applies it. Do not treat writing this migration as a database rollout.
--
-- tenants.preferences holds outbound_call_reminder, outbound_sms_reminder, and
-- reminder_timing_hours. outbound_phone_number is the Retell from-number.
-- retell_calls.direction records inbound or outbound.

alter table public.tenants
    add column preferences jsonb not null default '{}'::jsonb,
    add column outbound_phone_number text;

alter table public.tenants
    add constraint tenants_preferences_object_check
    check (jsonb_typeof(preferences) = 'object');

comment on column public.tenants.preferences is
    'Reminder settings. outbound_call_reminder and outbound_sms_reminder are booleans. '
    'reminder_timing_hours is an integer from 1 through 168. Missing keys use false and 24.';

comment on column public.tenants.outbound_phone_number is
    'E.164 Retell number used as from_number for reminder calls and SMS.';

-- Nullable, no default: existing rows stay null and Postgres does not rewrite the table.
alter table public.retell_calls
    add column direction text;

alter table public.retell_calls
    add constraint retell_calls_direction_check
    check (direction is null or direction in ('inbound', 'outbound'));

comment on column public.retell_calls.direction is
    'Retell inbound or outbound. Null when the event omitted direction, including chats '
    'that do not send it, and for rows recorded before this column.';

create table public.reminder_jobs (
    id uuid primary key default gen_random_uuid(),
    tenant_id uuid not null references public.tenants (id) deferrable initially immediate,
    workspace_id uuid not null,
    booking_id text not null,
    reminder_kind text not null,
    scheduled_for timestamptz not null,
    status text not null,
    is_active boolean not null default true,
    attempt_count integer not null default 0,
    next_attempt_at timestamptz,
    last_error text,
    last_retell_call uuid,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint reminder_jobs_workspace_fkey
        foreign key (tenant_id, workspace_id)
        references public.tenant_workspaces (tenant_id, id),
    constraint reminder_jobs_booking_kind_key
        unique (tenant_id, booking_id, reminder_kind),
    constraint reminder_jobs_booking_id_check
        check (char_length(booking_id) between 1 and 128),
    constraint reminder_jobs_kind_check
        check (reminder_kind in ('call', 'chat')),
    constraint reminder_jobs_status_check
        check (status in (
            'pending', 'claimed', 'dialing', 'placed', 'completed', 'skipped', 'failed', 'cancelled'
        )),
    constraint reminder_jobs_attempt_count_check
        check (attempt_count >= 0),
    constraint reminder_jobs_live_attempt_check
        check ((status in ('pending', 'claimed', 'dialing', 'placed')) = (next_attempt_at is not null)),
    constraint reminder_jobs_cancelled_check
        check (status <> 'cancelled' or is_active = false),
    constraint reminder_jobs_last_retell_call_fkey
        foreign key (last_retell_call) references public.retell_calls (id)
);

create index reminder_jobs_due_idx
    on public.reminder_jobs (next_attempt_at, id)
    where is_active
        and status in ('pending', 'claimed', 'dialing')
        and next_attempt_at is not null;

create index reminder_jobs_last_retell_call_idx
    on public.reminder_jobs (last_retell_call)
    where last_retell_call is not null;

comment on table public.reminder_jobs is
    'One reminder per tenant, Cal.com booking uid, and channel. booking_id is the uid. '
    'There is no local bookings table. Dispatch reads the phone and appointment start '
    'from the stored retell_calls row for that booking_id.';

comment on column public.reminder_jobs.last_retell_call is
    'retell_calls.id of the latest stored reminder call or chat for this job. '
    'Null until the analyzed webhook records that session.';

alter table public.reminder_jobs enable row level security;
revoke all on public.reminder_jobs from public, anon, authenticated;
grant select, insert, update on public.reminder_jobs to service_role;

create function public.claim_reminder_jobs(p_limit integer, p_claim_seconds integer)
returns setof jsonb
language plpgsql
security invoker
set search_path = ''
as $$
declare
    job public.reminder_jobs%rowtype;
    claimed_count integer := 0;
    lease_until timestamptz;
    previous_status text;
begin
    if p_limit is null or p_limit < 1 or p_claim_seconds is null or p_claim_seconds < 1 then
        raise exception 'reminder claim bounds are invalid' using errcode = 'P0001';
    end if;

    update public.reminder_jobs
    set status = 'failed',
        next_attempt_at = null,
        last_error = 'analysis_timeout',
        updated_at = now()
    where is_active
        and reminder_kind = 'call'
        and status = 'placed'
        and next_attempt_at + interval '1 hour' <= now();

    while claimed_count < p_limit loop
        select j.* into job
        from public.reminder_jobs j
        where j.is_active
            and j.next_attempt_at <= now()
            and (
                (j.status = 'pending' and j.scheduled_for <= now())
                or j.status = 'claimed'
                or j.status = 'dialing'
            )
        order by j.scheduled_for, j.id
        limit 1
        for update of j skip locked;

        if not found then
            return;
        end if;

        previous_status := job.status;
        lease_until := clock_timestamp() + make_interval(secs => p_claim_seconds);
        update public.reminder_jobs
        set status = 'claimed',
            attempt_count = case
                when previous_status = 'pending' then job.attempt_count + 1
                else job.attempt_count
            end,
            next_attempt_at = lease_until,
            updated_at = clock_timestamp()
        where id = job.id
        returning * into job;

        claimed_count := claimed_count + 1;
        return next to_jsonb(job) || jsonb_build_object(
            'lease_until', lease_until,
            'outcome_uncertain', previous_status = 'dialing'
        );
    end loop;
end;
$$;

revoke execute on function public.claim_reminder_jobs(integer, integer) from public, anon, authenticated;
grant execute on function public.claim_reminder_jobs(integer, integer) to service_role;

create function public.enqueue_reminder_tick()
returns void
language plpgsql
security invoker
set search_path = ''
as $$
declare
    reminder_url text;
    reminder_secret text;
begin
    begin
        select s.decrypted_secret into strict reminder_url
        from vault.decrypted_secrets as s
        where s.name = 'reminder_url';
        select s.decrypted_secret into strict reminder_secret
        from vault.decrypted_secrets as s
        where s.name = 'reminder_secret';
    exception
        when no_data_found or too_many_rows then
            raise exception 'reminder vault secrets are missing or duplicated'
                using errcode = 'P0001';
    end;
    if reminder_url is null or btrim(reminder_url) = ''
        or reminder_secret is null or btrim(reminder_secret) = '' then
        raise exception 'reminder vault secrets are missing or duplicated'
            using errcode = 'P0001';
    end if;
    perform net.http_post(
        url := reminder_url,
        body := '{}'::jsonb,
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'Authorization', 'Bearer ' || reminder_secret
        ),
        timeout_milliseconds := 120000
    );
end;
$$;

revoke execute on function public.enqueue_reminder_tick() from public, anon, authenticated;
grant execute on function public.enqueue_reminder_tick() to current_user;

select cron.schedule(
    'reminder-dispatch',
    '* * * * *',
    $$select public.enqueue_reminder_tick()$$
);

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
    call_direction text := nullif(left(btrim(coalesce(p_call->>'direction', '')), 16), '');
    matches bigint;
    exact_match boolean;
    saved_email text;
begin
    if call_direction is not null and call_direction not in ('inbound', 'outbound') then
        call_direction := null;
    end if;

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
        ended_at, notification_data, disconnection_reason, workspace_id, direction
    ) values (
        tenant, call_id, confirmed, p_call->>'call_summary', p_call->>'call_status',
        (p_call->>'ended_at')::timestamptz, details, reason, call_workspace, call_direction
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
