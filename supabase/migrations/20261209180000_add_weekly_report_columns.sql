-- Nullable, no default: existing rows stay null and Postgres does not rewrite the table.
alter table public.tenant_workspaces add column business_hours jsonb;
alter table public.retell_calls add column disconnection_reason text;
alter table public.retell_calls add column workspace_id uuid;

comment on column public.tenant_workspaces.business_hours is
    'Local weekly hours. Keys mon through sun, each an array of [open, close] HH:MM intervals. An empty array means closed.';

comment on column public.retell_calls.disconnection_reason is
    'Retell voice-call disconnection_reason. Null for chats and for rows recorded before this column.';

comment on column public.retell_calls.workspace_id is
    'Workspace that handled the call. Null when the call was recorded before this column and the tenant had more than one workspace.';

-- A tenant with one workspace can classify calls recorded before workspace_id existed.
update public.retell_calls as call
set workspace_id = workspace.id
from public.tenant_workspaces as workspace
where call.workspace_id is null
  and workspace.tenant_id = call.tenant_id
  and not exists (
    select 1
    from public.tenant_workspaces as other
    where other.tenant_id = workspace.tenant_id
      and other.id <> workspace.id
  );

alter table public.retell_calls
  add constraint retell_calls_workspace_fkey
  foreign key (tenant_id, workspace_id)
  references public.tenant_workspaces (tenant_id, id);

create index on public.retell_calls (tenant_id, workspace_id);
create index on public.retell_calls (tenant_id, created_at);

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
