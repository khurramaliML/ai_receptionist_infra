# AI receptionist infra

FastAPI service that records Retell calls for multiple businesses, saves booking contacts, and queues tenant-branded email through a shared Resend account. Retell handles Cal.com operations.

## Clone

```bash
git clone https://github.com/turabali514/ai_receptionist_infra.git
cd ai_receptionist_infra
```

## What a call produces

Every accepted `call_analyzed` or `chat_analyzed` event queues an owner summary using `owner-call-summary.html`, except a voice call with `call_status` `error` and `disconnection_reason` `credit_exhausted`, and except an outbound reminder call or SMS. The `request_type` in `call.call_analysis.custom_analysis_data` or `chat.chat_analysis.custom_analysis_data` decides the rest. Matching is case-insensitive.

| `request_type` | Extra mail | Templates |
| --- | --- | --- |
| `booking`, and `booking_confirmed` is true | Owner and customer | `owner-notification.html`, `customer-confirmation.html` |
| `booking`, and `booking_failed` is true | Owner booking only. The summary subject starts with `[Important!]`. The owner subject starts with `[Booking Request]`. Both show a red Alert label. | `owner-call-summary-failed.html`, `owner-notification-failed.html` |
| `rescheduling`, and `rescheduling_confirmed` is true | Owner and customer | `owner-reschedule.html`, `customer-reschedule.html` |
| `cancellation`, and `cancellation_confirmed` is true | Owner and customer | `owner-cancellation.html`, `customer-cancellation.html` |
| Anything else | Owner summary only | `owner-call-summary.html` |

A confirmed booking wins when `booking_failed` is also true. The text after `[Booking Request]` is the same subject used for a successful booking. Customer mail is not sent for a failed booking.

Customer mail requires a valid email address. For rescheduling and cancellation, the service can look up a saved address by phone within the tenant. Confirmed bookings save a client when both the phone and email are valid.

A voice `call_ended` or `call_analyzed` event with `call_status` `error` and `disconnection_reason` `credit_exhausted` is stored in `retell_calls` and does not queue the owner summary or any customer email. It does not insert a client. When `ALERTS_EMAIL_RECEIVERS` or `SLACK_RETELL_ALERT_WEBHOOK_URL` is set, the first exhausted call for a workspace claims an `alerts` row (`type` `credit_exhausted`) and stores that call's `retell_call_id`. It alerts internal ops on the configured channels. `CREDIT_ALERT_COOLDOWN_MINUTES` is the cooldown on that slot (`updated_at`). Later exhausted calls in that window are stored and stay quiet. The same `call_id` delivered again does not send another email. If the Slack post failed, the next delivery of that call posts Slack again. If both alert settings are empty, the call is stored and nothing is sent. Other `call_ended` events are accepted and are not stored.

The same channels carry webhook `401` alerts. Retell still receives `401` with detail `Unauthorized`. When either channel is set, the first `401` for a tenant, alert type, and reason inside `WEBHOOK_ALERT_COOLDOWN_MINUTES` claims an `alerts` row (`type` `webhook_error`), queues one ops email, and posts Slack on the channels that are configured. The email sender is `HOST_EMAIL`. A later `401` with the same tenant, type, and reason stays quiet until that window passes. The message names the reason and a short description, the tenant id, the agent id, and the workspace id. `missing_signature`: no `x-retell-signature` header was sent. `invalid_signature`: the signature does not match the workspace signing key. `missing_agent_id`: the agent id is missing or unusable. `unknown_tenant`: the tenant id is not an active tenant. `unknown_agent`: the agent id is not registered for this tenant. `missing_signing_key`: the workspace signing key is not set on the server. It leaves out the signature, the request body, and the signing key. If both alert settings are empty, the `401` is returned without a claim.

## Setup

Python 3.12 or newer. `uv.lock` is the source of truth. `requirements.txt` is exported from it for pip.

### uv

```bash
uv sync
copy .env.example .env
```

### pip

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

On macOS or Linux, activate with `source .venv/bin/activate`.

After a dependency change, refresh the pip file:

```bash
uv export --frozen --no-dev --no-hashes --format requirements.txt -o requirements.txt
```

