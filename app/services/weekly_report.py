import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from postgrest.exceptions import APIError

from app.config import Settings
from app.supabase_client import admin_database

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_NAMES = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_PAGE = 1000
_CALL_COLUMNS = (
    "id,retell_call_id,call_status,booking_confirmed,disconnection_reason,"
    "workspace_id,notification_data,created_at"
)
_CALL_COLUMNS_WITHOUT_REASON = (
    "id,retell_call_id,call_status,booking_confirmed,workspace_id,notification_data,created_at"
)


@dataclass(frozen=True)
class CallRecord:
    retell_call_id: str
    call_status: str
    booking_confirmed: bool
    disconnection_reason: str | None
    workspace_id: str | None
    request_type: str | None
    created_at: datetime | None


@dataclass(frozen=True)
class WeeklyCounts:
    answered: int
    after_hours: int
    bookings: int
    transfers: int


@dataclass(frozen=True)
class WeeklyReport:
    timezone_name: str
    week_start: datetime
    week_end: datetime
    business_hours: object
    buffer_minutes: int
    counts: WeeklyCounts
    voice_calls: int
    reason_missing: bool


def is_after_hours(
    created_at: datetime, timezone_name: str, business_hours: object, buffer_minutes: int,
) -> bool | None:
    """True through the opening buffer and from closing on. None when the hours cannot be applied."""
    schedule = _schedule(business_hours, buffer_minutes)
    if schedule is None or created_at.tzinfo is None:
        return None
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return None
    return _outside(created_at, timezone_name, schedule)


def weekly_counts(
    calls: Sequence[CallRecord],
    timezone_name: str,
    hours_by_workspace: Mapping[str, object],
    buffer_minutes: int,
) -> WeeklyCounts:
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ValueError("tenant timezone is missing")
    timezone_name = timezone_name.strip()
    ZoneInfo(timezone_name)
    if not hours_by_workspace:
        raise ValueError("workspace business hours are missing")
    schedules = {
        workspace_id: _checked_schedule(hours, buffer_minutes)
        for workspace_id, hours in hours_by_workspace.items()
    }
    answered = after_hours = bookings = transfers = 0
    for call in calls:
        if call.retell_call_id.startswith("chat:"):
            continue
        if call.disconnection_reason == "call_transfer":
            transfers += 1
        if call.booking_confirmed and call.request_type == "booking":
            bookings += 1
        if call.call_status != "ended" or call.disconnection_reason == "no_concurrency_fallback":
            continue
        answered += 1
        schedule = schedules.get(call.workspace_id) if call.workspace_id is not None else None
        if schedule is None or call.created_at is None or call.created_at.tzinfo is None:
            continue
        if _outside(call.created_at, timezone_name, schedule):
            after_hours += 1
    return WeeklyCounts(answered, after_hours, bookings, transfers)


def weekly_client_report(
    settings: Settings,
    tenant_id: UUID,
    workspace_id: UUID,
    week_start: date | None = None,
    week_end: date | None = None,
) -> WeeklyReport | None:
    """Count one workspace's calls for one report-timezone week. The end day is exclusive."""
    tenant_rows = (
        admin_database(settings).table("tenants").select("id,timezone")
        .eq("id", str(tenant_id)).execute().data or []
    )
    if not tenant_rows:
        return None
    if len(tenant_rows) > 1:
        raise ValueError("duplicate tenant")
    timezone_name = tenant_rows[0].get("timezone")
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ValueError("tenant timezone is missing")
    timezone_name = timezone_name.strip()
    ZoneInfo(timezone_name)
    zone = ZoneInfo(settings.report_timezone)
    start_day, end_day = _resolve_dates(week_start, week_end, datetime.now(zone).date())
    local_start = datetime.combine(start_day, time.min, tzinfo=zone)
    local_end = datetime.combine(end_day, time.min, tzinfo=zone)
    utc_start = local_start.astimezone(UTC)
    utc_end = local_end.astimezone(UTC)
    tenant = str(tenant_id)
    workspace = str(workspace_id)
    # id is the primary key; tenant_id keeps the workspace inside this tenant.
    try:
        workspace_rows = (
            admin_database(settings).table("tenant_workspaces").select("id,business_hours")
            .eq("id", workspace).eq("tenant_id", tenant).execute().data or []
        )
    except APIError as exc:
        if _missing_column(exc, "business_hours"):
            raise ValueError("workspace business hours are missing") from exc
        raise
    if not workspace_rows:
        return None
    if len(workspace_rows) > 1:
        raise ValueError("duplicate workspace")
    hours = workspace_rows[0].get("business_hours")
    _checked_schedule(hours, settings.after_hours_buffer_minutes)
    try:
        rows = _calls(settings, tenant, workspace, utc_start, utc_end, _CALL_COLUMNS)
        column_missing = False
    except APIError as exc:
        if not _missing_column(exc, "disconnection_reason"):
            raise
        rows = _calls(settings, tenant, workspace, utc_start, utc_end, _CALL_COLUMNS_WITHOUT_REASON)
        column_missing = True
    records = [_record(row) for row in rows]
    voice = [call for call in records if not call.retell_call_id.startswith("chat:")]
    reason_missing = column_missing or (
        bool(voice) and all(call.disconnection_reason is None for call in voice)
    )
    return WeeklyReport(
        timezone_name=timezone_name,
        week_start=local_start,
        week_end=local_end,
        business_hours=hours,
        buffer_minutes=settings.after_hours_buffer_minutes,
        counts=weekly_counts(records, timezone_name, {workspace: hours}, settings.after_hours_buffer_minutes),
        voice_calls=len(voice),
        reason_missing=reason_missing,
    )


