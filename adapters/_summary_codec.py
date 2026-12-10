"""Encode typed summaries as versioned JSON, never executable serialized objects."""

from dataclasses import asdict
from datetime import date, datetime
import json
import re
from typing import Any

from ._core import StateStoreError, risk_summary as core


def _nonnegative(value: object) -> bool:
    """Check an integer metric, excluding bool; _nonnegative(0) returns True."""
    return type(value) is int and value >= 0


def _validate(summary: core.ProjectRiskSummary) -> None:
    """Reject inconsistent types, coverage, statuses or metrics in a decoded result.

    Example: _validate(result) returns None for a well-formed summary.
    """
    rules: tuple[str, ...] = ("RR-01", "RR-02", "RR-03", "RR-04")
    checked: tuple[str, ...] = summary.checked_rules
    unchecked: tuple[str, ...] = summary.unchecked_rules
    if (not isinstance(summary.status, core.SummaryStatus)
            or checked != tuple(rule for rule in rules if rule in checked)
            or unchecked != tuple(rule for rule in rules if rule in unchecked)
            or set(checked) & set(unchecked) or set(checked) | set(unchecked) != set(rules)):
        raise StateStoreError()
    if (summary.status is core.SummaryStatus.COMPLETE and (not summary.rows or unchecked)
            or summary.status is core.SummaryStatus.EMPTY and (summary.rows or unchecked)
            or summary.status is core.SummaryStatus.PARTIAL and not unchecked
            or summary.status is core.SummaryStatus.FAILED and (summary.rows or checked)):
        raise StateStoreError()
    sources: tuple[int, ...] | None = summary.source_task_ids
    users: tuple[int, ...] = summary.source_assignee_ids
    for ids in (() if sources is None else sources, users):
        if any(type(item) is not int or item <= 0 for item in ids) or len(set(ids)) != len(ids):
            raise StateStoreError()
    if sources is None and users:
        raise StateStoreError()
    source_ids: set[int] = set(sources or ())
    activity: tuple[tuple[int, str], ...] = summary.source_activity
    activity_ids: set[int] = set()
    for task_id, proof in activity:
        if (type(task_id) is not int or task_id not in source_ids or task_id in activity_ids
                or not isinstance(proof, str) or re.fullmatch(r"[0-9a-f]{64}", proof) is None):
            raise StateStoreError()
        activity_ids.add(task_id)
    seen: set[int] = set()
    for row in summary.rows:
        if (type(row.task_id) is not int or row.task_id <= 0 or row.task_id in seen
                or row.name is not None and not isinstance(row.name, str)
                or type(row.deadline_known) is not bool
                or not row.deadline_known and row.deadline is not None
                or row.task_url not in (f"/odoo/project.task/{row.task_id}", f"/odoo/tasks/{row.task_id}")
                or sources is not None and row.task_id not in sources):
            raise StateStoreError()
        seen.add(row.task_id)
        if row.assignees is not None:
            ids: set[int] = set()
            for assignee in row.assignees:
                if (type(assignee.user_id) is not int or assignee.user_id <= 0 or assignee.user_id in ids
                        or assignee.name is not None and not isinstance(assignee.name, str)
                        or sources is not None and assignee.user_id not in users):
                    raise StateStoreError()
                ids.add(assignee.user_id)
        if row.deadline is not None and not isinstance(row.deadline, date):
            raise StateStoreError()
        if isinstance(row.deadline, datetime) and row.deadline.utcoffset() is None:
            raise StateStoreError()
        if (row.deadline is None) != (row.deviation is None):
            raise StateStoreError()
        if row.deviation is not None and (type(row.deviation.overdue) is not bool or not _nonnegative(row.deviation.days)):
            raise StateStoreError()
        reason_ids: tuple[str, ...] = tuple(reason.rule_id for reason in row.reasons)
        if not reason_ids or reason_ids != tuple(rule for rule in rules if rule in reason_ids):
            raise StateStoreError()
        for reason in row.reasons:
            if reason.status is not core.RiskStatus.TRIGGERED:
                raise StateStoreError()
            if sources is not None and reason.rule_id in ("RR-02", "RR-04"):
                raise StateStoreError()
            if isinstance(reason, core.DeadlineRiskResult):
                if (not _nonnegative(reason.overdue_days) or row.deviation is None
                        or not row.deviation.overdue or row.deviation.days != reason.overdue_days):
                    raise StateStoreError()
            elif isinstance(reason, core.StalledDeadlineRiskResult):
                if (not _nonnegative(reason.days_until_deadline) or reason.days_until_deadline > 3
                        or not _nonnegative(reason.days_without_movement) or reason.days_without_movement < 2
                        or row.deviation is None or row.deviation.overdue
                        or row.deviation.days != reason.days_until_deadline):
                    raise StateStoreError()
            elif isinstance(reason, core.AssigneeRiskResult):
                if row.assignees != ():
                    raise StateStoreError()
            elif isinstance(reason, core.InactivityRiskResult):
                if not _nonnegative(reason.days_without_activity) or reason.days_without_activity < 7:
                    raise StateStoreError()
            else:
                raise StateStoreError()


