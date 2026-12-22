"""Deliver a scheduled summary to the recipient's Odoo Inbox once."""

from html import escape
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from ._core import Operation, OperationState, StateStoreError, risk_summary, summary_store
from .odoo_action_receipt import write_with_receipt
from .odoo_background import _recipient_environment
from .odoo_summary_access import can_read_summary
from .sqlite_state_store import SQLiteStateStore

if __package__ and "." in __package__:
    from ..application.background_operations import ExecutionDenied
else:
    from application.background_operations import ExecutionDenied

if TYPE_CHECKING:
    from odoo.addons.mail.models.mail_message import MailMessage
    from odoo.addons.mail.models.mail_thread import MailThread
    from odoo.api import Environment

_LOGGER: logging.Logger = logging.getLogger(__name__)


class InboxUnavailable(Exception):
    """Signal that no private Inbox entry can be created; e.g. raise InboxUnavailable()."""


class InboxDeliveryFailed(StateStoreError):
    """Report a failed Inbox write eligible for one broker retry."""


def _notification_body(saved: summary_store.SavedSummary) -> str:
    """Render an authorized status and links to the saved result and its first risks.

    Example: _notification_body(saved) returns safe HTML for the Inbox.
    """
    menu: str = "/taskmaster/risk-summary"
    result_query: str = urlencode({"result_id": saved.result_id})
    summary_url: str = f"{menu}?{result_query}&{urlencode({'project_id': saved.project_id})}"
    status: str = saved.summary.user_message or "Обнаружены риски"
    body: str = f'<p>{escape(status)}. <a href="{escape(summary_url)}">Открыть утреннюю сводку</a></p>'
    if not saved.summary.rows:
        return body
    links: list[str] = []
    for index, row in enumerate(saved.summary.rows[:7], start=1):
        task_url: str = f"{menu}/{saved.project_id}/tasks/{row.task_id}?{result_query}"
        links.append(f'<li><a href="{escape(task_url)}">Риск {index}</a></li>')
    return body + "<ul>" + "".join(links) + "</ul>"


def _post_inbox(env: "Environment", saved: summary_store.SavedSummary) -> str:
    """Post to one verified Inbox or abort the transaction without sending mail.

    Example: _post_inbox(recipient, saved) returns a message ID as a string.
    """
    if env.user.notification_type != "inbox":
        raise InboxUnavailable()
    partner_id: int = env.user.partner_id.id
    # Inbox ACLs use the partner, not the user. A second account must not
    # inherit access to a notification authorized for this user alone.
    partner_users: list[int] = env["res.users"].sudo().with_context(active_test=False).search([
        ("partner_id", "=", partner_id),
    ]).ids
    if partner_users != [env.uid]:
        raise InboxUnavailable()
    thread: MailThread = env["mail.thread"]
    message: MailMessage = thread._message_create([{
        "subject": "Утренняя сводка рисков",
        "body": _notification_body(saved),
        "author_id": env.ref("base.partner_root").id,
        "partner_ids": [partner_id],
        "message_type": "user_notification",
        "subtype_id": env.ref("mail.mt_note").id,
        "is_internal": True,
    }])
    # message_notify also invokes email and Web Push. Call only the Odoo
    # Inbox path, which persists the item and refreshes the UI after commit.
    thread._notify_thread_by_inbox(message, [
        {"id": partner_id, "uid": env.uid, "notif": "inbox"},
    ])
    return str(message.id)


class OdooSummaryDelivery:
    """Deliver an already-calculated scheduled operation from trusted storage.

    Example: OdooSummaryDelivery(store, env, 'pilot')('run-1') handles a broker ID.
    """

    def __init__(self, store: SQLiteStateStore, env: "Environment", expected_db: str) -> None:
        """Bind the worker's store and Odoo environment to one database."""
        self._store: SQLiteStateStore = store
        self._env: Environment = env
        self._expected_db: str = expected_db

    def __call__(self, operation_id: str) -> None:
        """Deliver one successful scheduled result; return None for an acknowledged outcome.

        Denials and Inbox misconfiguration leave no receipt. Unexpected failures
        raise InboxDeliveryFailed so the consumer can retry a first delivery.
        Example: deliver('run-1') handles both the first delivery and redelivery.
        """
        operation: Operation | None = self._store.get_background_operation(operation_id)
        if (operation is None or not operation.scheduled or operation.state is not OperationState.SUCCEEDED
                or operation.result_id is None or operation.owner_id != operation.recipient_id):
            return
        try:
            with _recipient_environment(
                self._env, self._expected_db, operation.recipient_id, operation.company_ids,
            ) as recipient:
                if not recipient.user.has_group("project.group_project_manager"):
                    raise ExecutionDenied()
                saved: summary_store.SavedSummary | None = self._store.get_summary(
                    operation.result_id, project_id=operation.project_id, recipient_id=operation.recipient_id,
                    authorize=lambda candidate: candidate.run_id == operation.operation_id
                    and can_read_summary(recipient, candidate),
                )
                if saved is None or saved.summary.status is risk_summary.SummaryStatus.FAILED:
                    raise ExecutionDenied()
                # The settings are admin-only. Check only the current approval
                # after the recipient has passed the normal read checks.
                approved: int = recipient["project.project"].sudo().search_count([
                    ("id", "=", operation.project_id),
                    ("active", "=", True),
                    ("is_template", "=", False),
                    ("taskmaster_morning_enabled", "=", True),
                    ("taskmaster_morning_recipient_id", "=", operation.recipient_id),
                ])
                if not approved:
                    raise ExecutionDenied()
                key: str = f"summary-inbox:{operation.recipient_id}:{operation.operation_id}"
                try:
                    write_with_receipt(recipient, key, lambda: _post_inbox(recipient, saved))
                    recipient.cr.commit()
                except InboxUnavailable:
                    raise
                except Exception:
                    # Preserve a mail-path AccessError as a write failure; the
                    # recipient context otherwise treats it as an ACL denial.
                    raise InboxDeliveryFailed() from None
        except ExecutionDenied:
            _LOGGER.warning("Scheduled summary Inbox delivery denied: operation_id=%s", operation_id)
        except InboxUnavailable:
            _LOGGER.warning("Scheduled summary Inbox delivery unavailable: operation_id=%s", operation_id)
        except Exception:
            _LOGGER.warning("Scheduled summary Inbox delivery failed: operation_id=%s", operation_id)
            raise InboxDeliveryFailed() from None
