"""Check the authorization, Inbox routing and retry boundary for morning delivery."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from adapters import odoo_summary_delivery as delivery
from adapters.sqlite_state_store import SQLiteStateStore
from application.operation_store import Operation, OperationState, StateStoreError
from application.risk_summary import ProjectRiskSummary, build_project_risk_summary
from application.summary_store import SavedSummary

_NOW: datetime = datetime(2026, 12, 22, 9, tzinfo=UTC)
type ScheduledResult = tuple[delivery.OdooSummaryDelivery, Mock, Operation]


@pytest.fixture
def scheduled_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScheduledResult:
    """Build a trusted successful job with a recipient environment double."""
    store: SQLiteStateStore = SQLiteStateStore(tmp_path / "state.sqlite3")
    store.accept_background("morning-1", owner_id=7, project_id=3, recipient_id=7, now=_NOW, scheduled=True)
    store.transition("morning-1", expected=OperationState.ACCEPTED, target=OperationState.RUNNING)
    saved: SavedSummary = store.save_summary(
        "morning-1", project_id=3, recipient_id=7, checked_at=_NOW,
        summary=build_project_risk_summary(tuple, checked_at=_NOW, project_timezone=UTC),
    )
    operation: Operation = store.transition(
        "morning-1", expected=OperationState.RUNNING, target=OperationState.SUCCEEDED, result_id=saved.result_id,
    )
    recipient: Mock = Mock()
    recipient.user.has_group.return_value = True
    monkeypatch.setattr(delivery, "_recipient_environment", lambda *_: nullcontext(recipient))
    return delivery.OdooSummaryDelivery(store, Mock(), "test"), recipient, operation


def test_do_not_send_manual_or_unauthorized_summary(
    scheduled_result: ScheduledResult, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual result and a revoked source never reach the receipt writer."""
    deliver, recipient, operation = scheduled_result
    writer: Mock = Mock()
    authorize: Mock = Mock(return_value=False)
    monkeypatch.setattr(delivery, "write_with_receipt", writer)
    monkeypatch.setattr(delivery, "can_read_summary", authorize)
    get_operation: Mock = Mock(side_effect=[replace(operation, scheduled=False), operation])
    monkeypatch.setattr(deliver._store, "get_background_operation", get_operation)

    deliver(operation.operation_id)
    authorize.assert_not_called()
    deliver(operation.operation_id)
    authorize.assert_called_once()
    writer.assert_not_called()
    recipient.cr.commit.assert_not_called()


def test_post_failure_leaves_calculation_succeeded_and_requests_retry(
    scheduled_result: ScheduledResult, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient write failure must escape the handler as a safe retry signal."""
    deliver, recipient, operation = scheduled_result
    writer: Mock = Mock(side_effect=[RuntimeError("private project data"), None])
    monkeypatch.setattr(delivery, "write_with_receipt", writer)
    monkeypatch.setattr(delivery, "can_read_summary", Mock(return_value=True))

    with pytest.raises(StateStoreError) as failure:
        deliver(operation.operation_id)
    assert "private" not in str(failure.value)
    recipient.cr.commit.assert_not_called()
    assert deliver._store.get_background_operation(operation.operation_id) == operation

    deliver(operation.operation_id)
    assert [call.args[1] for call in writer.call_args_list] == ["summary-inbox:7:morning-1"] * 2
    recipient.cr.commit.assert_called_once()


@pytest.mark.parametrize("preference, partner_users", [("email", [7]), ("inbox", [7, 9])])
def test_reject_email_and_shared_partners(preference: str, partner_users: list[int]) -> None:
    """Reject email preference and shared Inbox identity before writing a message."""
    env: Mock = _inbox_environment(preference, partner_users)
    with pytest.raises(delivery.InboxUnavailable):
        delivery._post_inbox(env, _empty_summary())
    env["mail.thread"]._message_create.assert_not_called()


def _empty_summary() -> SavedSummary:
    """Return an empty successful snapshot with an ID that requires URL encoding."""
    summary: ProjectRiskSummary = build_project_risk_summary(tuple, checked_at=_NOW, project_timezone=UTC)
    return SavedSummary("a<1", "morning-1", 3, 7, _NOW, summary)


def _inbox_environment(preference: str, partner_users: list[int]) -> Mock:
    """Return an environment double whose available mail route calls are observable."""
    thread: Mock = Mock()
    thread._message_create.return_value.id = 19
    users: Mock = Mock()
    users.sudo.return_value = users
    users.with_context.return_value = users
    users.search.return_value.ids = partner_users
    env: Mock = Mock()
    env.__getitem__ = Mock(side_effect={"mail.thread": thread, "res.users": users}.__getitem__)
    env.user.notification_type = preference
    env.user.partner_id.id = 8
    env.uid = 7
    return env


def test_post_is_inbox_only_and_contains_scoped_link() -> None:
    """Call the Inbox-only route with one recipient and no email or push dispatch."""
    env: Mock = _inbox_environment("inbox", [7])
    thread: Mock = env["mail.thread"]
    assert delivery._post_inbox(env, _empty_summary()) == "19"
    values: dict[str, str | list[int]] = thread._message_create.call_args.args[0][0]
    assert values["partner_ids"] == [8]
    assert isinstance(values["body"], str) and "result_id=a%3C1&amp;project_id=3" in values["body"]
    thread._notify_thread_by_inbox.assert_called_once_with(
        thread._message_create.return_value, [{"id": 8, "uid": 7, "notif": "inbox"}],
    )
    assert [call[0] for call in thread.mock_calls] == ["_message_create", "_notify_thread_by_inbox"]