def encode_summary(summary: core.ProjectRiskSummary) -> str:
    """Return JSON preserving date precision, rule types and display fields.

    Example: encode_summary(result) returns a version-1 JSON string without activity evidence.
    """
    _validate(summary)
    rows: list[dict[str, Any]] = []
    for row in summary.rows:
        value: dict[str, Any] = asdict(row)
        value["deadline"] = (
            None if row.deadline is None else {
                "kind": "datetime" if isinstance(row.deadline, datetime) else "date",
                "value": row.deadline.isoformat(),
            }
        )
        value["reasons"] = [{"rule_id": reason.rule_id, **asdict(reason)} for reason in row.reasons]
        rows.append(value)
    document: dict[str, Any] = {
        "version": 1, "status": summary.status.value, "rows": rows,
        "checked_rules": summary.checked_rules, "unchecked_rules": summary.unchecked_rules,
        "source_task_ids": summary.source_task_ids, "source_assignee_ids": summary.source_assignee_ids,
    }
    if summary.source_activity:
        # Older code must reject rather than accidentally skip authorization.
        document.update(version=2, source_activity=summary.source_activity)
    return json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def decode_summary(payload: str) -> core.ProjectRiskSummary:
    """Rebuild an immutable result or raise a fixed error for corrupt storage.

    Example: decode_summary(encode_summary(result)) returns an equal result.
    """
    try:
        data: dict[str, Any] = json.loads(payload)
        version: int = data["version"]
        if type(version) is not int or version not in (1, 2):
            raise ValueError
        activity: tuple[tuple[int, str], ...] = ()
        if version == 2:
            items: object = data["source_activity"]
            if not isinstance(items, list) or not items or any(not isinstance(item, list) or len(item) != 2 for item in items):
                raise ValueError
            activity = tuple((item[0], item[1]) for item in items)
        elif "source_activity" in data:
            raise ValueError
        rows: list[core.SummaryRow] = []
        factories: dict[str, type] = {
            "RR-01": core.DeadlineRiskResult, "RR-02": core.StalledDeadlineRiskResult,
            "RR-03": core.AssigneeRiskResult, "RR-04": core.InactivityRiskResult,
        }
        for row in data["rows"]:
            deadline: date | datetime | None = None
            if row["deadline"] is not None:
                kind: str = row["deadline"]["kind"]
                value: str = row["deadline"]["value"]
                if kind == "datetime":
                    deadline = datetime.fromisoformat(value)
                    if deadline.utcoffset() is None:
                        raise ValueError
                elif kind == "date":
                    deadline = date.fromisoformat(value)
                else:
                    raise ValueError
            assignees: tuple[core.SummaryAssignee, ...] | None = (
                None if row["assignees"] is None else tuple(core.SummaryAssignee(**item) for item in row["assignees"])
            )
            reasons: list[core.RiskReason] = []
            for reason in row["reasons"]:
                args: dict[str, Any] = {key: value for key, value in reason.items() if key != "rule_id"}
                args["status"] = core.RiskStatus(args["status"])
                if args["status"] is not core.RiskStatus.TRIGGERED:
                    raise ValueError
                reasons.append(factories[reason["rule_id"]](**args))
            if not reasons or type(row["task_id"]) is not int or row["task_id"] <= 0:
                raise ValueError
            if not row["deadline_known"] and deadline is not None:
                raise ValueError
            deviation: core.DeadlineDeviation | None = (
                None if row["deviation"] is None else core.DeadlineDeviation(**row["deviation"])
            )
            if deadline is None and deviation is not None:
                raise ValueError
            rows.append(core.SummaryRow(
                row["task_id"], row["name"], assignees, deadline, row["deadline_known"],
                deviation, row["task_url"], tuple(reasons),
            ))
        sources: list[int] | None = data.get("source_task_ids")
        summary: core.ProjectRiskSummary = core.ProjectRiskSummary(
            core.SummaryStatus(data["status"]), tuple(rows), tuple(data["checked_rules"]), tuple(data["unchecked_rules"]),
            None if sources is None else tuple(sources), tuple(data.get("source_assignee_ids", ())), activity,
        )
        _validate(summary)
        return summary
    except (ValueError, KeyError, TypeError, AttributeError):
        raise StateStoreError() from None
