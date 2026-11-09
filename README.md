# AI receptionist infra

[github.com/turabali514/ai_receptionist_infra](https://github.com/turabali514/ai_receptionist_infra)

FastAPI service for the Lumière med spa receptionist. Retell posts each finished call here. The owner receives a call summary. A confirmed booking, a reschedule, or a cancellation also emails the owner and the customer through Resend.

## Clone

```bash
git clone https://github.com/turabali514/ai_receptionist_infra.git
cd ai_receptionist_infra
```

## What a call produces

Every accepted `call_analyzed` event emails the owner `owner-call-summary.html`. The `request_type` on `call.call_analysis.custom_analysis_data` decides the rest. Matching is case-insensitive.

| `request_type` | Extra mail | Templates |
| --- | --- | --- |
| `booking`, and `booking_confirmed` is true | Owner and customer | `owner-notification.html`, `customer-confirmation.html` |
| `rescheduling` | Owner and customer | `owner-reschedule.html`, `customer-reschedule.html` |
| `cancellation` | Owner and customer | `owner-cancellation.html`, `customer-cancellation.html` |
| Anything else | Owner summary only | `owner-call-summary.html` |

The customer message is skipped when `caller_email` is missing or not a valid address. The owner summary still goes out.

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
| `RETELL_API_KEY` | yes | Verifies `X-Retell-Signature` |
| `RESEND_API_KEY` | yes | Sends mail |
| `HOST_EMAIL` | yes | From address, for example `Lumière <notifications@yourdomain.com>` |
| `OWNER_EMAIL` | yes | Spa owner inbox |
| `SPA_PHONE` | no | Shown in the templates |
| `SPA_PHONE_E164` | no | E.164 form of the spa number |
| `SPA_TIMEZONE` | no | Call time display. Default `America/New_York` |
| `BOOKING_URL` | no | https link in the templates |
| `RESCHEDULE_URL` | no | https link in the templates |
| `CANCELLATION_URL` | no | https link in the templates |
| `BOOKING_DETAILS_URL` | no | https link in the templates |

URL settings must be `https` when set. `SPA_PHONE_E164` must be E.164 when set.

## Run

With uv:

```bash
uv run fastapi dev
```

With the pip virtualenv activated:

```bash
fastapi dev
```

In Retell, set the webhook URL to `POST /webhooks/retell`. `GET /health` returns `{"status":"ok"}`. Interactive API docs are at `/docs`.

## Webhook

`POST /webhooks/retell` reads the raw body, checks `X-Retell-Signature`, then answers.

| Result | When |
| --- | --- |
| `200 {"status":"accepted"}` | Signature is valid. Events other than `call_analyzed` are acknowledged and ignored. A `call_analyzed` body that fails validation is acknowledged, logged, and not emailed. |
| `401` | Missing or invalid signature |
| `400` | Body is not UTF-8 JSON, or JSON is not an object |
| `413` | Body is larger than 1 MiB |

Mail is sent after the response, in a background task. A Resend failure is logged and does not change the 200. Each send uses an idempotency key of `call_id/template_name`.