Fill in `.env`. The process exits on startup if a required value is missing or invalid.

| Variable | Required | Role |
| --- | --- | --- |
| `SUPABASE_URL` | yes | Supabase project API URL |
| `SUPABASE_PUBLISHABLE_KEY` | yes | Sign-in and requests scoped by the user's access token |
| `SUPABASE_SECRET_KEY` | yes | Backend-only key for the webhook, worker, and privileged API calls |
| `RESEND_API_KEY` | yes | Sends email from the shared Resend account |
| `HOST_EMAIL` | yes | Default sender address verified in Resend |
| `EMAIL_MAX_RETRIES` | no | Additional send attempts after the initial one, default 2 |
| `EMAIL_WORKER_REQUESTS_PER_SECOND` | no | Per-worker Resend pacing, default 5 |
| `EMAIL_WEBHOOK_DRAIN_SECONDS` | no | Seconds the Retell webhook drains the outbox after a call, chat, credit alert, or webhook `401` email. Default 8. Range above 0 through 120 |
| `WEEKLY_REPORT_DRAIN_SECONDS` | no | Seconds `POST /internal/weekly-reports` drains the outbox. Default 240. Stay inside the 300 second pg_net timeout. Range above 0 through 300 |
| `EMAIL_WORKER_DRAIN_SECONDS` | no | Seconds each worker loop drains before it polls again. Default 3600. Range above 0 through 86400 |
| `AFTER_HOURS_BUFFER_MINUTES` | no | Minutes after opening that still count as after-hours. Closing time is not moved earlier. Default 5 |
| `WEEKLY_REPORT_INVOKE_SECRET` | yes | Bearer token for `POST /internal/weekly-reports`. Must match the Vault secret `weekly_report_secret` |
| `REPORT_TIMEZONE` | no | IANA timezone for the weekly report week. Default `America/New_York`. An unknown name stops startup |
| `ALERTS_EMAIL_RECEIVERS` | no | Comma-separated ops addresses for credit-exhaustion alerts and webhook `401` alerts. Empty sends no email. Duplicates are rejected |
| `SLACK_RETELL_ALERT_WEBHOOK_URL` | no | Slack Incoming Webhook for those alerts. When set, the URL must be `https://hooks.slack.com/services/...`. Empty posts nothing |
| `CREDIT_ALERT_COOLDOWN_MINUTES` | no | Minutes before another credit alert for the same workspace. Default 60. Range 1 through 1440 |
| `WEBHOOK_ALERT_COOLDOWN_MINUTES` | no | Minutes before another webhook `401` alert for the same tenant and reason. Default 30. Range 1 through 1440 |
| `REMINDER_INVOKE_SECRET` | yes | Bearer token for `POST /internal/reminders`. Must match the Vault secret `reminder_secret` |
| `REMINDER_MAX_ATTEMPTS` | no | Reminder send attempts, including the first claim. Default 3. Range 1 through 10 |
| Workspace secret variables | per workspace | Retell signing key named by the workspace's `secret_key_ref` |

The repository root is the backend directory. For local development, run `supabase start` and `supabase status` there. Set `SUPABASE_URL=http://127.0.0.1:54321` and copy the local publishable and secret keys into the root `.env`. For hosted deployments, use the API URL and keys from the same project and apply the repository migrations before starting the new API and worker.

Python code can import `create_user_client()` and `create_admin_client()` from `app.supabase_client`. Create a fresh user client for each sign-in or pass the user's access token to `create_user_client(access_token)` for user-scoped requests. Keep the admin client server-side. [Supabase Python initialization](https://supabase.com/docs/reference/python/initializing)

## Database migrations

