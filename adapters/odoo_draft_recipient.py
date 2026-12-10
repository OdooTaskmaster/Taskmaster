"""Check a selected draft recipient independently of model output."""

from datetime import UTC
from typing import TYPE_CHECKING

from .odoo_background import _recipient_environment
from .odoo_task_tools import OdooTaskSource

if __package__ and "." in __package__:
    from ..application.background_operations import ExecutionDenied  # noqa: TID252
    from ..application.task_read_tools import ReadStatus, TaskAssignee  # noqa: TID252
else:
    from application.background_operations import ExecutionDenied
    from application.task_read_tools import ReadStatus, TaskAssignee

if TYPE_CHECKING:
    from odoo.api import Environment


def list_draft_recipients(
    env: "Environment", *, project_id: int, task_id: int,
) -> tuple[ReadStatus, tuple[TaskAssignee, ...] | None, bool]:
    """Return visible assigned users with their own task access, or no result on failure.

    Accept the manager's environment and server-selected project and task IDs.
    The last value indicates proven assignment completeness, not just successful
    filtering. Odoo's card cannot currently prove it. A missing assignment field
    returns unavailable rather than a confirmed empty list.
    Example: list_draft_recipients(env, project_id=4, task_id=9).
    This read does not authorize a later selection or publication.
    """
    from odoo.exceptions import AccessError, MissingError  # noqa: PLC0415

    if env.su or any(type(value) is not int or value <= 0 for value in (project_id, task_id)):
        return ReadStatus.UNAVAILABLE, None, False
    try:
        database: str = env.cr.dbname
        companies: tuple[int, ...] = tuple(env.companies.ids)
        if not companies:
            return ReadStatus.UNAVAILABLE, None, False
        with _recipient_environment(env, database, env.uid, companies) as manager:
            if not manager.user.has_group("project.group_project_manager"):
                return ReadStatus.UNAVAILABLE, None, False
            status, card = OdooTaskSource(manager, project_id=project_id, task_id=task_id, timezone=UTC).card()
            if status is not ReadStatus.AVAILABLE or card is None:
                return status if status is not ReadStatus.AVAILABLE else ReadStatus.FAILED, None, False
            if card.assignees is None:
                return ReadStatus.UNAVAILABLE, None, False
            candidates: list[TaskAssignee] = []
            for assignee in card.assignees:
                try:
                    with _recipient_environment(env, database, assignee.user_id) as recipient:
                        recipient_status, visible = OdooTaskSource(
                            recipient, project_id=project_id, task_id=task_id, timezone=UTC,
                        ).card()
                        if recipient_status is ReadStatus.FAILED:
                            return ReadStatus.FAILED, None, False
                        if recipient_status is ReadStatus.AVAILABLE and visible is not None:
                            candidates.append(assignee)
                        elif recipient_status is ReadStatus.AVAILABLE:
                            return ReadStatus.FAILED, None, False
                except (AccessError, MissingError, ExecutionDenied):
                    continue
            return ReadStatus.AVAILABLE, tuple(candidates), card.assignees_complete
    except (AccessError, MissingError, ExecutionDenied):
        return ReadStatus.UNAVAILABLE, None, False
    except Exception:  # noqa: BLE001
        return ReadStatus.FAILED, None, False


def can_address_assignee(env: "Environment", *, project_id: int, task_id: int, recipient_id: int) -> bool:
    """Check the manager's selected assignee, not the audience of a future comment.

    Use fresh non-elevated views. The manager uses their selected companies;
    the assignee uses their own allowed companies.
    Example: can_address_assignee(env, project_id=4, task_id=9, recipient_id=7)
    returns False if the assignment or either actor's access is unavailable.
    This is a prerequisite, not a policy for choosing recipients or publishing.
    """
    return check_draft_recipient(env, project_id=project_id, task_id=task_id, recipient_id=recipient_id) is ReadStatus.AVAILABLE


def check_draft_recipient(env: "Environment", *, project_id: int, task_id: int, recipient_id: int) -> ReadStatus:
    """Recheck an assigned recipient and distinguish denied access from a failed read.

    Use the manager's environment and the IDs of the project, task and selected user.
    Example: check_draft_recipient(env, project_id=4, task_id=9, recipient_id=7).
    """
    from odoo.exceptions import AccessError, MissingError  # noqa: PLC0415

    if env.su or any(type(value) is not int or value <= 0 for value in (project_id, task_id, recipient_id)):
        return ReadStatus.UNAVAILABLE
    try:
        database: str = env.cr.dbname
        companies: tuple[int, ...] = tuple(env.companies.ids)
        if not companies:
            return ReadStatus.UNAVAILABLE
        with _recipient_environment(env, database, env.uid, companies) as manager:
            if not manager.user.has_group("project.group_project_manager"):
                return ReadStatus.UNAVAILABLE
            status, card = OdooTaskSource(manager, project_id=project_id, task_id=task_id, timezone=UTC).card()
            if status is not ReadStatus.AVAILABLE:
                return status
            if card is None:
                return ReadStatus.FAILED
            if not any(assignee.user_id == recipient_id for assignee in (card.assignees or ())):
                return ReadStatus.UNAVAILABLE
        with _recipient_environment(env, database, recipient_id) as recipient:
            status, visible = OdooTaskSource(recipient, project_id=project_id, task_id=task_id, timezone=UTC).card()
            if status is ReadStatus.AVAILABLE and visible is None:
                return ReadStatus.FAILED
            return status
    except (AccessError, MissingError, ExecutionDenied):
        return ReadStatus.UNAVAILABLE
    except Exception:  # noqa: BLE001
        return ReadStatus.FAILED
