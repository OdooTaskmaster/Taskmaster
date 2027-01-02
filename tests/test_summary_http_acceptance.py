"""Check HTTP handlers with a real SQLite store and Odoo request/ORM doubles."""

from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

if TYPE_CHECKING:
    from adapters.sqlite_state_store import SQLiteStateStore
    from application.risk_summary import ProjectRiskSummary
    from application.summary_store import SavedSummary


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[ModuleType]:
    """Load the route with an Odoo double, returning the configured route module."""
    addon: ModuleType = ModuleType("_test_summary_route_addon")
    addon.__path__ = [str(Path(__file__).resolve().parents[1])]
    odoo: ModuleType = ModuleType("odoo")
    odoo.SUPERUSER_ID = 1
    http: ModuleType = ModuleType("odoo.http")
    http.Controller = object
    http.Response = object
    http.request = None
    http.route = lambda *_args, **_options: lambda method: method
    exceptions: ModuleType = ModuleType("odoo.exceptions")
    exceptions.AccessError = type("AccessError", (Exception,), {})
    exceptions.MissingError = type("MissingError", (Exception,), {})
    tools: ModuleType = ModuleType("odoo.tools")
    tools.config = {"data_dir": str(tmp_path)}
    for module in (addon, odoo, http, exceptions, tools):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    summary: ModuleType = import_module(f"{addon.__name__}.controllers.summary")
    env: MagicMock = MagicMock(
        cr=SimpleNamespace(dbname="qa"), uid=7, su=False, context={"allowed_company_ids": [3, 1]},
        user=SimpleNamespace(active=True, has_group=lambda group: group == "base.group_user",
                             _get_company_ids=lambda: [1, 3]),
    )
    request: SimpleNamespace = SimpleNamespace(
        env=env, cookies={}, session={},
        update_context=Mock(side_effect=env.context.update),
        make_json_response=Mock(side_effect=lambda data, **options: (data, options)),
        make_response=Mock(side_effect=lambda body, **options: (body, options)),
        render=Mock(side_effect=lambda template, values, **options: (template, values, options)),
    )
    monkeypatch.setattr(summary, "request", request)
    monkeypatch.setattr(summary, "_try_sync_slot", lambda _env: False)
    monkeypatch.setattr(summary, "readable_projects", lambda _env, project: (
        SimpleNamespace(taskmaster_morning_timezone="Asia/Tokyo") if project == 4 else None
    ))
    monkeypatch.setattr(summary, "import_module", lambda _name: SimpleNamespace(Connection=object))
    monkeypatch.setenv("TASKMASTER_AMQP_URL", "amqp://localhost/")
    monkeypatch.setenv("TASKMASTER_QUEUE_MAX_LENGTH", "8")
    try:
        yield summary
    finally:
        for name in tuple(sys.modules):
            if name.startswith(f"{addon.__name__}."):
                sys.modules.pop(name)


def test_overload_returns_202_for_existing_operation(controller: ModuleType) -> None:
    """Check that the response identifies a row readable from a new store connection."""
    data, options = controller.SummaryController().generate_summary("4")
    key: str = data["operation_id"]
    assert options["status"] == 202 and set(data) == {"operation_id"}
    assert dict(options["headers"])["Location"] == f"/taskmaster/api/projects/4/operations/{key}"
    store = controller.SQLiteStateStore(controller.state_path("qa"), read_only=True)
    operation = store.get_operation(key, owner_id=7, project_id=4)
    assert operation is not None and operation.company_ids == (3, 1)
    assert operation.state is controller.OperationState.ACCEPTED
    assert operation.project_timezone == "Asia/Tokyo" and not operation.scheduled


@pytest.mark.parametrize("setting,expected", [("Asia/Tokyo", "Asia/Tokyo"), (False, "Europe/Moscow")])
def test_sync_summary_saves_the_calendar_it_uses(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, setting: str | bool, expected: str,
) -> None:
    """Keep the summary metadata and calculation in the same project calendar."""
    monkeypatch.setattr(controller, "_try_sync_slot", lambda _env: True)
    monkeypatch.setattr(controller, "readable_projects", lambda _env, _project: (
        SimpleNamespace(taskmaster_morning_timezone=setting)
    ))
    monkeypatch.setattr(controller, "read_summary_tasks", lambda _env, _project: ())
    build = Mock(wraps=controller.build_project_risk_summary)
    monkeypatch.setattr(controller, "build_project_risk_summary", build)
    controller.request.redirect = Mock(side_effect=lambda url, **_options: SimpleNamespace(location=url, headers={}))
    response = controller.SummaryController().generate_summary("4")
    key: str = parse_qs(urlsplit(response.location).query)["result_id"][0]
    store = controller.SQLiteStateStore(controller.state_path("qa"), read_only=True)
    saved = store.get_summary(key, project_id=4, recipient_id=7, authorize=lambda _: True)
    assert saved is not None and saved.project_timezone == expected
    assert build.call_args.kwargs["project_timezone"].key == expected


