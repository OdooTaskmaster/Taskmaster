"""Exercise model proposals without contacting a provider or running tools."""

from datetime import UTC, date, datetime
import json
from unittest.mock import Mock

import pytest

from application.dialogue_provenance import Evidence, collect_evidence
from application.errors import ErrorCategory
from application.model_port import ModelFailure, ModelResponse
from application.risk_analysis_model import HistoryTurn, RiskAnalysisModel
from application.risk_analysis_signal import RiskSignal
from application.task_read_map import ReadBranch, ReadScenario, ReadTool, TaskReadingMap
from application.task_read_plan import ReadingContext, ReadObservation, ReadStep
from application.task_result_release import ModelDraft

_CONTEXT: ReadingContext = ReadingContext((ReadObservation(
    ReadStep(ReadTool.CARD), b'{"data":{"source":"/odoo/project.task/7"}}',
    (("/odoo/project.task/7", "/odoo/project.task/7"),),
),))
_MAP: TaskReadingMap = TaskReadingMap(ReadScenario.RISK_ANALYSIS, (
    ReadBranch(ReadTool.COMMENTS, ("start", "end", "limit"), max_period_days=7, max_fragments=3),
))


def test_assessment_only_sends_admitted_evidence() -> None:
    """Check that initial assessment sends no reading map or server scope."""
    model: Mock = Mock()
    model.complete.return_value = ModelResponse('{"need_data":true}', "synthetic")
    adapter: RiskAnalysisModel = RiskAnalysisModel(model)
    assert adapter.assess("Explain this risk", _CONTEXT) is None
    request = model.complete.call_args.args[0]
    assert [message.role for message in request.messages] == ["system", "user"]
    assert json.loads(request.messages[1].content) == {
        "question": "Explain this risk", "evidence": json.loads(_CONTEXT.model_json),
    }
    assert request.max_tokens == 1024
    with pytest.raises(ValueError):
        adapter.assess("Explain this risk", _CONTEXT, final=True)


def test_assessment_returns_draft_not_an_authorized_result() -> None:
    """Keep model text and citation keys as a draft for the release gate."""
    model: Mock = Mock()
    model.complete.return_value = ModelResponse('{"text":"A possible cause","citations":["/odoo/project.task/7"]}', "synthetic")
    assert RiskAnalysisModel(model).assess("", _CONTEXT) == ModelDraft("A possible cause", ("/odoo/project.task/7",))


def test_saved_signal_is_separate_from_current_evidence() -> None:
    """Send historically observed data separately without inventing current values."""
    model: Mock = Mock()
    model.complete.return_value = ModelResponse('{"need_data":true}', "synthetic")
    signal: RiskSignal = RiskSignal(datetime(2026, 11, 27, tzinfo=UTC), "Asia/Tokyo", ("RR-01",), True,
                                    date(2026, 11, 26), None)
    assert RiskAnalysisModel(model, signal=signal).assess("", _CONTEXT) is None
    payload = json.loads(model.complete.call_args.args[0].messages[1].content)
    assert payload["signal_at_check"]["deadline"] == "2026-11-26"
    assert payload["signal_at_check"]["rules"] == ["RR-01"]
    assert payload["evidence"] == json.loads(_CONTEXT.model_json)


def test_plan_accepts_only_typed_branch_arguments() -> None:
    """Parse an in-scope request into a read step without executing it."""
    model: Mock = Mock()
    model.complete.return_value = ModelResponse(
        '{"steps":[{"tool":"read_task_comments","start":"2026-11-24","end":"2026-11-27","limit":2}]}', "synthetic",
    )
    assert RiskAnalysisModel(model).plan("", _CONTEXT, _MAP) == (
        ReadStep(ReadTool.COMMENTS, date(2026, 11, 24), date(2026, 11, 27), 2),
    )


