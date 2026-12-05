"""Verify the server-side assignee prerequisite without publishing anything."""

import sys
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from adapters import odoo_draft_recipient as gate
from application.task_read_tools import ReadStatus, TaskAssignee


@pytest.mark.parametrize(("assigned", "visible", "expected"), [
    (True, True, True), (True, False, False), (False, True, False),
])
def test_selected_assignee_requires_assignment_and_own_access(
    monkeypatch: pytest.MonkeyPatch, assigned: bool, visible: bool, expected: bool,
) -> None:
    """Require both checks and do not use a foreign user's view for an unassigned selection."""
    exceptions: ModuleType = ModuleType("odoo.exceptions")
    exceptions.AccessError = PermissionError
    exceptions.MissingError = LookupError
    monkeypatch.setitem(sys.modules, "odoo.exceptions", exceptions)
    env: SimpleNamespace = SimpleNamespace(su=False, uid=5, cr=SimpleNamespace(dbname="synthetic"),
                                           companies=SimpleNamespace(ids=[3, 1]))
    manager: SimpleNamespace = SimpleNamespace(user=SimpleNamespace(has_group=Mock(return_value=True)))
    recipient: object = object()
    fresh: Mock = Mock(return_value=nullcontext(manager))
    monkeypatch.setattr(gate, "_recipient_environment", fresh)
    assignee_environment: Mock = Mock(return_value=nullcontext(recipient))
    monkeypatch.setattr(gate, "_assignee_environment", assignee_environment)
    manager_source: Mock = Mock()
    manager_source.card.return_value = ReadStatus.AVAILABLE, SimpleNamespace(
        assignees=(TaskAssignee(7 if assigned else 8, None),),
    )
    recipient_source: Mock = Mock()
    recipient_source.card.return_value = (
        (ReadStatus.AVAILABLE, object()) if visible else (ReadStatus.UNAVAILABLE, None)
    )
    source: Mock = Mock(side_effect=[manager_source, recipient_source])
    monkeypatch.setattr(gate, "OdooTaskSource", source)
    assert gate.can_address_assignee(env, project_id=4, task_id=9, recipient_id=7) is expected
    assert [call.args[1:] for call in fresh.call_args_list] == [("synthetic", 5, (3, 1))]
    assert assignee_environment.call_count == int(assigned)


@pytest.fixture
def recipient_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, SimpleNamespace, dict[int, object]]:
    """Prepare isolated Odoo doubles; recipient_setup supplies env, card and per-user results."""
    exceptions: ModuleType = ModuleType("odoo.exceptions")
    exceptions.AccessError = PermissionError
    exceptions.MissingError = LookupError
    monkeypatch.setitem(sys.modules, "odoo.exceptions", exceptions)
    env: SimpleNamespace = SimpleNamespace(
        su=False, uid=5, cr=SimpleNamespace(dbname="synthetic"), companies=SimpleNamespace(ids=[3, 1]),
    )
    manager: SimpleNamespace = SimpleNamespace(uid=5, user=SimpleNamespace(has_group=Mock(return_value=True)))
    card: SimpleNamespace = SimpleNamespace(assignees=None, assignees_complete=False)
    results: dict[int, object] = {}

    def environment(_env: object, _db: str, user_id: int, _companies: tuple[int, ...]) -> object:
        if user_id == 5:
            return nullcontext(manager)
        result: object = results.get(user_id, ReadStatus.AVAILABLE)
        if isinstance(result, Exception):
            raise result
        return nullcontext(SimpleNamespace(uid=user_id))

    def source(actor: SimpleNamespace, **_kwargs: object) -> object:
        if actor.uid == 5:
            return SimpleNamespace(card=lambda: (ReadStatus.AVAILABLE, card))
        status: object = results.get(actor.uid, ReadStatus.AVAILABLE)
        return SimpleNamespace(card=lambda: (status, object() if status is ReadStatus.AVAILABLE else None))

    monkeypatch.setattr(gate, "_recipient_environment", environment)
    monkeypatch.setattr(gate, "_assignee_environment", environment)
    monkeypatch.setattr(gate, "OdooTaskSource", source)
    return env, card, results


