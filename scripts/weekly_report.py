"""Print one workspace's weekly call counts.

Run from the repository root:

    python scripts/weekly_report.py --tenant-id UUID --workspace-id UUID --start-date YYYY-MM-DD

``--start-date`` is the first local day, inclusive. ``--end-date`` is exclusive and
defaults to seven days later. Omit both to use the last completed Monday–Sunday
week in the tenant's timezone. The window is converted to UTC for the query.
Settings are read from the repository ``.env`` and the process environment.

Exit codes:
    0  counts printed
    1  tenant, workspace, business hours, or timezone missing, or the report query failed
    2  bad or missing arguments (argparse)
    3  configuration problem, for example a missing SUPABASE_URL
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from uuid import UUID

import httpx
from postgrest.exceptions import APIError
from pydantic import ValidationError
from zoneinfo import ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.services.weekly_report import weekly_client_report

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 3
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_LABELS = (
    ("answered", "Total Calls Answered"),
    ("after_hours", "After Hours Calls Received"),
    ("bookings", "Total Bookings"),
    ("transfers", "Successful Call Transfers"),
    ("unclassified", "Unclassified Calls"),
)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a date in YYYY-MM-DD form") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weekly_report.py",
        description="Count one workspace's calls for a local week. The end day is exclusive.",
    )
    parser.add_argument("--tenant-id", required=True, type=UUID, help="Tenant UUID.")
    parser.add_argument("--workspace-id", required=True, type=UUID, help="Workspace UUID for that tenant.")
    parser.add_argument(
        "--start-date",
        type=parse_date,
        help="First local day, inclusive, as YYYY-MM-DD. Defaults to the Monday of the last completed week.",
    )
    parser.add_argument(
        "--end-date",
        type=parse_date,
        help="Local end day, exclusive, as YYYY-MM-DD. Defaults to seven days after the start date.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.end_date is not None and args.start_date is None:
        parser.error("--end-date requires --start-date")
    if args.start_date is not None and args.end_date is not None and args.end_date <= args.start_date:
        parser.error("--end-date must be after --start-date")
    try:
        settings = Settings(_env_file=ROOT / ".env")
    except ValidationError as exc:
        print(f"error: missing or invalid settings ({exc.error_count()} field(s))", file=sys.stderr)
        return EXIT_CONFIG
    try:
        report = weekly_client_report(
            settings, args.tenant_id, args.workspace_id, args.start_date, args.end_date,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except ZoneInfoNotFoundError:
        print("error: tenant timezone is not a valid IANA name", file=sys.stderr)
        return EXIT_FAILED
    except (APIError, httpx.RequestError) as exc:
        print(f"error: could not read the weekly report ({type(exc).__name__})", file=sys.stderr)
        return EXIT_FAILED
    if report is None:
        print("error: tenant or workspace not found", file=sys.stderr)
        return EXIT_FAILED
    start = report.week_start.strftime("%Y-%m-%d %H:%M")
    end = report.week_end.strftime("%Y-%m-%d %H:%M")
    print(f"client: {report.client_name}")
    print(f"tenant: {args.tenant_id}")
    print(f"workspace: {args.workspace_id}")
    print(f"timezone: {report.timezone_name}")
    print(f"week: {start} to {end} {report.timezone_name} (start inclusive, end exclusive)")
    print(f"business_hours: {_format_hours(report.business_hours)} (opening buffer {report.buffer_minutes} min)")
    counts = report.counts
    for name, label in _LABELS:
        print(f"{label}: {getattr(counts, name)}")
    if report.reason_missing:
        print("warning: disconnection_reason is missing or null for every call this week")
    if counts.bookings > counts.answered or counts.transfers > counts.answered:
        print("warning: bookings or transfers is greater than answered")
    return EXIT_OK


def _format_hours(hours: object) -> str:
    if not isinstance(hours, dict):
        return "missing"
    parts: list[str] = []
    for day in _DAYS:
        windows = hours.get(day, [])
        if not isinstance(windows, list) or not windows:
            parts.append(f"{day} closed")
            continue
        spans = [
            f"{item[0]}-{item[1]}"
            for item in windows
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
        parts.append(f"{day} {', '.join(spans)}" if spans else f"{day} closed")
    return "; ".join(parts)


if __name__ == "__main__":
    raise SystemExit(main())
