"""Check draft generation with a model double and the real reading and release gates."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest
from application.internal_note_graph import (
    InternalNote,
    NoteStatus,
    generate_internal_note,
)
from application.internal_note_model import InternalNoteModel
from application.model_port import ModelResponse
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
PROPOSAL: str = json.dumps({
    "approach": "status",
    "citations": [CARD.source],
}, ensure_ascii=False)
PLAN: str = json.dumps({
    "steps": [{"tool": ReadTool.COMMENTS, "start": DAY.isoformat(), "end": DAY.isoformat(), "limit": 2}],
})


@pytest.mark.parametrize(
    "scenario", ["complete", "gap", "no_signal", "invalid_plan", "shared", "revoked", "invented_date", "worded_date"],
)
def test_internal_note_delivery(scenario: str) -> None:
    """Exercise each source path; only shared evidence may reach the model or the card."""
    comments: Comments = Comments((Comment(DAY, "Участник ждёт выгрузку", "/mail/message/17"),))
    source: Mock = Mock()
    source.card.return_value = (ReadStatus.AVAILABLE, CARD)
    source.read_types.return_value = (ReadStatus.AVAILABLE, (ReadTool.CARD, ReadTool.COMMENTS))
    source.comments.return_value = (ReadStatus.AVAILABLE, Comments(()) if scenario in {"gap", "no_signal"} else comments)
    fresh: Mock = Mock(wraps=source)
    fresh.comments.return_value = source.comments.return_value
    if scenario == "revoked":
        fresh.comments.return_value = (ReadStatus.UNAVAILABLE, None)
    clock: Mock = Mock(return_value=0.0)
    run: TaskReadRun = TaskReadRun(
        TaskReadMap(source, scenario=ReadScenario.DRAFT), TaskReadTools(source),
        initial=((ReadStep(ReadTool.CARD), CARD),), clock=clock,
    )
    port: Mock = Mock()
    replies: tuple[str, ...] = (PROPOSAL,)
    if scenario in {"gap", "shared", "revoked"}:
        replies = ('{"need_data":true}', PLAN, PROPOSAL)
    if scenario == "shared":
        replies = (*replies[:-1], PROPOSAL.replace('"status"', '"verification"'))
    if scenario == "no_signal":
        replies = (PLAN,)
    if scenario == "invalid_plan":
        replies = ('{"need_data":true}', PLAN.replace(ReadTool.COMMENTS, "write_task"))
    if scenario == "invented_date":
        replies = (PROPOSAL.replace('"status"', '"Дедлайн изменён на 31 декабря"'),)
    if scenario == "worded_date":
        replies = (PROPOSAL.replace('"status"', '"Срок задачи перенесён на следующую пятницу"'),)
    remaining = iter(replies)

    def complete(_request: object) -> ModelResponse:
        """Simulate a model call that takes longer than the five-second read budget."""
        clock.return_value += 10.0
        return ModelResponse(next(remaining), "test-double")

    port.complete.side_effect = complete

    signal: RiskSignal | None = None if scenario == "no_signal" else RiskSignal(
        datetime(2026, 12, 11, tzinfo=UTC), "UTC", ("RR-01",), True, DAY, None,
    )
    result: InternalNote = generate_internal_note(
        model=InternalNoteModel(port, signal=signal), reading=run,
        release=TaskResultRelease(lambda: nullcontext(TaskReadTools(fresh))),
    )

    if scenario in {"revoked", "invented_date", "worded_date"}:
        assert result == InternalNote(NoteStatus.UNAVAILABLE if scenario == "revoked" else NoteStatus.FAILED)
    else:
        assert result.status is NoteStatus.READY and result.draft is not None
        assert result.draft.text.startswith("По задаче «Подготовить сверку» текущий дедлайн — 2026-12-10.")
        assert result.draft.text.count(".") == 4 and result.draft.text.endswith("?")
        if scenario in {"gap", "no_signal", "invalid_plan"}:
            assert "Причину сигнала пока не удалось уточнить" in result.draft.text
            assert result.draft.links == ()
        else:
            assert result.draft.links == (CARD.source,)
            assert ("Проверка результата может начаться позже" if scenario == "shared"
                    else "Последующие работы могут начаться позже") in result.draft.text
    if scenario in {"gap", "no_signal", "shared", "revoked"}:
        source.comments.assert_called_once_with(DAY, DAY, 2)
    elif scenario == "invalid_plan":
        source.comments.assert_not_called()
    else:
        source.read_types.assert_not_called()
    requests: list[str] = [item.args[0].messages[1].content for item in port.complete.call_args_list]
    assert all("Участник ждёт выгрузку" not in request for request in requests[:-1])
    if scenario == "shared":
        assert len(requests) == 3 and "Участник ждёт выгрузку" in requests[-1]
    elif scenario in {"gap", "revoked"}:
        assert len(requests) == 2 and "Участник ждёт выгрузку" not in requests[-1]
    elif scenario == "no_signal":
        assert len(requests) == 1 and "reading_map" in requests[0]
