"""Check the authorization and read-only storage used by the summary routes."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest

from adapters import odoo_summary_access as access
from adapters import odoo_summary_source as source
from adapters._summary_codec import decode_summary, encode_summary
from adapters.sqlite_state_store import SQLiteStateStore
from application.operation_store import StateStoreError
from application.risk_summary import ProjectRiskSummary, SummaryReadError, SummaryStatus, SummaryTask, build_project_risk_summary
from application.summary_store import SavedSummary

_NOW: datetime = datetime(2026, 11, 27, tzinfo=UTC)
_RULES: tuple[str, ...] = ("RR-01", "RR-02", "RR-03", "RR-04")
_EMPTY: ProjectRiskSummary = ProjectRiskSummary(SummaryStatus.EMPTY, (), _RULES, (), ())


def test_saved_result_cannot_outlive_access_to_a_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assert reauthorization of non-row sources and fields; return None on success."""
    monkeypatch.setitem(sys.modules, "odoo.exceptions", SimpleNamespace(AccessError=ValueError, MissingError=KeyError))
    env: Mock = Mock(uid=7)
    project: Mock = Mock(return_value=True)
    task: dict[str, object] = dict.fromkeys(access._FIELDS, False)
    task["id"] = 12
    projection: Mock = Mock(return_value=(task,))
    monkeypatch.setattr(access, "readable_projects", project)
    monkeypatch.setattr(access, "_read_task_projection", projection)
    saved: SavedSummary = SavedSummary("result", "run", 3, 7, _NOW, replace(_EMPTY, source_task_ids=(12,)))

    assert access.can_read_summary(env, saved)
    assert projection.call_args.kwargs["task_ids"] == (12,)
    del task["date_deadline"]
    assert not access.can_read_summary(env, saved)
    projection.return_value = ()
    assert not access.can_read_summary(env, saved)
    project.return_value = False
    assert not access.can_read_summary(env, replace(saved, summary=_EMPTY))
    project.reset_mock()
    assert not access.can_read_summary(env, replace(saved, summary=replace(_EMPTY, source_task_ids=None)))
    assert not access.can_read_summary(env, replace(saved, recipient_id=8))
    project.assert_not_called()


def test_latest_summary_never_falls_back_or_crosses_scope(tmp_path: Path) -> None:
    """Select and authorize only the newest in-scope record; return None on success."""
    path: Path = tmp_path / "state.sqlite3"
    store: SQLiteStateStore = SQLiteStateStore(path)
    old: SavedSummary = store.save_summary("old", project_id=3, recipient_id=7, checked_at=_NOW, summary=_EMPTY)
    new: SavedSummary = store.save_summary("new", project_id=3, recipient_id=7, checked_at=_NOW + timedelta(days=1), summary=_EMPTY)
    store.save_summary("other", project_id=3, recipient_id=8, checked_at=_NOW + timedelta(days=2), summary=_EMPTY)
    reader: SQLiteStateStore = SQLiteStateStore(path, read_only=True)
    check: Mock = Mock(return_value=False)

    assert reader.get_latest_summary(project_id=3, recipient_id=7, authorize=check) is None
    check.assert_called_once_with(new)
    assert reader.get_summary(old.result_id, project_id=3, recipient_id=7, authorize=lambda _: True) == old
    with pytest.raises(StateStoreError):
        reader.accept("op", owner_id=7, project_id=3, recipient_id=7)


def test_read_only_store_does_not_create_missing_file(tmp_path: Path) -> None:
    """Assert an absent file stays absent after a failed read; return None on success."""
    path: Path = tmp_path / "missing.sqlite3"
    reader: SQLiteStateStore = SQLiteStateStore(path, read_only=True)
    with pytest.raises(StateStoreError):
        reader.get_operation("op", owner_id=7, project_id=3)
    assert not path.exists()


