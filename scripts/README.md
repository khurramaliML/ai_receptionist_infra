# Business profile extractor (`scripts/`)

Standalone command line tool. It takes one or more website URLs, researches the business with OpenAI
web search, stores the complete profile as JSON, and writes one knowledge base text file per service
for the receptionist.

```
python main.py --url <url> [<url> ...]
        ->  validate the URL(s)
        ->  research the business (OpenAI web search)
        ->  scripts/profiles/<business-name>.json
        ->  scripts/profiles/<business-name>-agent-config.md (name, hours, services, prices, FAQs)
        ->  scripts/kb/<service-title>.txt (one file per service)
```

This folder is **self-contained**: it does not import from the main `app` package, so it runs on its
own with just its own dependencies installed.

## Directory structure

```
scripts/
├── main.py              CLI entry point: --url parsing, error handling, exit codes
├── service.py           Core logic: research, JSON + per-service knowledge base output
├── config.py            Environment driven settings: OpenAI, output paths
├── .env.example         Settings template
├── README.md            This file
├── profiles/            Runtime output: <business-name>.json, one file per business
└── kb/                  Runtime output: <service-title>.txt, one knowledge base file per service
```

* `profiles/` and `kb/` are created on the first run; relative `PROFILES_DIR` and `KB_DIR` values
  resolve against `scripts/`, so output lands in the same place from any working directory.

## Dependencies

Requires **Python 3.11 or newer** and these packages:

| Package | Version | Used for |
| --- | --- | --- |
| `openai` | `>=3.55.1` | Web search research and structured profile output |
| `pydantic` | `>=2.9` | Profile validation and URL parsing |
| `pydantic-settings` | `>=2.6` | Loading settings from the environment and `.env` (`python-dotenv` comes with it) |

Install them on their own:

```bash
pip install "openai>=3.55.1" "pydantic>=2.9" "pydantic-settings>=2.6"
```

If you already use this repository, the same packages ship in the root `requirements.txt`, so
`pip install -r requirements.txt` from the repository root also works.

## Configuration

