"""Check draft generation with a model double and the real reading and release gates."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from application.internal_note_graph import (
    InternalNote,
    NoteStatus,
    generate_internal_note,
)
from application.internal_note_model import InternalNoteModel
from application.model_port import ModelRequest, ModelResponse
from application.risk_analysis_signal import RiskSignal
from application.task_read_map import ReadScenario, ReadTool, TaskReadMap
from application.task_read_plan import ReadStep, TaskReadRun
from application.task_read_tools import (
    Comment,
    Comments,
    ReadStatus,
    TaskCard,
    TaskReadTools,
)
from application.task_result_release import TaskResultRelease

pytest.importorskip("langgraph.graph")

DAY: date = date(2026, 12, 10)
CARD: TaskCard = TaskCard("Подготовить сверку", "in_progress", DAY, True, None, "/odoo/project.task/9")
PROPOSAL: dict[str, object] = {
    "consequence": "Последующие работы могут начаться позже, если не выяснить суть препятствия",
    "action": "Сообщите, на каком этапе сейчас сверка",
    "question": "Что осталось сделать перед завершением сверки?",
    "unknown": "что помешало завершить сверку",
    "citations": [CARD.source],
}
COMMENT: Comment = Comment(DAY, "Участник ждёт выгрузку", "/mail/message/17")
COMMENT_PROPOSAL: dict[str, object] = {
    "consequence": "без выгрузки проверка остатков может задержаться",
    "action": "Сообщите текущий статус сверки",
    "question": "Получили ли вы выгрузку для проверки?",
    "unknown": None,
    "citations": [COMMENT.source],
}
PLAN: str = json.dumps({
    "steps": [{"tool": ReadTool.COMMENTS, "start": DAY.isoformat(), "end": DAY.isoformat(), "limit": 2}],
})
GAP: dict[str, object] = {"consequence": None, "action": None, "question": None, "unknown": None, "citations": []}


@pytest.mark.parametrize(
    "scenario", [
        "complete", "gap", "no_signal", "invalid_plan", "shared", "still_gap",
        "revoked", "numeric_date", "worded_date", "free_punctuation", "unknown_source", "whitespace", "control_character",
        "datetime_deadline", "partial_draft",
    ],
)
def test_internal_note_delivery(scenario: str) -> None:
    """Exercise each source path; only shared evidence may reach the model or the card."""
    comments: Comments = Comments((COMMENT,))
    card: TaskCard = CARD
    heading: str = "По задаче «Подготовить сверку» текущий дедлайн — 10.12.2026."
    if scenario == "datetime_deadline":
        card = replace(CARD, name="Сверка v2.0", deadline=datetime(
            2026, 12, 11, 1, tzinfo=timezone(timedelta(hours=3)),
        ))
        heading = "По задаче «Сверка v2.0» текущий дедлайн — 10.12.2026 22:00 UTC."
    source: Mock = Mock()
    source.card.return_value = (ReadStatus.AVAILABLE, card)
    source.read_types.return_value = (ReadStatus.AVAILABLE, (ReadTool.CARD, ReadTool.COMMENTS))
    source.comments.return_value = (ReadStatus.AVAILABLE, Comments(()) if scenario in {"gap", "no_signal"} else comments)
    fresh: Mock = Mock(wraps=source)
    fresh.comments.return_value = source.comments.return_value
    if scenario == "revoked":
        fresh.comments.return_value = (ReadStatus.UNAVAILABLE, None)
    clock: Mock = Mock(return_value=0.0)
    run: TaskReadRun = TaskReadRun(
        TaskReadMap(source, scenario=ReadScenario.DRAFT), TaskReadTools(source),
        initial=((ReadStep(ReadTool.CARD), card),), clock=clock,
    )
    port: Mock = Mock()
    replies: tuple[str, ...] = (json.dumps(PROPOSAL),)
    if scenario in {"gap", "shared", "revoked", "still_gap"}:
        final: dict[str, object] = GAP if scenario == "still_gap" else COMMENT_PROPOSAL
        replies = (json.dumps(GAP), PLAN, json.dumps(final))
    if scenario == "no_signal":
        replies = (PLAN,)
    if scenario == "invalid_plan":
        replies = (json.dumps(GAP), PLAN.replace(ReadTool.COMMENTS, "write_task"))
    flexible_actions: dict[str, str] = {
        "numeric_date": "Проверьте выгрузку от 10.12.2026",
        "worded_date": "Уточните, поступила ли выгрузка в пятницу",
        "free_punctuation": "Проверьте импорт/экспорт версии 2. Затем уточните значение <порог>!",
    }
    if scenario in flexible_actions:
        replies = (json.dumps({**PROPOSAL, "action": flexible_actions[scenario]}),)
    if scenario == "unknown_source":
        replies = (json.dumps({**PROPOSAL, "citations": ["/mail/message/99"]}),)
    if scenario == "whitespace":
        replies = (json.dumps({**PROPOSAL, "action": "Сообщите,\nна каком этапе\tсейчас\u00a0сверка"}),)
    if scenario == "control_character":
        replies = (json.dumps({**PROPOSAL, "action": "Сообщите\x00 статус"}),)
    if scenario == "partial_draft":
        replies = (json.dumps({**PROPOSAL, "question": None}),)
    remaining = iter(replies)

    def complete(request: ModelRequest) -> ModelResponse:
        """Simulate a model call that takes longer than the five-second read budget."""
        clock.return_value += 10.0
        reply: dict[str, object] = json.loads(next(remaining))
        if "steps" in reply:
            assert request.response_format == {"type": "json_object"}
            return ModelResponse(json.dumps(reply), "test-double")
        assert request.response_format is not None and request.response_format["type"] == "json_schema"
        schema = request.response_format["json_schema"]["schema"]
        assert not schema["additionalProperties"]
        assert set(schema["required"]) == {"consequence", "action", "question", "unknown", "citations"}
        assert schema["properties"]["question"]["type"] == ["string", "null"]
        return ModelResponse(json.dumps(reply), "test-double")

    port.complete.side_effect = complete

    signal: RiskSignal | None = None if scenario == "no_signal" else RiskSignal(
        datetime(2026, 12, 11, tzinfo=UTC), "UTC", ("RR-01",), True, DAY, None,
    )
    result: InternalNote = generate_internal_note(
        model=InternalNoteModel(port, signal=signal), reading=run,
        release=TaskResultRelease(lambda: nullcontext(TaskReadTools(fresh))),
    )

    if scenario in {"revoked", "unknown_source", "control_character", "partial_draft"}:
        assert result == InternalNote(NoteStatus.UNAVAILABLE if scenario == "revoked" else NoteStatus.FAILED)
    else:
        assert result.status is NoteStatus.READY and result.draft is not None
        assert result.draft.text.startswith(heading)
        assert result.draft.text.endswith("?")
        if scenario not in flexible_actions:
            assert result.draft.text.removeprefix(heading).count(".") == 3
        if scenario in {"gap", "no_signal", "invalid_plan", "still_gap"}:
            assert "Причину сигнала пока не удалось уточнить" in result.draft.text
            assert result.draft.links == ()
        elif scenario == "shared":
            assert result.draft.links == (COMMENT.source,)
            assert "нужно уточнить" not in result.draft.text
            assert "Без выгрузки проверка остатков может задержаться" in result.draft.text
            assert "Сообщите текущий статус сверки" in result.draft.text
            assert result.draft.text.endswith("Получили ли вы выгрузку для проверки?")
        else:
            assert result.draft.links == (CARD.source,)
            assert "нужно уточнить: что помешало завершить сверку" in result.draft.text
            assert "Последующие работы могут начаться позже" in result.draft.text
            action: str = flexible_actions.get(scenario, "Сообщите, на каком этапе сейчас сверка").removesuffix("!")
            assert f"До конца рабочего дня: {action}." in result.draft.text
    if scenario in {"gap", "no_signal", "shared", "still_gap", "revoked"}:
        source.comments.assert_called_once_with(DAY, DAY, 2)
    elif scenario == "invalid_plan":
        source.comments.assert_not_called()
    else:
        source.read_types.assert_not_called()
    requests: list[str] = [item.args[0].messages[1].content for item in port.complete.call_args_list]
    assert all("Участник ждёт выгрузку" not in request for request in requests[:-1])
    if scenario in {"shared", "still_gap"}:
        assert len(requests) == 3 and "Участник ждёт выгрузку" in requests[-1]
    elif scenario in {"gap", "revoked"}:
        assert len(requests) == 2 and "Участник ждёт выгрузку" not in requests[-1]
    elif scenario == "no_signal":
        assert len(requests) == 1 and "reading_map" in requests[0]
    for request in requests:
        payload: dict[str, object] = json.loads(request)
        if "allowed_citations" in payload:
            card: dict[str, object] = payload["evidence"][0]["data"]
            assert {"assignees", "assignees_complete", "deadline", "deadline_known"}.isdisjoint(card)
