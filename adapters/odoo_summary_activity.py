"""Read bounded, recipient-visible activity evidence for the summary."""

from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
import json
from typing import TYPE_CHECKING

from ._core import risk_summary as core
from .odoo_task_tools import _utc_midnight

if TYPE_CHECKING:
    from odoo.api import Environment
    from odoo.orm.models import BaseModel

_LIMIT: int = 1000
type _Event = tuple[datetime, int, str, int | str, int | str]
type Activity = tuple[core.ActivitySource, core.ActivitySource, str]


def _instant(value: object) -> datetime | None:
    """Normalize an ORM datetime to UTC; e.g. _instant(False) returns None."""
    try:
        if isinstance(value, str) and (" " in value or "T" in value):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def _fields(model: "BaseModel", names: tuple[str, ...]) -> bool:
    """Require readable ORM fields; e.g. _fields(messages, ('date',))."""
    return set(names).issubset(model.fields_get(allfields=names, attributes=("type",)))


def _events(rows: list[dict[str, object]], task_ids: tuple[int, ...], task_field: str,
            time_field: str, start: datetime, end: datetime) -> dict[int, tuple[int, datetime]]:
    """Index valid scoped rows by ID; e.g. _events([], (), 'res_id', 'date', start, end) returns {}."""
    allowed: set[int] = set(task_ids)
    events: dict[int, tuple[int, datetime]] = {}
    for row in rows:
        rid, task = row.get("id"), row.get(task_field)
        instant: datetime | None = _instant(row.get(time_field))
        if type(rid) is int and rid > 0 and type(task) is int and task in allowed and instant is not None and start <= instant <= end:
            events[rid] = task, instant
    return events


def _movement(env: "Environment", task_ids: tuple[int, ...], start: datetime, end: datetime) -> dict[int, _Event]:
    """Find recent visible stage/status transitions. _movement(env, ids, start, end) returns latest by task."""
    if not {"mail.message", "mail.tracking.value"}.issubset(env.registry.models):
        return {}
    tasks: BaseModel = env["project.task"]
    tracked: tuple[str, ...] = ("stage_id", "state")
    visible_fields: dict[str, object] = tasks.fields_get(allfields=tracked, attributes=("type",))
    messages: BaseModel = env["mail.message"]
    message_fields: tuple[str, ...] = ("id", "res_id", "date")
    if not visible_fields or not _fields(messages, (*message_fields, "model", "message_type")):
        return {}
    rows: list[dict[str, object]] = messages.search_read(
        [("model", "=", "project.task"), ("res_id", "in", list(task_ids)), ("message_type", "=", "tracking"),
         ("date", ">=", start.replace(tzinfo=None)), ("date", "<=", end.replace(tzinfo=None))],
        fields=list(message_fields), order="date desc, id desc", limit=_LIMIT, load=None,
    )
    events: dict[int, tuple[int, datetime]] = _events(rows, task_ids, "res_id", "date", start, end)
    if not events:
        return {}
    # Same narrow bridge as OdooTaskSource.history: only previously authorized
    # messages and task fields, not arbitrary tracking, chatter or stage records.
    tracking: BaseModel = env["mail.tracking.value"].sudo()
    pending: list[tuple[int, _Event]] = []
    stages: set[int] = set()
    for field, column in (("stage_id", "integer"), ("state", "char")):
        if field not in visible_fields:
            continue
        old_key, new_key = f"old_value_{column}", f"new_value_{column}"
        fields: tuple[str, ...] = ("mail_message_id", old_key, new_key)
        if not _fields(tracking, fields):
            continue
        values: list[dict[str, object]] = tracking.search_read(
            [("mail_message_id", "in", sorted(events)), ("field_id.model", "=", "project.task"), ("field_id.name", "=", field)],
            fields=list(fields), order="mail_message_id desc, id desc", limit=_LIMIT, load=None,
        )
        for value in values:
            mid, old, new = value.get("mail_message_id"), value.get(old_key), value.get(new_key)
            if type(mid) is not int or mid not in events or old == new:
                continue
            if field == "stage_id" and type(old) is int and type(new) is int and min(old, new) > 0:
                stages.update((old, new))
            elif field != "state" or not isinstance(old, str) or not isinstance(new, str) or not old or not new:
                continue
            task, instant = events[mid]
            pending.append((task, (instant, mid, field, old, new)))
    visible_stages: set[int] = set()
    if stages:
        visible_stages = set(env["project.task.type"].with_context(active_test=False).search([("id", "in", sorted(stages))]).ids)
    latest: dict[int, _Event] = {}
    for task, event in pending:
        if event[2] == "stage_id" and (event[3] not in visible_stages or event[4] not in visible_stages):
            continue
        if task not in latest or event > latest[task]:
            latest[task] = event
    return latest


def _timesheets(env: "Environment", project_id: int, task_ids: tuple[int, ...], start: datetime,
                end: datetime) -> dict[int, _Event]:
    """Find recent registrations, not work dates. _timesheets(env, 3, ids, start, end) returns latest by task."""
    if "account.analytic.line" not in env.registry.models:
        return {}
    lines: BaseModel = env["account.analytic.line"]
    fields: tuple[str, ...] = ("id", "task_id", "create_date")
    if not _fields(lines, (*fields, "project_id", "employee_id")):
        return {}
    rows: list[dict[str, object]] = lines.search_read(
        [("project_id", "=", project_id), ("task_id", "in", list(task_ids)), ("employee_id", "!=", False),
         ("create_date", ">=", start.replace(tzinfo=None)), ("create_date", "<=", end.replace(tzinfo=None))],
        fields=list(fields), order="create_date desc, id desc", limit=_LIMIT, load=None,
    )
    latest: dict[int, _Event] = {}
    for rid, (task, instant) in _events(rows, task_ids, "task_id", "create_date", start, end).items():
        event: _Event = (instant, rid, "timesheet", 0, 0)
        if task not in latest or event > latest[task]:
            latest[task] = event
    return latest


def read_summary_activity(env: "Environment", project_id: int, task_ids: tuple[int, ...], *, checked_at: datetime,
                          project_timezone: tzinfo) -> dict[int, Activity]:
    """Read recent activity for already authorized tasks under the same recipient.

    Return observed movement, time-entry registration and a private fingerprint
    per task. Native history never proves coverage. For example,
    read_summary_activity(env, 3, (), checked_at=now, project_timezone=UTC) returns {}.
    """
    from odoo.exceptions import AccessError, MissingError  # noqa: PLC0415

    if not task_ids:
        return {}
    if checked_at.utcoffset() is None:
        raise ValueError("The activity check must include a UTC offset.")
    end: datetime = checked_at.astimezone(UTC)
    try:
        start: datetime = _utc_midnight(
            end.astimezone(project_timezone).date() - timedelta(days=6), project_timezone,
        ).replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return {}
    try:
        movement: dict[int, _Event] = _movement(env, task_ids, start, end)
    except (AccessError, MissingError):
        movement = {}
    try:
        timesheets: dict[int, _Event] = _timesheets(env, project_id, task_ids, start, end)
    except (AccessError, MissingError):
        timesheets = {}
    observed: dict[int, Activity] = {}
    for task in movement.keys() | timesheets.keys():
        transition, registration = movement.get(task), timesheets.get(task)
        proof: str = sha256(json.dumps(
            [[event[0].isoformat(), *event[1:]] if event else None for event in (transition, registration)],
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")).hexdigest()
        observed[task] = (core.ActivitySource(transition[0] if transition else None, False),
                          core.ActivitySource(registration[0] if registration else None, False), proof)
    return observed
