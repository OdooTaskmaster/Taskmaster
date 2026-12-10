"""Authorize persisted risk summaries in the active Odoo request snapshot."""

from datetime import tzinfo
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfoNotFoundError

from ._core import summary_store
from .odoo_summary_activity import Activity, read_summary_activity
from .odoo_task_reader import _read_task_projection, readable_projects

if __package__ and "." in __package__:
    from ..application.project_time import project_zone  # noqa: TID252
else:
    from application.project_time import project_zone

if TYPE_CHECKING:
    from odoo.api import Environment

_FIELDS: tuple[str, ...] = ("id", "name", "active", "state", "is_closed", "date_deadline", "user_ids")


def can_read_summary(env: "Environment", saved: summary_store.SavedSummary) -> bool:
    """Check the recipient, project and all recorded source records and fields.

    Unknown provenance fails closed, including when the snapshot has no rows.
    Example: can_read_summary(env, saved) returns False after membership revocation.
    """
    from odoo.exceptions import AccessError, MissingError  # noqa: PLC0415

    snapshot = saved.summary
    sources: tuple[int, ...] | None = snapshot.source_task_ids
    if env.uid != saved.recipient_id or sources is None or not readable_projects(env, saved.project_id):
        return False
    rows: tuple[dict[str, object], ...] = ()
    if sources:
        projected: tuple[dict[str, object], ...] | None = _read_task_projection(
            env, project_id=saved.project_id, task_ids=sources, fields=_FIELDS, allowed_fields=frozenset(_FIELDS),
        )
        if projected is None or {row.get("id") for row in projected} != set(sources):
            return False
        rows = projected
        if any(not all(field in row for field in _FIELDS) for row in rows):
            return False
    users: tuple[int, ...] = snapshot.source_assignee_ids
    if users:
        try:
            model = env["res.users"]
            if "name" not in model.fields_get(allfields=("name",), attributes=("type",)):
                return False
            visible: list[dict[str, object]] = model.search_read(
                [("id", "in", list(users))], fields=["id", "name"], load=None,
            )
            if {row.get("id") for row in visible if "name" in row} != set(users):
                return False
        except (AccessError, MissingError):
            return False
    if snapshot.source_activity:
        if saved.project_timezone is None:
            return False
        try:
            zone: tzinfo = project_zone(saved.project_timezone)
        except (ValueError, ZoneInfoNotFoundError):
            return False
        # A project-wide cap must not be reapplied only to the tasks with
        # evidence, or a previously capped event could change an unchanged snapshot.
        evidence_tasks: set[int] = {task for task, _ in snapshot.source_activity}
        activity_tasks: tuple[int, ...] = tuple(
            row["id"] for row in rows if type(row["id"]) is int and (
                row["id"] in evidence_tasks or (row["active"] is True and row["is_closed"] is False)
            )
        )
        current: dict[int, Activity] = read_summary_activity(
            env, saved.project_id, activity_tasks,
            checked_at=saved.checked_at, project_timezone=zone,
        )
        if any(task not in current or current[task][2] != proof for task, proof in snapshot.source_activity):
            return False
    return True