def format_business_hours(hours: object) -> str:
    if not isinstance(hours, dict):
        return "missing"
    parts: list[str] = []
    for day in _WEEKDAYS:
        label = _DAY_NAMES[day]
        windows = hours.get(day, [])
        if not isinstance(windows, list) or not windows:
            parts.append(f"{label} closed")
            continue
        spans = [
            f"{item[0]}-{item[1]}"
            for item in windows
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
        parts.append(f"{label} {', '.join(spans)}" if spans else f"{label} closed")
    return "; ".join(parts)


def format_week(report: WeeklyReport) -> str:
    start = report.week_start.strftime("%Y-%m-%d %H:%M")
    end = report.week_end.strftime("%Y-%m-%d %H:%M")
    zone = report.week_start.tzinfo
    name = zone.key if isinstance(zone, ZoneInfo) else ""
    return f"{start} to {end} {name}"


def _resolve_dates(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    if start is None:
        if end is not None:
            raise ValueError("start date is required when end date is set")
        # Last completed Monday–Sunday week. On Monday this is the previous Monday
        # 00:00 inclusive through this Monday 00:00 exclusive.
        week_end = today - timedelta(days=today.weekday())
        return week_end - timedelta(days=7), week_end
    resolved_end = start + timedelta(days=7) if end is None else end
    if resolved_end <= start:
        raise ValueError("end date must be after start date")
    return start, resolved_end


def _calls(
    settings: Settings, tenant: str, workspace: str, utc_start: datetime, utc_end: datetime, columns: str,
) -> list[dict]:
    return _every(lambda: (
        admin_database(settings).table("retell_calls")
        .select(columns)
        .eq("tenant_id", tenant)
        .eq("workspace_id", workspace)
        .gte("created_at", utc_start.isoformat())
        .lt("created_at", utc_end.isoformat())
        .order("id")
    ))


def _missing_column(exc: APIError, column: str) -> bool:
    blob = " ".join(str(part) for part in (exc.code, exc.message, exc.details) if part)
    return column in blob and any(
        token in blob for token in ("42703", "PGRST204", "does not exist", "schema cache")
    )


def _checked_schedule(business_hours: object, buffer_minutes: int) -> dict[str, list[tuple[time, time]]]:
    if not isinstance(business_hours, dict) or not business_hours:
        raise ValueError("workspace business hours are missing")
    schedule = _schedule(business_hours, buffer_minutes)
    if schedule is None:
        raise ValueError("workspace business hours are invalid")
    return schedule


def _schedule(business_hours: object, buffer_minutes: int) -> dict[str, list[tuple[time, time]]] | None:
    if not isinstance(business_hours, dict) or buffer_minutes < 0:
        return None
    opening = timedelta(minutes=buffer_minutes)
    schedule: dict[str, list[tuple[time, time]]] = {}
    for day_name in _WEEKDAYS:
        windows = _windows(business_hours.get(day_name, []), opening)
        if windows is None:
            return None
        schedule[day_name] = windows
    return schedule


def _windows(day: object, opening: timedelta) -> list[tuple[time, time]] | None:
    if not isinstance(day, list):
        return None
    windows: list[tuple[time, time]] = []
    for item in day:
        if not isinstance(item, list | tuple) or len(item) != 2:
            return None
        opened = _clock(item[0])
        closed = _clock(item[1])
        if opened is None or closed is None or opened >= closed:
            return None
        start = datetime.combine(date.min, opened) + opening
        end = datetime.combine(date.min, closed)
        if start.date() == date.min and end.date() == date.min and start < end:
            windows.append((start.time(), end.time()))
    return windows


def _clock(value: object) -> time | None:
    if not isinstance(value, str) or _HHMM.fullmatch(value) is None:
        return None
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def _outside(created_at: datetime, timezone_name: str, schedule: Mapping[str, Sequence[tuple[time, time]]]) -> bool:
    local = created_at.astimezone(ZoneInfo(timezone_name))
    moment = local.time()
    # Exclusive start: a call logged at opening plus the buffer is still after-hours.
    return not any(start < moment < end for start, end in schedule[_WEEKDAYS[local.weekday()]])


def _record(row: dict) -> CallRecord:
    details = row.get("notification_data")
    request_type = details.get("request_type") if isinstance(details, dict) else None
    reason = row.get("disconnection_reason")
    workspace_id = row.get("workspace_id")
    return CallRecord(
        retell_call_id=str(row.get("retell_call_id") or ""),
        call_status=str(row.get("call_status") or ""),
        booking_confirmed=row.get("booking_confirmed") is True,
        disconnection_reason=reason if isinstance(reason, str) and reason else None,
        workspace_id=str(workspace_id) if workspace_id else None,
        request_type=request_type if isinstance(request_type, str) else None,
        created_at=_created_at(row.get("created_at")),
    )


def _created_at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _every(build: Callable[[], object]) -> list[dict]:
    # The tenant-and-week filter is not unique, so read every page.
    offset = 0
    rows: list[dict] = []
    while True:
        page = build().range(offset, offset + _PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < _PAGE:
            return rows
        offset += _PAGE