The migrations create tenants, clients, Retell calls, the email outbox, tenant agents, and tenant workspaces. A later migration adds `clients.name` for the caller's personal name in the USA or Canada and stores that name when a confirmed booking creates the client row. Another stores `business_hours` on `tenant_workspaces`, stores `disconnection_reason` and `workspace_id` on `retell_calls`, and writes those call columns from the call RPC. A credit-exhausted voice call is stored in `retell_calls`, and its ops email is queued in `email_deliveries`. The workspace migration groups existing agents by tenant and signing key reference, copies the tenant name and sender display name to each workspace, and links each agent to its workspace before dropping `tenant_agents.retell_secret_ref`. The migration leaves `sender_email` unset so existing workspaces inherit `HOST_EMAIL`. Apply the migration before deploying the workspace-aware webhook. The call RPC queues notifications in the same transaction as the call, and the claim RPC gives concurrent workers exclusive delivery claims. Outbound Resend bodies live on `email_deliveries.send_payload`; `retell_calls.notification_data` keeps analysis fields only. A later migration makes `retell_call_id` nullable for weekly reports, adds `workspace_id` and `period_start_date` with a unique pair for one report per workspace week, backfills open queue payloads onto `send_payload`, and schedules `weekly-report-enqueue` through `pg_cron`. Another adds `alerts` for webhook `401` cooldown (`webhook_error` unique on tenant, type, and reason). A later migration adds `credit_exhausted` so credit alerts share that table with one slot per tenant and workspace. The slot's `retell_call_id` is the call that won it. A later delivery of that call reads the id and leaves `updated_at` in place. The reminder migration adds `tenants.preferences`, `tenants.outbound_phone_number`, `reminder_jobs`, and `retell_calls.direction`. A later migration renames `retell_calls.direction` to `retell_calls.call_type` because the reminder migration is already applied. Apply that rename before deploying the API that writes `call_type`.

With Docker running, replay the migrations on a fresh local database from the repository root. The reset discards local database changes and data.

```bash
supabase start
supabase db reset --local
```

For a new hosted database, link the project, preview the pending migrations, and apply them using Supabase CLI 2.x.

```bash
supabase login
supabase link --project-ref YOUR_PROJECT_REF
supabase db push --linked --dry-run
supabase db push --linked
```