@pytest.mark.parametrize("configured", [True, False])
def test_model_keeps_newest_fitting_history_and_its_provenance(configured: bool) -> None:
    """Trim entire old turns on a known budget or a structured rejection from the model."""
    old: Evidence = (ReadStep(ReadTool.DESCRIPTION), "a" * 64)
    new: Evidence = (ReadStep(ReadTool.CARD), "b" * 64)
    model: Mock = Mock()
    response: ModelResponse = ModelResponse('{"need_data":true}', "synthetic")
    model.complete.side_effect = [response] if configured else [ModelFailure(ErrorCategory.CONTEXT_LENGTH), response]
    authorized: Mock = Mock(return_value=True)
    adapter: RiskAnalysisModel = RiskAnalysisModel(
        model, history=(HistoryTurn("Старый", "я" * 3000, (old,)), HistoryTurn("Новый", "Ответ", (new,)),
                        HistoryTurn("Прерванный", None)),
        inputs_allowed=authorized, context_tokens=2500 if configured else None,
    )
    assert adapter.assess("Теперь?", _CONTEXT) is None
    assert model.complete.call_count == (1 if configured else 2)
    assert authorized.call_args.args == (collect_evidence(_CONTEXT, (new,)),)
    assert adapter.used_history_evidence == (new,)
    payload = json.loads(model.complete.call_args.args[0].messages[1].content)
    assert payload["question"] == "Теперь?"
    assert payload["evidence"] == json.loads(_CONTEXT.model_json)
    assert payload["dialogue"] == [["Новый", "Ответ"], ["Прерванный", None]]


def test_context_retry_does_not_send_history_after_revocation() -> None:
    """Recheck authorization before sending a smaller context to the provider."""
    model: Mock = Mock()
    model.complete.side_effect = ModelFailure(ErrorCategory.CONTEXT_LENGTH)
    adapter: RiskAnalysisModel = RiskAnalysisModel(
        model, history=(HistoryTurn("First", None), HistoryTurn("Second", None)),
        inputs_allowed=Mock(side_effect=[True, False]),
    )
    with pytest.raises(ValueError):
        adapter.assess("Continue?", _CONTEXT)
    model.complete.assert_called_once()


def test_history_with_eight_sources_fits_a_card_only_request() -> None:
    """Keep the newest exchange when its evidence fits alongside the actual card read."""
    new: tuple[Evidence, ...] = tuple(
        (ReadStep(ReadTool.CARD), f"{index:064x}") for index in range(8)
    )
    model: Mock = Mock()
    model.complete.return_value = ModelResponse('{"text":"Answer","citations":[]}', "synthetic")
    adapter: RiskAnalysisModel = RiskAnalysisModel(
        model, history=(HistoryTurn("Newest", "Prior answer", new),), inputs_allowed=Mock(return_value=True),
        context_tokens=10_000,
    )
    assert adapter.assess("Continue?", _CONTEXT) == ModelDraft("Answer", ())
    assert json.loads(model.complete.call_args.args[0].messages[1].content)["dialogue"] == [["Newest", "Prior answer"]]
    assert adapter.used_history_evidence == new


@pytest.mark.parametrize("body", [
    '{"steps":[{"tool":"read_task_card"}]}',
    '{"steps":[{"tool":"read_task_comments","project_id":88}]}',
    '{"steps":[{"tool":"read_task_comments","start":"2026-11-24","end":"2026-11-27","limit":true}]}',
    '{"steps":[{"tool":"read_task_comments","start":"2026-11-24","end":"2026-11-27","limit":4}]}',
    '{"steps":[],"steps":[]}',
])
def test_bad_plan_is_not_forwarded(body: str) -> None:
    """Reject readers, arguments or responses outside the proposal contract."""
    model: Mock = Mock()
    model.complete.return_value = ModelResponse(body, "synthetic")
    with pytest.raises(ValueError):
        RiskAnalysisModel(model).plan("", _CONTEXT, _MAP)