def test_assignee_company_scope_is_intersection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the manager's company order but never request a company denied to the recipient."""
    class Recipient:
        """Supply a minimal callable Odoo environment; Recipient() has companies 1 and 4."""

        companies: SimpleNamespace = SimpleNamespace(ids=[1, 4])
        context: dict[str, object] = {}

        def __call__(self, *, context: dict[str, object]) -> SimpleNamespace:
            return SimpleNamespace(companies=SimpleNamespace(ids=context["allowed_company_ids"]), context=context)

    monkeypatch.setattr(gate, "_recipient_environment", lambda *_args: nullcontext(Recipient()))
    with gate._assignee_environment(object(), "synthetic", 7, (3, 1)) as scoped:
        assert scoped.companies.ids == [1]
    with pytest.raises(gate.ExecutionDenied):
        with gate._assignee_environment(object(), "synthetic", 7, (3, 2)):
            pass


def test_recipient_list_unknown_and_confirmed_empty(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]],
) -> None:
    """Distinguish unavailable assignments from a proven empty list."""
    env, card, _ = recipient_setup
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.UNAVAILABLE, None, False)
    card.assignees, card.assignees_complete = (), True
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.AVAILABLE, (), True)


def test_recipient_list_filters_each_assignee(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]],
) -> None:
    """Return only assigned users whose own contexts can read the selected task."""
    env, card, results = recipient_setup
    card.assignees = (TaskAssignee(7, "One"), TaskAssignee(8, "Two"), TaskAssignee(9, "Three"))
    results[8] = ReadStatus.UNAVAILABLE
    results[9] = gate.ExecutionDenied()
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (
        ReadStatus.AVAILABLE, (TaskAssignee(7, "One"),), False,
    )
    results[7] = ReadStatus.UNAVAILABLE
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.AVAILABLE, (), False)


def test_recipient_list_failure_does_not_return_partial_results(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]],
) -> None:
    """Suppress previously checked candidates when another access check fails."""
    env, card, results = recipient_setup
    card.assignees = (TaskAssignee(7, None), TaskAssignee(8, None))
    results[8] = ReadStatus.FAILED
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.FAILED, None, False)
    results[8] = RuntimeError("sensitive")
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.FAILED, None, False)


def test_selection_rechecks_assignment_and_access(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]],
) -> None:
    """Reject an earlier candidate after assignment or recipient access changes."""
    env, card, results = recipient_setup
    card.assignees = (TaskAssignee(7, None),)
    assert gate.list_draft_recipients(env, project_id=4, task_id=9)[1] == (TaskAssignee(7, None),)
    results[7] = ReadStatus.UNAVAILABLE
    assert not gate.can_address_assignee(env, project_id=4, task_id=9, recipient_id=7)
    results[7] = ReadStatus.AVAILABLE
    card.assignees = ()
    assert not gate.can_address_assignee(env, project_id=4, task_id=9, recipient_id=7)


def test_recipient_list_rejects_elevated_or_unauthorized_manager(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Suppress candidates for elevated contexts and users without the manager role."""
    env, card, _ = recipient_setup
    card.assignees = (TaskAssignee(7, None),)
    env.su = True
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.UNAVAILABLE, None, False)
    env.su = False
    manager: SimpleNamespace = SimpleNamespace(user=SimpleNamespace(has_group=lambda _group: False))
    monkeypatch.setattr(gate, "_recipient_environment", lambda *_args: nullcontext(manager))
    assert gate.list_draft_recipients(env, project_id=4, task_id=9) == (ReadStatus.UNAVAILABLE, None, False)


@pytest.mark.parametrize(("project_id", "task_id"), [(0, 9), (4, -1), (True, 9)])
def test_recipient_list_rejects_invalid_scope(
    recipient_setup: tuple[SimpleNamespace, SimpleNamespace, dict[int, object]], project_id: int, task_id: int,
) -> None:
    """Reject invalid IDs before any access check."""
    env, _, _ = recipient_setup
    assert gate.list_draft_recipients(env, project_id=project_id, task_id=task_id) == (
        ReadStatus.UNAVAILABLE, None, False,
    )