def test_generation_keeps_unknown_assignments_distinct_from_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assert a filtered relation is not treated as empty; return None on success."""
    monkeypatch.setitem(sys.modules, "odoo.exceptions", SimpleNamespace(AccessError=ValueError, MissingError=KeyError))
    monkeypatch.setattr(source, "readable_projects", Mock(return_value=True))
    rows: tuple[dict[str, object], ...] = tuple(
        {"id": task_id, "name": "Demo", "active": True, "state": "01_in_progress", "is_closed": False,
         "date_deadline": "2026-11-25 17:00:00", "user_ids": []}
        for task_id in (12, 13)
    )
    projection: Mock = Mock(return_value=rows)
    monkeypatch.setattr(source, "_read_task_projection", projection)
    search: Mock = Mock(return_value=SimpleNamespace(ids=[12]))
    env: dict[str, SimpleNamespace] = {"project.task": SimpleNamespace(search=search)}

    snapshots: tuple[SummaryTask, ...] = source.read_summary_tasks(env, 3)
    search.assert_called_once_with([("project_id", "=", 3), ("id", "in", [12, 13]), ("user_ids", "=", False)])
    assert snapshots[0].assignees == () and snapshots[1].assignees is None
    assert snapshots[0].snapshot.deadline == datetime(2026, 11, 25, 17, tzinfo=UTC)
    summary: ProjectRiskSummary = build_project_risk_summary(lambda: snapshots, checked_at=_NOW, project_timezone=UTC)
    assert summary.status is SummaryStatus.PARTIAL
    assert summary.source_task_ids == (12, 13)
    assert [[reason.rule_id for reason in row.reasons] for row in summary.rows] == [["RR-01", "RR-03"], ["RR-01"]]


def test_generation_denies_project_before_task_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assert a denied project never reaches the task projection; return None on success."""
    monkeypatch.setitem(sys.modules, "odoo.exceptions", SimpleNamespace(AccessError=ValueError, MissingError=KeyError))
    monkeypatch.setattr(source, "readable_projects", Mock(return_value=False))
    projection: Mock = Mock()
    monkeypatch.setattr(source, "_read_task_projection", projection)
    with pytest.raises(SummaryReadError):
        source.read_summary_tasks(Mock(), 3)
    projection.assert_not_called()