def test_overload_never_returns_202_when_sqlite_cannot_accept(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return a neutral 503 without a status link when the durable write fails."""
    monkeypatch.setattr(controller, "SQLiteStateStore", Mock(side_effect=controller.StateStoreError()))
    data, options = controller.SummaryController().generate_summary("4")
    assert options["status"] == 503 and data == {"error": "generation_unavailable"}
    assert "Location" not in dict(options["headers"])


@pytest.fixture
def risk_case(controller: ModuleType, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Prepare two saved runs and emulate project membership and task record rules."""
    package: str = controller.__package__.rsplit(".", 1)[0]
    core: ModuleType = import_module(f"{package}.application.risk_summary")
    checked_at: datetime = datetime(2026, 11, 25, 9, tzinfo=UTC)
    old_deadline: datetime = (checked_at - timedelta(days=2)).astimezone(timezone(timedelta(hours=3)))
    current_deadline: datetime = checked_at + timedelta(days=5)
    path: Path = controller.state_path("qa")
    path.parent.mkdir()
    store: SQLiteStateStore = controller.SQLiteStateStore(path)
    snapshot: ProjectRiskSummary = core.build_project_risk_summary(
        lambda: (
            core.SummaryTask(9, "Контрольная задача", core.DeadlineTaskSnapshot(True, False, old_deadline), ()),
            core.SummaryTask(10, "Без сохранённого срока", core.DeadlineTaskSnapshot(True, False, None, False), ()),
        ), checked_at=checked_at, project_timezone=UTC,
    )
    saved: SavedSummary = store.save_summary(
        "run-1", project_id=4, recipient_id=7, checked_at=checked_at, summary=snapshot, project_timezone="UTC",
    )
    latest: SavedSummary = store.save_summary("run-2", project_id=4, recipient_id=7,
                                              checked_at=checked_at + timedelta(hours=1), summary=snapshot)

    env = controller.request.env
    projects = Mock()
    projects.read.return_value = [{"id": 4, "name": "Demo"}]
    members: set[int] = {7, 11}
    tasks = Mock()
    visible_tasks: set[int] = {9, 10, 12}

    def search_projects(domain: list[tuple[str, str, object]], **_options: object) -> Mock | None:
        """Return the project only if its ID and requested membership match."""
        filters: dict[str, object] = {field: value for field, _operator, value in domain}
        if filters.get("id", 4) == 4 and filters.get("allowed_internal_user_ids") == [env.uid] and env.uid in members:
            return projects
        return None

    def search_tasks(
        domain: list[tuple[str, str, Sequence[int] | int]], *, fields: list[str], **_options: object,
    ) -> list[dict[str, object]]:
        """Return currently visible records in the projected fields and requested scope."""
        assert ("project_id", "=", 4) in domain
        requested: Sequence[int] | int = next(value for field, _operator, value in domain if field == "id")
        assert not isinstance(requested, int)
        return [
            {key: value for key, value in {
                "id": task_id, "name": "Текущее название", "active": True, "is_closed": False, "state": "01_in_progress",
                "date_deadline": current_deadline.strftime("%Y-%m-%d %H:%M:%S"), "user_ids": [],
            }.items() if key in fields}
            for task_id in requested if task_id in visible_tasks
        ]

    projects.search.side_effect = search_projects
    tasks.fields_get.side_effect = lambda *, allfields, **_options: dict.fromkeys(allfields)
    tasks.search_read.side_effect = search_tasks
    env.__getitem__.side_effect = {"project.project": projects, "project.task": tasks}.__getitem__
    reader: ModuleType = import_module(f"{package}.adapters.odoo_task_reader")
    monkeypatch.setattr(controller, "readable_projects", reader.readable_projects)
    for method in ("build_project_risk_summary", "read_summary_tasks", "_queue_summary"):
        monkeypatch.setattr(controller, method, Mock(side_effect=AssertionError("Detail must not generate a summary")))
    return SimpleNamespace(
        routes=controller.SummaryController(), saved=saved, latest=latest, env=env,
        old_deadline=old_deadline, current_deadline=current_deadline, checked_at=checked_at,
        members=members, visible_tasks=visible_tasks, tasks=tasks,
    )


def test_detail_reads_exact_result_and_separates_changed_deadline(risk_case: SimpleNamespace) -> None:
    """Follow the selected saved result despite a newer run and a rescheduled task."""
    _, summary, _ = risk_case.routes.risk_summary(project_id="4", expanded="1", result_id=risk_case.saved.result_id)
    assert summary["project_timezone"] == "UTC"
    query: dict[str, list[str]] = parse_qs(summary["detail_query"])
    assert query == {"result_id": [risk_case.saved.result_id], "expanded": ["1"]}
    assert risk_case.latest.result_id != risk_case.saved.result_id
    template, detail, options = risk_case.routes.risk_detail(4, 9, **{key: values[0] for key, values in query.items()})
    assert template.endswith(".risk_detail")
    assert detail["checked_at"] == risk_case.checked_at
    assert detail["project_timezone"] == "UTC"
    assert detail["row"].name == "Контрольная задача"
    assert detail["row"].deadline == risk_case.old_deadline
    assert detail["historical_deadline"].isoformat() == risk_case.old_deadline.astimezone(UTC).isoformat()
    assert detail["current_deadline"] == risk_case.current_deadline
    assert detail["row"].reasons[0].rule_id == "RR-01"
    assert detail["row"].reasons[0].overdue_days == 2
    assert [reason.rule_id for reason in detail["row"].reasons] == ["RR-01", "RR-03"]
    assert detail["task_url"] == "/odoo/project.task/9"
    back = urlsplit(detail["summary_url"])
    assert back.path == "/taskmaster/risk-summary"
    assert parse_qs(back.query) == query | {"project_id": ["4"]}
    assert dict(options["headers"])["Cache-Control"] == "private, no-store"


def test_recipient_choice_is_scoped_and_revalidated(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Save only an authorized selection and discard it when access changes."""
    candidates: tuple[object, ...] = (controller.TaskAssignee(11, "Исполнитель"),)
    listing: Mock = Mock(return_value=(controller.ReadStatus.AVAILABLE, candidates, False))
    check: Mock = Mock(return_value=controller.ReadStatus.AVAILABLE)
    monkeypatch.setattr(controller, "list_draft_recipients", listing)
    monkeypatch.setattr(controller, "check_draft_recipient", check)
    args: dict[str, object] = {"project_id": 4, "task_id": 9, "result_id": risk_case.saved.result_id}
    _, detail, _ = risk_case.routes.select_recipient(**args, recipient_id="11")
    assert detail["selected_recipient"] == 11 and not detail["recipients_complete"]
    assert controller.request.session["taskmaster_recipient"] == [7, 4, 9, risk_case.saved.result_id, 11]
    _, detail, _ = risk_case.routes.risk_detail(**args)
    assert detail["selected_recipient"] == 11
    _, other, _ = risk_case.routes.risk_detail(4, 10, result_id=risk_case.saved.result_id)
    assert other["selected_recipient"] is None
    _, other, _ = risk_case.routes.risk_detail(4, 9, result_id=risk_case.latest.result_id)
    assert other["selected_recipient"] is None
    check.return_value = controller.ReadStatus.UNAVAILABLE
    _, detail, _ = risk_case.routes.risk_detail(**args)
    assert detail["selected_recipient"] is None and "taskmaster_recipient" not in controller.request.session
    check.reset_mock()
    _, detail, _ = risk_case.routes.select_recipient(**args, recipient_id="12")
    assert detail["recipient_error"] and detail["selected_recipient"] is None
    check.assert_not_called()


@pytest.mark.parametrize(
    ("list_status", "check_fails", "post_status"),
    [("FAILED", False, 503), ("UNAVAILABLE", False, 409), ("AVAILABLE", True, 503)],
)
def test_unconfirmed_recipient_is_hidden_but_can_be_recovered(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
    list_status: str, check_fails: bool, post_status: int,
) -> None:
    """Keep a saved choice through failed or inconclusive reads without displaying it."""
    candidates: tuple[object, ...] = (controller.TaskAssignee(11, "Исполнитель"),)
    available: tuple[object, ...] = (controller.ReadStatus.AVAILABLE, candidates, False)
    listing: Mock = Mock(return_value=available)
    check: Mock = Mock(return_value=controller.ReadStatus.AVAILABLE)
    monkeypatch.setattr(controller, "list_draft_recipients", listing)
    monkeypatch.setattr(controller, "check_draft_recipient", check)
    result_id: str = risk_case.saved.result_id
    risk_case.routes.select_recipient(4, 9, result_id=result_id, recipient_id="11", autosave="1")
    if list_status != "AVAILABLE":
        listing.return_value = (controller.ReadStatus[list_status], None, False)
    if check_fails:
        check.return_value = controller.ReadStatus.FAILED
    _, detail, _ = risk_case.routes.risk_detail(4, 9, result_id=result_id)
    assert detail["selected_recipient"] is None
    assert detail["recipient_check_failed"] is (post_status == 503)
    response = risk_case.routes.select_recipient(4, 9, result_id=result_id, recipient_id="11", autosave="1")
    assert response[1]["status"] == post_status
    assert controller.request.session["taskmaster_recipient"] == [7, 4, 9, result_id, 11]
    listing.return_value = available
    check.return_value = controller.ReadStatus.AVAILABLE
    _, recovered, _ = risk_case.routes.risk_detail(4, 9, result_id=result_id)
    assert recovered["selected_recipient"] == 11


def test_recipient_autosave_returns_status_without_rendering(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return success only when the session selection passed the server checks."""
    candidates: tuple[object, ...] = (controller.TaskAssignee(11, "Исполнитель"),)
    monkeypatch.setattr(controller, "list_draft_recipients", Mock(
        return_value=(controller.ReadStatus.AVAILABLE, candidates, False),
    ))
    monkeypatch.setattr(controller, "check_draft_recipient", Mock(return_value=controller.ReadStatus.AVAILABLE))
    result_id: str = risk_case.saved.result_id
    response = risk_case.routes.select_recipient(4, 9, result_id=result_id, recipient_id="11", autosave="1")
    assert response[1]["status"] == 204
    assert controller.request.session["taskmaster_recipient"] == [7, 4, 9, result_id, 11]
    response = risk_case.routes.select_recipient(4, 10, result_id=result_id, recipient_id="12", autosave="1")
    assert response[1]["status"] == 409
    assert controller.request.session["taskmaster_recipient"] == [7, 4, 9, result_id, 11]


def test_recipient_selection_requires_authorized_saved_card(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject a forged card before reading candidates or changing the session."""
    listing: Mock = Mock()
    monkeypatch.setattr(controller, "list_draft_recipients", listing)
    response = risk_case.routes.select_recipient(4, 12, result_id=risk_case.saved.result_id, recipient_id="11")
    assert response[1]["status"] == 404
    listing.assert_not_called()
    assert not controller.request.session


def test_history_checks_have_independent_budgets(controller: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep slow authorized pairs in order and verify each distinct proof once."""
    clock: float = 100.0
    turns: list[SimpleNamespace] = []
    for index, proof in enumerate(("a", "b", "broken", "c", "d", "e", "e")):
        turns.extend((
            SimpleNamespace(kind=controller.DialogueTurnKind.QUESTION, turn_id=index, question_turn_id=None,
                            body=f"Q{index}"),
            SimpleNamespace(kind=controller.DialogueTurnKind.ANSWER, question_turn_id=index, provenance=proof,
                            body=f"A{index}"),
        ))

    def decode(value: str) -> tuple[tuple[str, str]]:
        """Reject the malformed proof fixture."""
        if value == "broken":
            raise ValueError
        return (("legacy", value),)

    def verify(_proof: tuple[str], *, deadline: float | None = None) -> bool:
        """Charge 600 ms per proof without sleeping."""
        nonlocal clock
        clock += 0.6
        return deadline is None or clock < deadline

    monkeypatch.setattr(controller, "monotonic", lambda: clock, raising=False)
    monkeypatch.setattr(controller, "decode_evidence", decode)
    gate: Mock = Mock()
    gate.check_history.side_effect = verify
    history, incomplete = controller._authorized_history(tuple(turns), gate)
    assert not incomplete
    assert [turn.question for turn in history] == [
        "Q0", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6",
    ]
    assert gate.check_history.call_count == 5
    gate.reset_mock()
    history, incomplete = controller._authorized_history(tuple(turns), gate, limit=2)
    assert not incomplete
    assert [turn.question for turn in history] == ["Q5", "Q6"]
    gate.check_history.assert_called_once()
    gate.reset_mock()
    monkeypatch.setattr(controller, "_HISTORY_SECONDS", 1.0)
    history, incomplete = controller._authorized_history(tuple(turns), gate)
    assert incomplete and [turn.question for turn in history] == [f"Q{i}" for i in range(7)]
    assert [turn.answer for turn in history] == [""] * 5 + ["A5", "A6"]
    assert gate.check_history.call_count == 2

    decoded: Mock = Mock(side_effect=lambda value: ((value, (("task", (9,)),)),))
    monkeypatch.setattr(controller, "decode_evidence", decoded)
    gate.authorized_sources.side_effect = lambda required, **_: required
    history, incomplete = controller._authorized_history(tuple(turns), gate, limit=2)
    assert [turn.question for turn in history] == ["Q5", "Q6"]
    assert decoded.call_count == 2
    gate.authorized_sources.assert_called_once()
    gate.authorized_sources.side_effect = lambda required, **_: {item for item in required if item[0] != "e"}
    history, incomplete = controller._authorized_history(tuple(turns), gate, limit=2)
    assert [turn.question for turn in history] == ["Q3", "Q4"]


def test_analysis_route_is_opt_in_and_withholds_denied_output(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise one authorized request without contacting a provider, then deny final release."""
    args: dict[str, object] = {"project_id": 4, "task_id": 9, "result_id": risk_case.saved.result_id, "question": "Что случилось?"}
    graph: Mock = Mock()
    monkeypatch.setattr(controller, "analyze_risk", graph)
    monkeypatch.delenv("TASKMASTER_ENABLE_RISK_ANALYSIS", raising=False)
    _, options = risk_case.routes.risk_analysis(**args)
    assert options["status"] == 404
    graph.assert_not_called()
    monkeypatch.setenv("TASKMASTER_ENABLE_RISK_ANALYSIS", "1")
    risk_case.env.companies.ids = [3, 1]
    monkeypatch.setattr(controller, "_try_sync_slot", lambda _env: True)
    gate: Mock = Mock()
    monkeypatch.setattr(controller, "prepare_risk_analysis", lambda *_a, **_kw: controller.PreparedRiskAnalysis(
        controller.PrepareStatus.READY, Mock(), gate, risk_case.saved, risk_case.saved.summary.rows[0],
    ))
    monkeypatch.setattr(controller, "load_settings", Mock())
    monkeypatch.setattr(controller, "OpenAICompatibleModelAdapter", Mock())
    explanation: SimpleNamespace = SimpleNamespace(text="Подтверждённый срок прошёл.", links=())
    provenance = import_module(f"{controller.__package__.rsplit('.', 1)[0]}.application.dialogue_provenance")
    context = SimpleNamespace(observations=(SimpleNamespace(step=provenance.ReadStep(provenance.ReadTool.CARD),
                                                           encoded=b"{}", access=(("task", (9,)),)),))
    gate.authorized_sources.side_effect = lambda required, **_: required
    graph.return_value = controller.RiskAnalysis(controller.AnalysisStatus.ANSWERED, context, explanation)
    gate.check_scope.return_value = False
    _, denied = risk_case.routes.risk_analysis(**args)
    assert denied["status"] == 404
    assert not controller.state_path("qa").with_suffix(".dialogue.sqlite3").exists()
    gate.check_scope.return_value = True
    _, detail, _ = risk_case.routes.risk_analysis(**args)
    assert detail["analysis"] is explanation
    assert detail["history_turns"] == [(args["question"], explanation.text)]
    assert graph.call_args.args == (args["question"],)
    original_write = controller.SQLiteDialogueStore.record_answer

    def persist_then_revoke(store: object, *args: object, **kwargs: object) -> object:
        """Revoke the source after the verified answer has been committed."""
        turn = original_write(store, *args, **kwargs)
        gate.check_history.return_value = False
        return turn

    with monkeypatch.context() as revoked:
        revoked.setattr(controller.SQLiteDialogueStore, "record_answer", persist_then_revoke)
        _, withheld, _ = risk_case.routes.risk_analysis(**args)
        assert withheld["analysis"] is None and withheld["analysis_failed"]
        assert withheld["history_turns"] == [(args["question"], "")]
    gate.check_history.return_value = True
    gate.authorized_sources.side_effect = lambda required, **_: set()
    _, denied_page, _ = risk_case.routes.risk_detail(4, 9, result_id=args["result_id"], dialogue_id=withheld["dialogue_id"])
    assert denied_page["history_turns"] == [(args["question"], "")]
    assert explanation.text not in str(denied_page)
    gate.authorized_sources.side_effect = lambda required, **_: required
    _, reopened, _ = risk_case.routes.risk_detail(4, 9, result_id=args["result_id"], dialogue_id=withheld["dialogue_id"])
    assert reopened["history_turns"] == [(args["question"], explanation.text)]
    graph.return_value = controller.RiskAnalysis(controller.AnalysisStatus.UNAVAILABLE)
    _, options = risk_case.routes.risk_analysis(**args)
    assert options["status"] == 404
    assert dict(options["headers"])["Cache-Control"] == "private, no-store"


def test_dialogue_keeps_failed_question_and_hides_unverified_answer(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persist a failed question, then hide a prior answer before reuse and display."""
    for key, value in {"ENABLE_RISK_ANALYSIS": "1", "DIALOGUE_RETENTION_DAYS": "7", "DIALOGUE_WINDOW": "6"}.items():
        monkeypatch.setenv(f"TASKMASTER_{key}", value)
    risk_case.env.companies.ids = [3, 1]
    monkeypatch.setattr(controller, "_try_sync_slot", lambda _env: True)
    gate: Mock = Mock()
    gate.check_history.return_value = False
    monkeypatch.setattr(controller, "prepare_risk_analysis", lambda *_args, **_kwargs: controller.PreparedRiskAnalysis(
        controller.PrepareStatus.READY, Mock(), gate, risk_case.saved, risk_case.saved.summary.rows[0],
    ))
    monkeypatch.setattr(controller, "load_settings", Mock())
    monkeypatch.setattr(controller, "OpenAICompatibleModelAdapter", Mock())
    graph: Mock = Mock(return_value=controller.RiskAnalysis(controller.AnalysisStatus.FAILED))
    monkeypatch.setattr(controller, "analyze_risk", graph)
    key: str = risk_case.saved.result_id
    _, page, _ = risk_case.routes.risk_analysis(4, 9, result_id=key, question="Why?")
    dialogue_id: str = page["dialogue_id"]
    assert page["analysis_failed"] and page["history_turns"] == [("Why?", None)]
    _, reopened, _ = risk_case.routes.risk_detail(4, 9, result_id=key, recover_dialogue="1")
    assert reopened["dialogue_id"] == dialogue_id and reopened["history_turns"] == [("Why?", None)]
    assert reopened["analysis_failed"] and reopened["analysis"] is None
    _, card_with_history, _ = risk_case.routes.risk_detail(4, 9, result_id=key)
    assert card_with_history["dialogue_id"] == dialogue_id
    assert card_with_history["history_turns"] == [("Why?", None)]
    _, another_card, _ = risk_case.routes.risk_detail(4, 10, result_id=key)
    assert not another_card["dialogue_id"]
    store = controller.SQLiteDialogueStore(controller.state_path("qa").with_suffix(".dialogue.sqlite3"))
    scope = controller.DialogueScope(7, 4, 9, key, (3, 1))
    now: datetime = datetime.now(UTC)
    question, = store.recent_turns(dialogue_id, scope, now=now, window=6)
    store.record_answer(dialogue_id, question.turn_id, scope, answer="Previously visible evidence",
                        provenance='[1,[["read_task_card",null,null,null,"' + "a" * 64 + '"]]]',
                        now=now, ttl=timedelta(days=7))
    gate.check_history.return_value = True
    _, recovered, _ = risk_case.routes.risk_detail(4, 9, result_id=key, dialogue_id=dialogue_id)
    assert recovered["history_turns"] == [("Why?", "Previously visible evidence")]
    monkeypatch.setattr(controller, "list_draft_recipients", Mock(
        return_value=(controller.ReadStatus.AVAILABLE, (controller.TaskAssignee(11, "Исполнитель"),), False),
    ))
    monkeypatch.setattr(controller, "check_draft_recipient", Mock(return_value=controller.ReadStatus.AVAILABLE))
    graph.reset_mock()
    _, after_selection, _ = risk_case.routes.select_recipient(4, 9, result_id=key, dialogue_id=dialogue_id, recipient_id="11")
    assert after_selection["selected_recipient"] == 11
    assert after_selection["dialogue_id"] == dialogue_id
    assert after_selection["history_turns"] == [("Why?", "Previously visible evidence")]
    graph.assert_not_called()
    gate.check_history.return_value = False
    _, withheld, _ = risk_case.routes.risk_detail(4, 9, result_id=key, dialogue_id=dialogue_id)
    assert withheld["analysis_failed"] and withheld["analysis"] is None
    assert withheld["history_turns"] == [("Why?", "")]
    gate.check_history.return_value = True
    model_type: Mock = Mock()
    monkeypatch.setattr(controller, "RiskAnalysisModel", model_type)
    _, other, _ = risk_case.routes.risk_analysis(4, 9, result_id=key, question="Другой диалог")
    assert other["dialogue_id"] != dialogue_id
    assert model_type.call_args.kwargs["history"] == ()
    risk_case.routes.risk_analysis(4, 9, result_id=key, dialogue_id=dialogue_id, question="What changed?")
    prior, = model_type.call_args.kwargs["history"]
    assert (prior.question, prior.answer) == ("Why?", "Previously visible evidence")
    assert prior.evidence
    gate.check_history.return_value = False
    gate.check_history.reset_mock()
    _, revoked, _ = risk_case.routes.risk_detail(4, 9, result_id=key, dialogue_id=dialogue_id)
    assert revoked["history_turns"] == [("Why?", ""), ("What changed?", None)]
    gate.check_history.assert_called_once()
    risk_case.routes.risk_analysis(4, 9, result_id=key, dialogue_id=dialogue_id, question="Continue?")
    prior, = model_type.call_args.kwargs["history"]
    assert (prior.question, prior.answer) == ("What changed?", None)


def test_chat_creation_and_switching_across_saved_summaries(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep model context in the chosen chat while taking the risk signal from the displayed summary."""
    monkeypatch.setenv("TASKMASTER_ENABLE_RISK_ANALYSIS", "1")
    risk_case.env.companies.ids = [3, 1]
    monkeypatch.setattr(controller, "_try_sync_slot", Mock(return_value=True))
    controller.request.redirect = Mock(side_effect=lambda url, **_options: SimpleNamespace(location=url, headers={}))
    gate: Mock = Mock()
    prepared: Mock = Mock(return_value=controller.PreparedRiskAnalysis(
        controller.PrepareStatus.READY, Mock(), gate, risk_case.saved, risk_case.saved.summary.rows[0],
    ))
    monkeypatch.setattr(controller, "prepare_risk_analysis", prepared)
    monkeypatch.setattr(controller, "load_settings", Mock())
    monkeypatch.setattr(controller, "OpenAICompatibleModelAdapter", Mock())
    model: Mock = Mock()
    monkeypatch.setattr(controller, "RiskAnalysisModel", model)
    graph: Mock = Mock(return_value=controller.RiskAnalysis(controller.AnalysisStatus.FAILED))
    monkeypatch.setattr(controller, "analyze_risk", graph)
    old_key: str = risk_case.saved.result_id
    latest_key: str = risk_case.latest.result_id

    _, first, _ = risk_case.routes.risk_analysis(4, 9, result_id=old_key, question="Первый чат")
    first_id: str = first["dialogue_id"]
    graph.reset_mock()
    controller._try_sync_slot.reset_mock()
    created = risk_case.routes.create_dialogue(4, 9, result_id=latest_key, expanded="1")
    query: dict[str, str] = {key: values[0] for key, values in parse_qs(urlsplit(created.location).query).items()}
    second_id: str = query["dialogue_id"]
    assert second_id != first_id
    assert query == {"result_id": latest_key, "expanded": "1", "dialogue_id": second_id}
    controller.request.redirect.assert_called_once_with(created.location, code=303)

    for _ in range(2):
        _, empty, _ = risk_case.routes.risk_detail(4, 9, **query)
        assert empty["dialogue_id"] == second_id and empty["history_turns"] == []
        assert not empty["analysis_failed"]
        first_link_query: dict[str, list[str]] = parse_qs(urlsplit(empty["dialogue_links"][1][1]).query)
        assert first_link_query == {"result_id": [latest_key], "expanded": ["1"], "dialogue_id": [first_id]}
        assert [chat.dialogue_id for chat, _ in empty["dialogue_links"]] == [second_id, first_id]
    graph.assert_not_called()
    controller._try_sync_slot.assert_not_called()

    risk_case.routes.risk_analysis(4, 9, result_id=latest_key, dialogue_id=second_id, question="Второй чат")
    assert model.call_args.kwargs["history"] == ()
    _, continued, _ = risk_case.routes.risk_analysis(
        4, 9, result_id=latest_key, dialogue_id=first_id, question="Продолжение",
    )
    assert [turn.question for turn in model.call_args.kwargs["history"]] == ["Первый чат"]
    assert prepared.call_args.kwargs["result_id"] == latest_key
    assert continued["history_turns"] == [("Первый чат", None), ("Продолжение", None)]
    _, reopened, _ = risk_case.routes.risk_detail(4, 9, result_id=latest_key)
    assert reopened["dialogue_id"] == second_id and reopened["history_turns"] == [("Второй чат", None)]

    graph.reset_mock()
    storage = controller.SQLiteDialogueStore(controller.state_path("qa").with_suffix(".dialogue.sqlite3"))
    now: datetime = datetime.now(UTC)
    foreign = storage.start_dialogue(controller.DialogueScope(11, 4, 9, latest_key, (3, 1)),
                                     now=now, ttl=timedelta(days=1))
    expired = storage.start_dialogue(controller.DialogueScope(7, 4, 9, old_key, (3, 1)),
                                     now=now - timedelta(days=1), ttl=timedelta(days=1))
    _, reopened, _ = risk_case.routes.risk_detail(4, 9, result_id=latest_key)
    assert [chat.dialogue_id for chat, _ in reopened["dialogue_links"]] == [second_id, first_id]
    for unavailable in (foreign, expired):
        _, denied = risk_case.routes.risk_detail(4, 9, result_id=latest_key, dialogue_id=unavailable.dialogue_id)
        assert denied["status"] == 404
    _, denied = risk_case.routes.risk_detail(4, 10, result_id=latest_key, dialogue_id=first_id)
    assert denied["status"] == 404
    risk_case.env.companies.ids = [1, 3]
    _, denied = risk_case.routes.risk_analysis(4, 9, result_id=latest_key, dialogue_id=first_id, question="Чужой чат")
    assert denied["status"] == 404
    gate.check_scope.return_value = False
    _, denied = risk_case.routes.create_dialogue(4, 9, result_id=latest_key)
    assert denied["status"] == 404
    graph.assert_not_called()


def test_model_receives_latest_ten_turns_but_card_keeps_full_history(
    risk_case: SimpleNamespace, controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use one real route and model request builder with synthetic storage and transport."""
    monkeypatch.setenv("TASKMASTER_ENABLE_RISK_ANALYSIS", "1")
    monkeypatch.delenv("TASKMASTER_DIALOGUE_WINDOW", raising=False)
    monkeypatch.delenv("TASKMASTER_DIALOGUE_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(controller, "_try_sync_slot", lambda _env: True)
    monkeypatch.setattr(controller, "load_settings", Mock(return_value=SimpleNamespace(context_tokens=None)))
    gate: Mock = Mock()
    monkeypatch.setattr(controller, "prepare_risk_analysis", Mock(return_value=controller.PreparedRiskAnalysis(
        controller.PrepareStatus.READY, Mock(), gate, risk_case.saved, risk_case.saved.summary.rows[0],
    )))
    risk_case.env.companies.ids = [3, 1]
    key: str = risk_case.saved.result_id
    scope = controller.DialogueScope(7, 4, 9, key, (3, 1))
    store = controller.SQLiteDialogueStore(controller.state_path("qa").with_suffix(".dialogue.sqlite3"))
    now: datetime = datetime.now(UTC)
    ttl: timedelta = timedelta(days=30)
    dialogue = store.start_dialogue(scope, now=now, ttl=ttl)
    other = store.start_dialogue(scope, now=now, ttl=ttl)
    store.add_question(other.dialogue_id, scope, question="Другой диалог", now=now, ttl=ttl)
    for index in range(12):
        store.add_question(dialogue.dialogue_id, scope, question=f"Вопрос {index}", now=now, ttl=ttl)
    transport: Mock = Mock()
    transport.complete.return_value = SimpleNamespace(content='{"need_data":true}')
    monkeypatch.setattr(controller, "OpenAICompatibleModelAdapter", Mock(return_value=transport))

    def interrupt(question: str, *, model: controller.RiskAnalysisModel, **_ports: object) -> controller.RiskAnalysis:
        """Check committed acceptance before simulating a model interruption."""
        current = store.recent_turns(dialogue.dialogue_id, scope, now=datetime.now(UTC), window=1)
        assert [turn.body for turn in current] == [question]
        proof = import_module(f"{controller.__package__.rsplit('.', 1)[0]}.application.dialogue_provenance")
        model.assess(question, SimpleNamespace(
            observations=(SimpleNamespace(step=proof.ReadStep(proof.ReadTool.CARD), encoded=b"{}"),),
            model_json="[]",
        ))
        return controller.RiskAnalysis(controller.AnalysisStatus.FAILED)

    monkeypatch.setattr(controller, "analyze_risk", interrupt)
    risk_case.routes.risk_analysis(4, 9, result_id=key, dialogue_id=dialogue.dialogue_id, question="Продолжение")
    payload = json.loads(transport.complete.call_args.args[0].messages[1].content)
    assert payload["dialogue"] == [[f"Вопрос {index}", None] for index in range(2, 12)]
    _, reopened, _ = risk_case.routes.risk_detail(4, 9, result_id=key, dialogue_id=dialogue.dialogue_id)
    assert reopened["history_turns"] == [(f"Вопрос {index}", None) for index in range(12)] + [("Продолжение", None)]

    gate.check_scope.return_value = False
    _, denied = risk_case.routes.risk_detail(4, 9, result_id=key, dialogue_id=dialogue.dialogue_id)
    assert denied["status"] == 404
    gate.check_scope.side_effect = [True, False, False]
    monkeypatch.setattr(controller, "analyze_risk", Mock(side_effect=interrupt))
    _, denied = risk_case.routes.risk_analysis(
        4, 9, result_id=key, dialogue_id=dialogue.dialogue_id, question="Права изменились",
    )
    assert denied["status"] == 404
    transport.complete.assert_called_once()


def test_only_known_demo_answer_is_translated(controller: ModuleType) -> None:
    """Translate the exact placeholder without rewriting real model output."""
    assert controller._answer_text(controller._DEMO_ANSWER).startswith("Демонстрационный ответ")
    assert controller._answer_text("Реальный ответ") == "Реальный ответ"


def test_display_date_keeps_date_only_and_formats_utc(controller: ModuleType) -> None:
    """Keep a date distinct from an instant and avoid ISO text in the UI."""
    assert controller._display_date(date(2026, 11, 28)) == "28.11.2026"
    assert controller._display_date(datetime(2026, 11, 28, 14, 30, tzinfo=UTC)) == "28.11.2026 14:30 UTC"


def test_detail_does_not_substitute_current_deadline_for_missing_history(risk_case: SimpleNamespace) -> None:
    """Keep the unknown historical value even when Odoo has a current deadline."""
    _, detail, _ = risk_case.routes.risk_detail(4, 10, risk_case.saved.result_id)
    assert detail["row"].deadline is None and detail["row"].deadline_known is False
    assert detail["historical_deadline"] is None
    assert detail["current_deadline"] == risk_case.current_deadline and detail["current_deadline_known"] is True


@pytest.mark.parametrize("revoked", ["project", "task", "other_source", "deadline_field", "company", "recipient"])
def test_detail_after_revocation_matches_missing(
    controller: ModuleType, risk_case: SimpleNamespace, revoked: str,
) -> None:
    """Recheck the entire snapshot on reopen and never render a denied result."""
    routes = risk_case.routes
    result_id: str = risk_case.saved.result_id
    assert routes.risk_detail(4, 9, result_id)[0].endswith(".risk_detail")
    missing = routes.risk_detail(4, 9, "absent-result")
    assert routes.risk_detail(4, 9) == missing
    assert routes.risk_detail(5, 9, result_id) == missing
    assert routes.risk_detail(4, 12, result_id) == missing  # Visible task, but not a row in this snapshot.
    assert routes.risk_detail(4, 999, result_id) == missing
    if revoked == "project":
        risk_case.members.remove(7)
    elif revoked == "task":
        risk_case.visible_tasks.remove(9)
    elif revoked == "other_source":
        risk_case.visible_tasks.remove(10)
    elif revoked == "deadline_field":
        risk_case.tasks.fields_get.side_effect = lambda *, allfields, **_options: dict.fromkeys(
            field for field in allfields if field != "date_deadline"
        )
    elif revoked == "company":
        risk_case.env.user._get_company_ids = lambda: [1]
    else:
        risk_case.env.uid = 11
    controller.request.render.reset_mock()
    assert routes.risk_detail(4, 9, result_id) == missing
    assert missing == ("Карточка риска недоступна.", {
        "status": 404, "headers": (("Cache-Control", "private, no-store"), ("Vary", "Cookie")),
    })
    controller.request.render.assert_not_called()


def test_detail_storage_failure_keeps_404_and_logs_no_details(
    controller: ModuleType, risk_case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep operational failures visible only as a sanitized warning."""
    missing = risk_case.routes.risk_detail(4, 9, "absent-result")
    failure: Exception = controller.StateStoreError()
    failure.__cause__ = OSError("private diagnostic")
    monkeypatch.setattr(controller, "_open_store", Mock(side_effect=failure))
    assert risk_case.routes.risk_detail(4, 9, risk_case.saved.result_id) == missing
    assert caplog.messages == ["Could not read or authorize the saved risk detail."]
    assert "private diagnostic" not in caplog.text
