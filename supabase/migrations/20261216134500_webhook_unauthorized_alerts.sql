-- One cooldown slot per tenant, alert type, and reason.
-- tenant_id has no foreign key: an unknown tenant is one of the alerts.
create type public.alert_type as enum ('webhook_error');

create table public.alerts (
    id uuid primary key default gen_random_uuid(),
    tenant_id uuid not null,
    type public.alert_type not null,
    reason text not null,
    agent_id text,
    workspace_id uuid references public.tenant_workspaces (id) on delete set null,
    inserted_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (tenant_id, type, reason),
    constraint alerts_webhook_error_reason_check check (
        type <> 'webhook_error'
        or reason in (
            'missing_signature',
            'invalid_signature',
            'missing_agent_id',
            'unknown_tenant',
            'unknown_agent',
            'missing_signing_key'
        )
    ),
    -- Postgres text cannot store a null byte, so length is the enforceable check.
    constraint alerts_agent_id_check check (
        agent_id is null or char_length(agent_id) between 1 and 255
    )
);

comment on table public.alerts is
    'One cooldown slot per tenant, alert type, and reason. updated_at is the cooldown clock.';

comment on column public.alerts.workspace_id is
    'Set for invalid_signature and missing_signing_key. Null when the workspace lookup did not return a row.';

alter table public.alerts enable row level security;
revoke all on public.alerts from public, anon, authenticated;
grant select, insert, update on public.alerts to service_role;