def test_native_activity_affects_coverage_and_rechecks_non_row_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Use native events and suppress a saved snapshot after evidence loss."""
    monkeypatch.setitem(sys.modules, "odoo.exceptions", SimpleNamespace(AccessError=PermissionError, MissingError=KeyError))
    monkeypatch.setattr(source, "readable_projects", Mock(return_value=True))
    monkeypatch.setattr(access, "readable_projects", Mock(return_value=True))
    task: dict[str, object] = {
        "id": 12, "name": "Demo", "active": True, "state": "01_in_progress", "is_closed": False,
        "date_deadline": "2026-11-29 17:00:00", "user_ids": [8],
    }
    monkeypatch.setattr(source, "_read_task_projection", Mock(return_value=(task,)))
    monkeypatch.setattr(access, "_read_task_projection", Mock(return_value=(task,)))

    def model(*rows: dict[str, object]) -> Mock:
        """Return a readable model stub with these rows; model() has no records."""
        result: Mock = Mock()
        result.fields_get.side_effect = lambda *, allfields, attributes: dict.fromkeys(allfields)
        result.search_read.return_value = list(rows)
        return result

    messages: Mock = model({"id": 3, "res_id": 12, "date": "2026-11-26 20:00:00"})
    tracking: Mock = model()
    tracking.sudo.return_value = tracking
    tracking.search_read.side_effect = lambda domain, **_: (
        [{"mail_message_id": 3, "old_value_char": "In Progress", "new_value_char": "Changes Requested"}]
        if domain[-1][-1] == "state" else []
    )
    lines: Mock = model({"id": 41, "task_id": 12, "create_date": "2026-11-26 19:00:00", "date": "2026-10-01"})
    models: dict[str, Mock] = {"project.task": model(), "res.users": model({"id": 8, "name": "User"}),
                              "mail.message": messages, "mail.tracking.value": tracking, "account.analytic.line": lines}
    env: MagicMock = MagicMock(uid=7, registry=SimpleNamespace(models=models))
    env.__getitem__.side_effect = models.__getitem__
    zone: ZoneInfo = ZoneInfo("Europe/Moscow")

    def build() -> ProjectRiskSummary:
        """Calculate one fixture summary using its fixed clock; build() returns the snapshot."""
        return build_project_risk_summary(
            lambda: source.read_summary_tasks(env, 3, checked_at=_NOW, project_timezone=zone),
            checked_at=_NOW, project_timezone=zone,
        )

    summary: ProjectRiskSummary = build()
    assert summary.status is SummaryStatus.EMPTY and summary.checked_rules == _RULES
    assert len(summary.source_activity) == 1 and summary.source_activity[0][0] == 12
    assert ("date", ">=", datetime(2026, 11, 20, 21)) in messages.search_read.call_args.args[0]
    assert ("create_date", "<=", _NOW.replace(tzinfo=None)) in lines.search_read.call_args.args[0]
    assert "date" not in lines.search_read.call_args.kwargs["fields"]
    assert ("mail_message_id", "in", [3]) in tracking.search_read.call_args.args[0]
    assert json.loads(encode_summary(summary))["version"] == 2
    store: SQLiteStateStore = SQLiteStateStore(tmp_path / "state.sqlite3")
    saved: SavedSummary = store.save_summary("run", project_id=3, recipient_id=7, checked_at=_NOW,
                                            project_timezone=zone.key, summary=summary)
    assert store.get_summary(saved.result_id, project_id=3, recipient_id=7,
                             authorize=lambda snapshot: access.can_read_summary(env, snapshot)) == saved

    messages.search_read.return_value = []
    assert not access.can_read_summary(env, saved)
    assert build().unchecked_rules == ("RR-02",)  # Timesheet is activity, not movement.
    lines.search_read.side_effect = PermissionError
    partial: ProjectRiskSummary = build()
    assert partial.unchecked_rules == ("RR-02", "RR-04")
    assert partial.source_activity == ()
    assert json.loads(encode_summary(partial))["version"] == 1


def test_activity_reauthorization_replays_the_project_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the original open task domain on replay, including tasks without proof."""
    monkeypatch.setitem(sys.modules, "odoo.exceptions", SimpleNamespace(AccessError=PermissionError, MissingError=KeyError))
    monkeypatch.setattr(access, "readable_projects", Mock(return_value=True))
    fields: dict[str, object] = dict.fromkeys(access._FIELDS, False)
    rows: tuple[dict[str, object], ...] = (
        {**fields, "id": 12, "active": True}, {**fields, "id": 13, "active": True},
        {**fields, "id": 14, "active": True, "is_closed": True},
    )
    monkeypatch.setattr(access, "_read_task_projection", Mock(return_value=rows))
    proof: str = "a" * 64
    replay: Mock = Mock(return_value={12: (None, None, proof)})
    monkeypatch.setattr(access, "read_summary_activity", replay)
    snapshot: ProjectRiskSummary = replace(_EMPTY, source_task_ids=(12, 13, 14), source_activity=((12, proof),))
    saved: SavedSummary = SavedSummary("result", "run", 3, 7, _NOW, snapshot, "UTC")
    env: Mock = Mock(uid=7)

    assert access.can_read_summary(env, saved)
    assert replay.call_args.args == (env, 3, (12, 13))
    assert replay.call_args.kwargs["checked_at"] == _NOW
    assert not access.can_read_summary(env, replace(saved, project_timezone=None))


@pytest.mark.parametrize("items", [[], [[9, "a" * 64]], [[12, "bad"]], [[12, "a" * 64]] * 2])
def test_codec_rejects_malformed_activity_provenance(items: list) -> None:
    """Reject unverifiable payloads; a missing proof cannot become legacy data."""
    doc: dict = json.loads(encode_summary(replace(_EMPTY, source_task_ids=(12,))))
    doc.update(version=2, source_activity=items)
    with pytest.raises(StateStoreError):
        decode_summary(json.dumps(doc))