With Supabase CLI 3.x, use `--remote` in place of `--linked` for both push commands. If the hosted database already contains these tables, reconcile its schema and migration history before applying the baseline. [Supabase deployment guide](https://supabase.com/docs/guides/deployment/database-migrations)

## Tenant onboarding

1. Set each workspace's Retell signing key in the server environment or `.env`, for example `RETELL_LUMIERE_INBOUND_API_KEY`. Use the API key marked with the webhook badge in Retell. [Retell webhook verification](https://docs.retellai.com/features/secure-webhook)
2. Insert the tenant in Supabase with its name, address, business phone, IANA timezone, owner email, and sender display name. Use international format for clickable business phone links.
3. Insert a `tenant_workspaces` row with the tenant UUID, workspace name, signing key environment variable name (`secret_key_ref`), `sender_name`, and `business_hours`. Set `sender_email` to a Resend-verified address or leave it unset to use `HOST_EMAIL`. `business_hours` uses the tenant timezone. Keys are `mon` through `sun`. Each value is an array of `[open, close]` `HH:MM` intervals, and `[]` means closed. Example: `{"mon":[["09:00","17:00"]],"tue":[["09:00","17:00"]],"wed":[["09:00","17:00"]],"thu":[["09:00","17:00"]],"fri":[["09:00","17:00"]],"sat":[],"sun":[]}`. A call counts as after-hours through `AFTER_HOURS_BUFFER_MINUTES` after opening and from the published closing time onward. The weekly report buckets calls by `retell_calls.created_at`.
4. Insert one `tenant_agents` row per agent. Set `id` to the agent ID, `tenant_id` to the tenant UUID, and `workspace_id` to the workspace UUID from the same tenant.
5. To turn reminders on, set `tenants.outbound_phone_number` to the tenant's Retell number and set `tenants.preferences` to the reminder flags. Example: `{"outbound_call_reminder": true, "outbound_sms_reminder": false, "reminder_timing_hours": 24}`. A missing flag stays off. A missing timing value is 24 hours. Bind the reminder voice agent as the outbound agent on that Retell number, and bind the reminder chat agent as the outbound SMS agent. Reminder dispatch sends only the from and to numbers; Retell uses the agents bound to the from-number. Post-call and post-chat analysis must include `booking_id` and an ISO `appointment_starts_at` before a reminder job is created. A confirmed reschedule must also include `previous_booking_id` for the uid that was moved. Attach the Cal.com Get Booking tool to the reminder voice agent. The outbound call passes only `booking_id`; the agent loads the appointment from that tool.
6. Set each Retell agent's event webhook to `https://YOUR_HOST/webhooks/retell/TENANT_UUID`. Each voice agent webhook must include `call_ended` and `call_analyzed`. There is no Retell-side filter for credit exhaustion. Subscribe Chat Agents to `chat_analyzed`. The endpoint uses the tenant UUID and `call.agent_id` or `chat.agent_id` to find the workspace's signing key reference. It returns `401` with detail `Unauthorized` when the signature is missing or invalid, the agent id is missing or unusable, the tenant or agent is unknown, or the workspace signing key is missing. When `ALERTS_EMAIL_RECEIVERS` or `SLACK_RETELL_ALERT_WEBHOOK_URL` is set, that `401` alerts ops once per tenant and reason inside `WEBHOOK_ALERT_COOLDOWN_MINUTES`.
7. For a Chat Agent, configure post-chat analysis with the same custom field names used in the email rules above. Chat records use `chat:<chat_id>` in `retell_calls.retell_call_id` so retries reuse the same outbox entries.

### Retell email lookup

Configure a Retell custom function named `client_details_lookup` with method `POST` and URL `https://YOUR_HOST/tools/clients/lookup`. Leave **Payload: args only** off and define the required string parameter `phone_number`. Retell sends the agent ID and phone number in the signed body. The service uses the registered agent to find its workspace signing key and looks up the phone number within that agent's tenant. A completed lookup returns HTTP 200. The body contains `found`, `email`, and `name`. `found` is false and `email` and `name` are null when that phone number is not registered yet. `name` is null when the saved client has no name. A database error that returns no client is HTTP 404 with detail `Client not returned` and is logged as `client_lookup_not_returned`.

Retell request signing authenticates the tool call. Caller verification is a separate step if a workflow discloses a stored email to the caller. [Retell custom function setup](https://docs.retellai.com/build/single-multi-prompt/custom-function)

## Run the service

Run the API and the worker as separate supervised processes from the repository root.

```bash
uv run fastapi run
uv run python -m app.worker
```

For local development, use `fastapi dev` for the API. In an activated pip virtualenv, omit `uv run`. `GET /health` returns `{"status":"ok"}`.

The Retell endpoint acknowledges authenticated calls after the call and outbox transaction commits. Duplicate calls receive the same success response. An unknown or inactive tenant, invalid signature, or agent mismatch returns `401`. An invalid call report is logged and returns `400`. A template or temporary database failure is logged and returns `503` so Retell can retry. If retries are exhausted, correct the issue and reprocess the event from Retell.

The worker records Resend acceptance and the provider email ID in `email_deliveries`. Mailbox delivery can be checked separately in Resend. By default, the two retries use jittered delays of 30–60 seconds and 60–120 seconds, extended by `Retry-After` or the daily quota reset when applicable. Retries reuse `email_deliveries.send_payload` and the original provider key. Ambiguous sends and expired leases can be retried for up to 23 hours from the first claim, within the retry budget. When the budget or window closes, ambiguous sends move to `needs_review`. A definite daily quota rejection with no prior ambiguous send can wait past the window and start a new one at the next claim.

## Weekly report

Supabase Cron queues one email per workspace on each Monday tick, and a later tick queues any workspace an earlier tick missed. The job is `weekly-report-enqueue` with schedule `0 13-15 * * 1` (UTC): Monday at 13:00, 14:00, and 15:00 UTC. The route does not check the hour or the weekday. The job calls `enqueue_weekly_report_tick()`, which reads two Vault secrets and POSTs to the API:

```sql
select vault.create_secret('https://YOUR_HOST/internal/weekly-reports', 'weekly_report_url');
select vault.create_secret('SAME_VALUE_AS_WEEKLY_REPORT_INVOKE_SECRET', 'weekly_report_secret');
```

`WEEKLY_REPORT_INVOKE_SECRET` is the bearer token. `POST /internal/weekly-reports` checks that token, then inserts one pending `email_deliveries` row for each active tenant's workspace that had at least one voice call, then drains the outbox in that request. The drain calls `claim_receptionist_delivery` and posts to Resend, the same path as `call_analyzed` and `chat_analyzed`, so the mail leaves without a separate worker process. The drain also sends any other due call or chat row. A successful pass returns `{"status":"accepted","queued":N}`. The week is the Monday–Sunday that just ended in `REPORT_TIMEZONE`: the previous Monday 00:00 inclusive through this Monday 00:00 exclusive when the call arrives on Monday. With `America/New_York`, Monday 2026-12-14 reports Monday 2026-12-07 00:00 through Monday 2026-12-14 00:00. After-hours counts still use each workspace's business hours in `tenants.timezone`.

The subject is `Lumière Weekly Call Report – {Workspace Name} – From {YYYY-MM-DD} to {YYYY-MM-DD}`. Those dates are the first and last calendar days of the week (Monday through Sunday). The body uses the same colors and type as the credits email. Each detail value sits on its own line on a narrow screen, including in Gmail, which does not let a stylesheet turn table cells into blocks. The queue row stores the Resend body on `email_deliveries.send_payload` and is unique on `(workspace_id, period_start_date)`, so a workspace and week already queued are left alone. A later Monday tick only fills workspaces an earlier tick did not queue, then drains whatever is still due. Retries use the same backoff as call and chat mail. The worker claims whatever is still due after the request returns.

The same counts can be printed without sending mail. Dates are `REPORT_TIMEZONE` days. Omit both dates to use that same completed week. Omit `--end-date` to use seven days after `--start-date`.

```bash
uv run python scripts/weekly_report.py --tenant-id TENANT_UUID --workspace-id WORKSPACE_UUID --start-date YYYY-MM-DD
```

| Flag | Meaning |
| --- | --- |
| `--tenant-id` | Tenant UUID |
| `--workspace-id` | Workspace UUID for that tenant |
| `--start-date` | First `REPORT_TIMEZONE` day, inclusive, as `YYYY-MM-DD`. Optional |
| `--end-date` | `REPORT_TIMEZONE` end day, exclusive, as `YYYY-MM-DD`. Optional; requires `--start-date` |

In an activated pip virtualenv, omit `uv run`.

A successful run prints the tenant, workspace, tenant timezone, week range, business hours, and the counts Total Calls Answered, After Hours Calls Received, Total Bookings, and Successful Call Transfers. Calls are bucketed by `retell_calls.created_at` after the New York week is converted to UTC. Missing business hours or a missing timezone is an error. A week whose `disconnection_reason` values are all null prints a warning, as does `bookings` or `transfers` greater than `answered`.

| Code | Meaning |
| --- | --- |
| `0` | Counts printed |
| `1` | Tenant, workspace, business hours, or timezone missing, or the report query failed |
| `2` | Bad arguments |
| `3` | Configuration problem, for example a missing `SUPABASE_URL` |

## Appointment reminders

An inbound `call_analyzed` or `chat_analyzed` event with `booking_id` creates one `reminder_jobs` row per enabled channel. `reminder_kind` is `call` or `chat`. `scheduled_for` is the appointment start minus `reminder_timing_hours`. A confirmed reschedule matches the existing rows by `previous_booking_id`, writes the new `booking_id`, and sets `scheduled_for` from the new start. The same update runs when an outbound reminder call or SMS confirms a reschedule. A cancellation with that booking id sets both rows to `cancelled` and `is_active` false.

Supabase Cron runs `reminder-dispatch` every minute. `enqueue_reminder_tick()` reads two Vault secrets and posts to the API:

```sql
select vault.create_secret('https://YOUR_HOST/internal/reminders', 'reminder_url');
select vault.create_secret('SAME_VALUE_AS_REMINDER_INVOKE_SECRET', 'reminder_secret');
```

`POST /internal/reminders` claims due jobs and places the Retell call or SMS chat. Dispatch sends `from_number` and `to_number` and leaves agent selection to Retell, which uses the outbound voice or SMS agent bound to the from-number. Both sends pass only `booking_id` in `retell_llm_dynamic_variables`. The reminder agent uses that id with the attached Cal.com Get Booking tool. Dispatch still reads the destination phone and appointment start from the stored `retell_calls` row so it can place the call and skip a job whose appointment has already started. Those snapshot fields are not sent to Retell. If that phone or start is missing, or the appointment has already started, the job is skipped and Retell is not called. Every accepted `call_analyzed` or `chat_analyzed` event stores `retell_calls.call_type` when Retell sends `inbound` or `outbound`. After Retell accepts a voice reminder, the job stays `placed` until analysis arrives or the one-hour analysis timeout fails it. The analyzed webhook writes `reminder_jobs.last_retell_call` to the stored `retell_calls.id`. An outbound reminder that only completes the reminder updates the job and does not send the receptionist emails. An outbound reminder that confirms a reschedule or cancellation queues the owner and customer confirmation emails, without the owner summary, then updates or cancels the matching `reminder_jobs` rows. Do not apply the reminder migration or create these Vault secrets until that change has been reviewed.

## Monitor and reconcile email

Run the monitor once per minute from a scheduler independent of the worker. For a Linux host using cron and a configured `MAILTO` destination, add this entry using your actual repository and `uv` paths.

```cron
* * * * * cd /srv/ai_receptionist_infra && /usr/local/bin/uv run python -m app.email_outbox_monitor 2>&1
```

The monitor reports due backlog, expired claims, and unacknowledged deliveries in `failed` or `needs_review`. It logs an alert and exits with code 1 when a job has been due for more than five minutes or either unacknowledged count is above zero. A stopped worker can therefore be detected once work becomes overdue. Route the monitor's alerts and the worker's `email_provider_alert` and error-level `email_attempt_finished` logs to your alert destination. Deduplicate repeated alerts there and configure a missed-run alert based on the monitor's `email_outbox_health` log. Use a sending-only Resend key scoped to the verified sender domain. Start with one worker and set its request rate below the team quota, allowing for other applications using the same team.

For `failed` or `needs_review`, look up the original request in Resend using the delivery key, time and restricted request records. If Resend confirms acceptance, update the terminal row to `accepted` with the confirmed provider email ID and acceptance timestamp, clear `last_error` and leave `next_attempt_at` null. If the evidence is inconclusive, keep the row in review. Set `alert_acknowledged_at = now()` when you have triaged a terminal row and want to silence repeated alerts for it.

After confirming the previous request was never accepted and correcting the cause, requeue the same terminal row by setting `status = 'pending'`, `next_attempt_at = now()`, `first_attempt_at = null`, `attempt_count = 0`, `last_error = null` and `updated_at = now()`. Clear `alert_acknowledged_at` when setting either `accepted` or `pending`. Guard the update by ID, terminal status, and the `updated_at` read during review. Preserve the idempotency key. For `missing_recipient`, verify the intended address and update both `recipient_email` and the stored payload's `to` field in the same transaction before requeueing.

## Cutover and verification

Apply the migrations, seed and verify the existing tenant, and drain the legacy sender before switching the Retell webhook URL. Exclude pre-cutover calls from manual replay because their sends have no delivery ledger in the new service. Verify one new booking end to end by checking the call, contact, three email rows, and their provider message IDs before onboarding additional tenants.

The first four migrations form the fresh database baseline. Stop the old API and worker before the reset. The reset removes existing application data, including the delivery ledger. Preserve any tenant configuration or delivery records you need before resetting. After applying all migrations, seed the tenants and their agents, deploy the matching API and worker, verify acceptance for one new booking, and enable the independent health check.

Run `uv run pytest` for the unit tests. For integration tests, apply the migrations to a disposable, empty local Supabase stack. Set `TEST_SUPABASE_URL` and `TEST_SUPABASE_SECRET_KEY` to that stack's API URL and secret key. Set `TEST_DATABASE_URL` to the same stack's Postgres connection string for test fixtures and assertions. Run the same test command. The webhook and worker use the Data API during the tests, and email sends are stubbed.
