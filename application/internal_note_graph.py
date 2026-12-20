"""Prepare a read-only internal note with a separate LangGraph workflow."""

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Literal, TypedDict

from .audit import LOGGER_NAME
from .internal_note_model import InternalNoteModel
from .model_port import ModelFailure
from .project_time import display_date
from .task_read_map import ReadTool, TaskReadingMap
from .task_read_plan import (
    PlanResult,
    ReadingContext,
    ReadObservation,
    ReadRunStatus,
    ReadStep,
    TaskReadRun,
)
from .task_result_release import (
    ModelDraft,
    ReleasedResult,
    ReleaseStatus,
    TaskResultRelease,
)


class NoteStatus(StrEnum):
    """Distinguish a released proposal from inaccessible scope or failure."""

    READY = "ready"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class InternalNote:
    """Carry released plain text and separate sources; e.g. InternalNote(NoteStatus.UNAVAILABLE)."""

    status: NoteStatus
    draft: ReleasedResult | None = None


class _State(TypedDict, total=False):
    """Carry only the branch, proposal and outcome for one in-memory invocation."""

    branch: Literal["read", "verify", "stop"]
    draft: ModelDraft
    result: InternalNote


def _heading(context: ReadingContext) -> str:
    """Render a verified task title and exact current deadline in one sentence."""
    item: ReadObservation = next(item for item in context.observations if item.step.tool is ReadTool.CARD)
    card: dict[str, object] = json.loads(item.encoded)["data"]
    title: object = card["name"]
    if not isinstance(title, str) or not title.strip():
        message: str = "Task title unavailable"
        raise ValueError(message)
    raw_deadline: object = card["deadline"]
    deadline: str
    if not card["deadline_known"]:
        deadline = "неизвестен"
    elif raw_deadline is None:
        deadline = "не задан"
    elif isinstance(raw_deadline, str):
        deadline = display_date(
            datetime.fromisoformat(raw_deadline) if "T" in raw_deadline else date.fromisoformat(raw_deadline),
        )
    else:
        problem: str = "Invalid task deadline"
        raise ValueError(problem)
    return f"По задаче «{' '.join(title.split())}» текущий дедлайн — {deadline}."


def _run(model: InternalNoteModel, reading: TaskReadRun, release: TaskResultRelease) -> InternalNote:
    """Run a bound draft; _run(model, reading, release) never creates Odoo records."""
    from langgraph.graph import END, START, StateGraph  # noqa: PLC0415
    from langsmith import tracing_context  # noqa: PLC0415

    def stop(status: NoteStatus) -> _State:
        """End without text or sources when the status is unavailable or failed."""
        return {"branch": "stop", "result": InternalNote(status)}

    def assess(_state: _State) -> _State:
        """Offer initial evidence; select the read branch only when the model needs it."""
        context: ReadingContext | None = reading.context
        if context is None or not context.observations:
            return stop(NoteStatus.UNAVAILABLE)
        if release.check(ModelDraft("Проверка оснований", ()), context)[0] is not ReleaseStatus.RELEASED:
            return stop(NoteStatus.UNAVAILABLE)
        with reading.outside_read_budget():
            draft: ModelDraft | None = model.propose(context, _heading(context))
        return {"branch": "read"} if draft is None else {"branch": "verify", "draft": draft}

    def read(_state: _State) -> _State:
        """Plan once, then draft with any remaining unknowns spelled out."""
        context: ReadingContext | None = reading.context
        status: ReadRunStatus
        reading_map: TaskReadingMap | None
        status, reading_map = reading.prepare()
        if status is ReadRunStatus.UNAVAILABLE or context is None:
            return stop(NoteStatus.UNAVAILABLE)
        if status is ReadRunStatus.FAILED:
            return stop(NoteStatus.FAILED)
        if release.check(ModelDraft("Проверка оснований", ()), context)[0] is not ReleaseStatus.RELEASED:
            return stop(NoteStatus.UNAVAILABLE)
        initial: ReadingContext = context
        if reading_map is not None and reading_map.branches:
            steps: tuple[ReadStep, ...]
            try:
                with reading.outside_read_budget():
                    steps = model.plan(context, reading_map)
            except ValueError:
                # A malformed proposal cannot authorize a read; report the original gap.
                steps = ()
            result: PlanResult = reading.execute(steps)
            if result.status is ReadRunStatus.FAILED:
                return stop(NoteStatus.FAILED)
            if result.context is not None:
                context = result.context
        heading: str = _heading(context)
        if context != initial:
            if release.check(ModelDraft("Проверка оснований", ()), context)[0] is not ReleaseStatus.RELEASED:
                return stop(NoteStatus.UNAVAILABLE)
            draft: ModelDraft | None = model.propose(context, heading, final=True)
            if draft is not None:
                return {"branch": "verify", "draft": draft}
        gap: ModelDraft = ModelDraft(
            f"{heading} Причину сигнала пока не удалось уточнить. "
            "Без уточнения может быть трудно оценить риск для выполнения задачи. "
            "Пожалуйста, сообщите актуальный статус до конца рабочего дня. "
            "Есть ли препятствие для следующего шага?",
            (),
        )
        return {"branch": "verify", "draft": gap}

    def verify(state: _State) -> _State:
        """Release the note only while every model input still passes the fresh check."""
        status, output = release.check(state["draft"], reading.context)
        if status is ReleaseStatus.RELEASED and output is not None:
            return {"result": InternalNote(NoteStatus.READY, output)}
        return stop(NoteStatus.UNAVAILABLE if status is ReleaseStatus.UNAVAILABLE else NoteStatus.FAILED)

    def route(state: _State) -> Literal["read", "verify", "stop"]:
        """Return the server-selected next node."""
        return state["branch"]

    graph = StateGraph(_State)
    graph.add_node("assess", assess)
    graph.add_node("read", read)
    graph.add_node("verify", verify)
    graph.add_edge(START, "assess")
    graph.add_conditional_edges("assess", route, {"read": "read", "verify": "verify", "stop": END})
    graph.add_conditional_edges("read", route, {"verify": "verify", "stop": END})
    graph.add_edge("verify", END)
    with tracing_context(enabled=False, parent=False):
        return graph.compile().invoke({"branch": "stop"})["result"]


def generate_internal_note(*, model: InternalNoteModel, reading: TaskReadRun,
                           release: TaskResultRelease) -> InternalNote:
    """Generate and verify a note from audience-scoped tools supplied by the server.

    Example: generate_internal_note(model=writer, reading=run, release=gate).
    """
    result: InternalNote
    try:
        result = _run(model, reading, release)
    except (ImportError, ModelFailure, ValueError, UnicodeError, RecursionError, StopIteration):
        result = InternalNote(NoteStatus.FAILED)
    logging.getLogger(LOGGER_NAME).info("internal_note_generation status=%s", result.status)
    return result