Copy [scripts/.env.example](file:///d:/ai_receptionist_infra/scripts/.env.example) to `scripts/.env`
and fill in the values you need, or export them as real environment variables (which take
precedence). Settings are read from `scripts/.env` and then the current directory's `.env`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | none | Research key. **Required**; without it the run exits with code 3 |
| `OPENAI_MODEL` | `gpt-6-luna` | Search model; a name containing `search` uses Chat Completions |
| `OPENAI_SEARCH_CONTEXT_SIZE` | `high` | `low`, `medium`, or `high` |
| `OPENAI_REQUEST_TIMEOUT_SECONDS` | `200` | Upstream research timeout |
| `PROFILES_DIR` | `profiles` | Profile JSON directory, relative to `scripts/` |
| `KB_DIR` | `kb` | Knowledge base directory, relative to `scripts/` |

## Usage

Run from inside `scripts/`:

```bash
python main.py --url https://example.com
```

or from the repository root:

```bash
python scripts/main.py --url https://example.com
```

`--url` is required and takes one or more `http` or `https` URLs. The first is the primary source and
supplies the stored `source_url`; the extra URLs are handed to the model as additional seed pages to
open, which helps when a key page is hard to reach through link discovery alone:

```bash
python main.py --url https://www.example.com/ https://www.example.com/services/medical-facials/
```

All URLs are validated independently; an invalid or missing URL prints a clear message and exits with
code 2. Keep the extra URLs on the same site: the web search stays restricted to the hosts you pass,
and a URL on another domain is ignored by the search filter.

On success the script prints where the files were written:

```
Business: Example Domain
Profile JSON: scripts/profiles/example-domain.json
Knowledge base: scripts/kb
Services: 0
Duplicate: no
```

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Profile stored |
| `2` | Invalid or missing arguments (`--url`) |
| `3` | Configuration problem, for example `OPENAI_API_KEY` is not set |
| `4` | Research failed upstream, timed out, or returned an unusable result |
| `5` | The profile could not be written to disk |
| `130` | Interrupted by the user |

## Output files

The research prompt preserves published hours even when sources disagree. Each day keeps branch
labels and, for conflicting schedules, page labels such as `homepage footer` and `contact page`.
`Not available` means no hours were published for that day or branch.

`prices` includes published fixed prices, starting prices, ranges, per-unit rates, packages,
membership rates, and promotions, with their units, branch, eligibility, and dates when stated.
Multiple options for a service share one entry; conflicting prices retain page labels, and historical
or expired offers are marked accordingly. The same details appear in the service's knowledge base.
Source URLs remain in `citations`.

Test the two businesses in separate runs (multiple seed URLs in one run describe the same business):

```bash
python scripts/main.py --url https://www.tribecamedspa.com/
python scripts/main.py --url https://www.perfectmedspa.com/
```

`scripts/profiles/<business-name>.json` holds the request metadata followed by the complete profile
(the hours array is abbreviated below). Its `knowledge_base` field embeds each entry's `title` and
`content`, never file names, FAQs, prices, or other profile fields:

```json
{
  "generated_at": "2026-11-20T21:08:58+00:00",
  "source_url": "https://example.com/",
  "research_url": "https://example.com/",
  "business_name": "Example Domain",
  "working_hours": ["Monday 9:00 AM to 6:00 PM", "... six more days"],
  "services": ["Example Service"],
  "prices": [],
  "faqs": [],
  "citations": ["https://example.com/"],
  "knowledge_base": [
    {
      "title": "Example Service",
      "content": "What it is: ...\nDuration: ...\nPrice: ...\nBooking and policies: ..."
    }
  ]
}
```

For every entry in the profile's knowledge base, one plain text file is written as
`scripts/kb/<service-title>.txt`, named after the entry's `title` and containing a
`## <service-title>` heading followed by its content:

```
## Example Service
What it is: ...
Duration: ...
Price: ...
Booking and policies: ...
```

The content is written as plain prose with no Markdown, and never contains URLs, domain names,
links, or citations; the sources are recorded only in the profile's `citations` field.

A profile with no verified services writes no knowledge base files and leaves `knowledge_base` as an
empty list.

## Duplicate business names

* Same business name again: the existing `.json` and its knowledge base files are refreshed in place,
  the summary prints `Duplicate: yes`, and the log line `business_profile_duplicate action=overwrite`
  is written.
* Two different names that slugify to the same file (for example `Glow Med Spa` and `Glow  Med Spa`):
  the second business is stored as `glow-med-spa-2.json` instead of overwriting the first, logged as
  `business_profile_name_collision`.
* Writes go through a temporary file and an atomic replace, so an interrupted write cannot truncate
  an existing profile.

## Logging

Everything logs through the `scripts.service` logger: routine progress at `INFO`, problems at
`WARNING` or `ERROR`. Lines include `business_profile_request`, `business_profile_dir_ready`,
`business_profile_duplicate`, `business_profile_json_stored`, `business_profile_kb_stored`,
`business_profile_stored`, `business_profile_response` (elapsed time and token usage), and
`business_profile_search_usage` (the number of `web_search_call` items returned per request), plus
`business_profile_dir_failed` / `business_profile_write_failed` on storage errors.

For example: `business_profile_search_usage model=gpt-6-luna web_search_calls=12`.
This counts all web search tool actions, including searches, page opens, and finds, rather than
citations or unique pages. Chat Completions search models log `web_search_calls=unknown` because
their responses do not expose individual web search calls. Failed requests without a returned
response have no count.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `error: OPENAI_API_KEY is not set` (exit 3) | `OPENAI_API_KEY` is unset or blank. Add it to `scripts/.env` or export it, then retry. |
| `error: ... is not a valid http(s) URL` (exit 2) | One of the `--url` values is missing a scheme or malformed. Pass full `http(s)` URLs. |
| `error: business profile extraction failed (...)` (exit 4) | Upstream failure, timeout, or an unusable model response. Inspect `business_profile_upstream_failed`, `business_profile_invalid`, or `business_profile_transport_failed`. |
| `error: could not store the business profile (...)` (exit 5) | Directory or file write failed. Check `PROFILES_DIR`/`KB_DIR` permissions and the `business_profile_dir_failed` log. |
| Files updated but the summary says `Duplicate: yes` | Expected: the same business name refreshes its own files. |
| Old profile still has old facts | The extractor reports only what the live site publishes. Re-run with the URL to refresh. |

## Weekly report

`scripts/weekly_report.py` prints one workspace's call counts. It does not send the weekly email. Scheduled mail is described in the repository README. The script imports the main `app` package and reads settings from the repository root `.env` and the process environment. Run it from the repository root. Dates are `REPORT_TIMEZONE` days: the start is inclusive and the end is exclusive. Omit both dates to use the last completed Monday–Sunday week (previous Monday 00:00 through this Monday 00:00 when today is Monday). Omit `--end-date` to use seven days after `--start-date`. After-hours counts still use the tenant timezone.

```bash
python scripts/weekly_report.py --tenant-id TENANT_UUID --workspace-id WORKSPACE_UUID --start-date YYYY-MM-DD
```

| Flag | Meaning |
| --- | --- |
| `--tenant-id` | Tenant UUID |
| `--workspace-id` | Workspace UUID for that tenant |
| `--start-date` | First `REPORT_TIMEZONE` day, inclusive, as `YYYY-MM-DD`. Optional |
| `--end-date` | `REPORT_TIMEZONE` end day, exclusive, as `YYYY-MM-DD`. Optional; requires `--start-date` |

On success the script prints the tenant timezone, the `REPORT_TIMEZONE` week, business hours, and these counts. Missing business hours or a missing timezone is an error and does not print `After Hours Calls Received: 0`.

```
tenant: TENANT_UUID
workspace: WORKSPACE_UUID
timezone: America/Chicago
week: YYYY-MM-DD 00:00 to YYYY-MM-DD 00:00 America/New_York (start inclusive, end exclusive; the zone is REPORT_TIMEZONE)
business_hours: mon 09:00-17:00; tue 09:00-17:00; wed 09:00-17:00; thu 09:00-17:00; fri 09:00-17:00; sat closed; sun closed (opening buffer 5 min)
Total Calls Answered: 0
After Hours Calls Received: 0
Total Bookings: 0
Successful Call Transfers: 0
```

A week where `disconnection_reason` is missing or null on every call prints `warning: disconnection_reason is missing or null for every call this week`. `bookings` or `transfers` greater than `answered` prints a warning too.

| Code | Meaning |
| --- | --- |
| `0` | Counts printed |
| `1` | Tenant, workspace, business hours, or timezone missing, or the report query failed |
| `2` | Bad arguments |
| `3` | Configuration problem, for example a missing `SUPABASE_URL` |
