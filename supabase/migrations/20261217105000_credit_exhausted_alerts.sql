-- Credit-exhaustion cooldown shares alerts with webhook 401 slots.
-- Webhook: one row per (tenant_id, type, reason). Credit: one row per (tenant_id, workspace_id).
-- alert_type.credit_exhausted is added in the previous migration so this transaction can use it.

alter table public.alerts drop constraint alerts_tenant_id_type_reason_key;

create unique index alerts_webhook_error_slot_uidx
    on public.alerts (tenant_id, type, reason)
    where type = 'webhook_error';

create unique index alerts_credit_exhausted_slot_uidx
    on public.alerts (tenant_id, workspace_id)
    where type = 'credit_exhausted';

alter table public.alerts
    add constraint alerts_credit_exhausted_workspace_check check (
        type <> 'credit_exhausted' or workspace_id is not null
    );

alter table public.alerts
    add constraint alerts_credit_exhausted_reason_check check (
        type <> 'credit_exhausted' or reason = 'credit_exhausted'
    );

alter table public.alerts
    add column retell_call_id text;

alter table public.alerts
    add constraint alerts_retell_call_id_check check (
        (type = 'credit_exhausted' and retell_call_id ~ '^[A-Za-z0-9_-]{1,128}$')
        or (type <> 'credit_exhausted' and retell_call_id is null)
    );

comment on table public.alerts is
    'One cooldown slot per alert key. updated_at is the cooldown clock. '
    'webhook_error is unique on (tenant_id, type, reason). '
    'credit_exhausted is unique on (tenant_id, workspace_id) and stores retell_call_id.';

comment on column public.alerts.workspace_id is
    'Required for credit_exhausted. For webhook_error: set for invalid_signature and '
    'missing_signing_key; null when the workspace lookup did not return a row.';

comment on column public.alerts.retell_call_id is
    'Call that won the credit_exhausted slot. A redelivery of this id can finish Slack '
    'or queue a missing ops email without moving updated_at. Null for webhook_error.';
