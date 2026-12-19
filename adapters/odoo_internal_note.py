"""Authorize a draft against the internal readers of one Odoo task."""

# ruff: noqa: TID252 -- Resolve core imports within the installed Odoo add-on.

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import replace
from datetime import date, tzinfo
from typing import TYPE_CHECKING

from ..application.background_operations import ExecutionDenied
from ..application.internal_note_graph import (
    InternalNote,
    NoteStatus,
    generate_internal_note,
)
from ..application.internal_note_model import InternalNoteModel
from ..application.model_port import ModelPort
from ..application.risk_analysis_signal import RiskSignal
from ..application.risk_summary import SummaryRow
from ..application.summary_store import SavedSummary, SummaryStore
from ..application.task_read_map import ReadScenario, ReadTool, TaskReadMap
from ..application.task_read_plan import ReadBudget, ReadStep, TaskReadRun
from ..application.task_read_tools import (
    COMMENTS_LIMIT,
    Comment,
    Comments,
    History,
    ReadStatus,
    TaskCard,
    TaskReadTools,
    Worklog,
)
from ..application.task_result_release import TaskResultRelease
from .odoo_background import _recipient_environment
from .odoo_risk_analysis import _project_timezone, _UnavailableSource
from .odoo_summary_access import can_read_summary
from .odoo_task_tools import OdooTaskSource

if TYPE_CHECKING:
    from odoo.api import Environment

# Fail closed when the complete set cannot be checked within pilot limits.
_MAX_INTERNAL_USERS: int = 200
INTERNAL_NOTE_SUBTYPE: str = "mail.mt_note"


class _AudienceSource:
    """Read projections common to a manager and the internal audience of one task."""

    def __init__(self, manager: OdooTaskSource, readers: tuple["Environment", ...], *,
                 project_id: int, task_id: int, timezone: tzinfo) -> None:
        """Bind the primary reader and each ordinary audience reader for this transaction."""
        self._manager: OdooTaskSource = manager
        self._readers: tuple[Environment, ...] = readers
        self._project_id: int = project_id
        self._task_id: int = task_id
        self._sources: tuple[OdooTaskSource, ...] = tuple(
            OdooTaskSource(reader, project_id=project_id, task_id=task_id, timezone=timezone)
            for reader in readers
        )

    def _shared[T](self, read: Callable[[OdooTaskSource], tuple[ReadStatus, T | None]],
                   empty: T) -> tuple[ReadStatus, T | None]:
        """Return a projection only if each reader sees the same normalized result."""
        original: tuple[ReadStatus, T | None] = read(self._manager)
        if original[0] is not ReadStatus.AVAILABLE or all(read(source) == original for source in self._sources):
            return original
        return ReadStatus.AVAILABLE, empty

    def _fields(self, model: str, fields: tuple[str, ...]) -> set[str]:
        """Return field permissions shared by all potential readers; read no field values."""
        shared: set[str] = set(fields)
        for reader in self._readers:
            records = reader[model]
            if not records.has_access("read"):
                return set()
            shared.intersection_update(records.fields_get(allfields=fields, attributes=("type",)))
        return shared

    def read_types(self) -> tuple[ReadStatus, tuple[ReadTool, ...] | None]:
        """Intersect capability metadata without reading source rows."""
        status, tools = self._manager.read_types()
        if status is not ReadStatus.AVAILABLE or tools is None:
            return status, None
        common: set[ReadTool] = set(tools)
        for source in self._sources:
            status, permitted = source.read_types()
            if status is not ReadStatus.AVAILABLE or permitted is None:
                return status, None
            common.intersection_update(permitted)
        if ReadTool.DESCRIPTION in tools and "description" in self._fields("project.task", ("description",)):
            common.add(ReadTool.DESCRIPTION)
        if ReadTool.COMMENTS in tools and self._fields("mail.message", ("body", "date")) == {"body", "date"}:
            common.add(ReadTool.COMMENTS)
        return ReadStatus.AVAILABLE, tuple(tool for tool in tools if tool in common)

    def card(self) -> tuple[ReadStatus, TaskCard | None]:
        """Keep shared card facts and omit assignments from model context."""
        status, card = self._manager.card()
        if status is not ReadStatus.AVAILABLE or card is None:
            return status, None
        fields: set[str] = self._fields("project.task", ("name", "state", "date_deadline"))
        if not card.name or "name" not in fields or any(
            not reader["project.project"].browse(self._project_id).has_access("read")
            for reader in self._readers
        ):
            return ReadStatus.UNAVAILABLE, None
        deadline_known: bool = card.deadline_known and "date_deadline" in fields
        return ReadStatus.AVAILABLE, replace(
            card, state=card.state if "state" in fields else None, deadline=card.deadline if deadline_known else None,
            deadline_known=deadline_known, assignees=None, assignees_complete=False,
        )

    def description(self) -> tuple[ReadStatus, str | None, str | None]:
        """Return the shared description or no evidence."""
        if "description" not in self._fields("project.task", ("description",)):
            return ReadStatus.UNAVAILABLE, None, None
        return self._manager.description()

    def history(self, start: date, end: date) -> tuple[ReadStatus, History | None]:
        """Return shared stage history or no evidence for the supplied dates."""
        return self._shared(lambda source: source.history(start, end), History((), complete=False))

    def comments(self, start: date, end: date, limit: int) -> tuple[ReadStatus, Comments | None]:
        """Intersect comment fragments without reporting how many were omitted."""
        status, comments = self._manager.comments(start, end, COMMENTS_LIMIT)
        if status is not ReadStatus.AVAILABLE or comments is None:
            return status, None
        if self._fields("mail.message", ("body", "date")) != {"body", "date"}:
            return ReadStatus.UNAVAILABLE, None
        fragments: dict[int, Comment] = {
            int(item.source.removeprefix("/mail/message/")): item for item in comments.fragments
        }
        common: set[int] = set(fragments)
        for reader in self._readers:
            if not common:
                break
            visible = reader["mail.message"].search([
                ("model", "=", "project.task"), ("res_id", "=", self._task_id), ("id", "in", sorted(common)),
            ])
            common.intersection_update(visible.ids)
        shared: tuple[Comment, ...] = tuple(item for uid, item in fragments.items() if uid in common)
        # The manager's truncation flag could reveal that hidden comments exist.
        # The shared window always remains incomplete.
        return ReadStatus.AVAILABLE, Comments(shared[:limit], truncated=len(shared) > limit)

    def worklog(self, start: date, end: date) -> tuple[ReadStatus, Worklog | None]:
        """Return shared worklog data without revealing unshared aggregates."""
        return self._shared(
            lambda source: source.worklog(start, end),
            Worklog((), (), period_start=start, period_end=end),
        )


def _internal_readers(env: "Environment", task_id: int, recipient_id: int) -> tuple["Environment", ...]:
    """Enumerate internal task readers without elevating any task or source read."""
    from odoo import SUPERUSER_ID  # noqa: PLC0415

    subtype = env.ref(INTERNAL_NOTE_SUBTYPE)
    if not subtype.internal:
        raise ExecutionDenied()
    # A normal user search could hide accounts or the partner links that grant message access.
    users = env["res.users"].sudo().search(
        [("active", "=", True), ("share", "=", False), ("id", "!=", SUPERUSER_ID)],
        order="id", limit=_MAX_INTERNAL_USERS + 1,
    )
    if len(users) > _MAX_INTERNAL_USERS:
        raise ExecutionDenied()
    partner_ids: set[int] = set(users.filtered_domain(
        [("id", "in", [env.uid, recipient_id])],
    ).partner_id.ids)
    result: list[Environment] = []
    for user_id in users.ids:
        reader: Environment = env(user=user_id, context={}, su=False)
        can_read_task: bool = reader["project.task"].browse(task_id).has_access("read")
        if can_read_task:
            result.append(reader)
        elif reader.user.partner_id.id in partner_ids:
            # Odoo can let another login on the same partner read the note independently of the task.
            raise ExecutionDenied()
    return tuple(result)


def draft_internal_note(
    env: "Environment", store: SummaryStore, port: ModelPort, *,
    snapshot: SavedSummary, row: SummaryRow, recipient_id: int, budget: ReadBudget,
) -> InternalNote:
    """Check a saved risk and its assignee, then build a fresh audience-scoped note.

    The publisher must use an internal note and may explicitly notify only the
    selected internal assignee (no follower notifications).
    Example: draft_internal_note(env, store, port, snapshot=saved, row=row,
    recipient_id=7, budget=ReadBudget()) returns plain text and separate links.
    """
    from odoo.exceptions import AccessError, MissingError  # noqa: PLC0415

    if env.su or env.uid != snapshot.recipient_id or type(recipient_id) is not int or recipient_id <= 0:
        return InternalNote(NoteStatus.UNAVAILABLE)
    companies: tuple[int, ...] = tuple(env.companies.ids)
    database: str = env.cr.dbname
    project_id: int = snapshot.project_id
    task_id: int = row.task_id
    timezone: tzinfo = _project_timezone(snapshot)

    @contextmanager
    def open_source() -> Iterator[_AudienceSource]:
        """Rebuild the entire audience, assignment and saved-signal check in a fresh view."""
        with _recipient_environment(env, database, env.uid, companies) as manager:
            saved: SavedSummary | None = store.get_summary(
                snapshot.result_id, project_id=project_id, recipient_id=manager.uid,
                authorize=lambda item: can_read_summary(manager, item),
            )
            if saved != snapshot or row not in snapshot.summary.rows:
                raise ExecutionDenied()
            if not manager.user.has_group("project.group_project_manager"):
                raise ExecutionDenied()
            primary: OdooTaskSource = OdooTaskSource(
                manager, project_id=project_id, task_id=task_id, timezone=timezone,
            )
            status, card = primary.card()
            if status is not ReadStatus.AVAILABLE or card is None or not any(
                assignee.user_id == recipient_id for assignee in (card.assignees or ())
            ):
                raise ExecutionDenied()
            readers: tuple[Environment, ...] = _internal_readers(manager, task_id, recipient_id)
            recipient: Environment | None = next((reader for reader in readers if reader.uid == recipient_id), None)
            if recipient is None or OdooTaskSource(
                recipient, project_id=project_id, task_id=task_id, timezone=timezone,
            ).card()[0] is not ReadStatus.AVAILABLE:
                raise ExecutionDenied()
            yield _AudienceSource(primary, readers, project_id=project_id, task_id=task_id, timezone=timezone)

    @contextmanager
    def fresh_tools() -> Iterator[TaskReadTools]:
        """Recheck rights and evidence with the same audience policy used for the first read."""
        with ExitStack() as stack:
            try:
                source: _AudienceSource = stack.enter_context(open_source())
            except ExecutionDenied:
                yield TaskReadTools(_UnavailableSource())
            else:
                yield TaskReadTools(source)

    try:
        with open_source() as source:
            tools: TaskReadTools = TaskReadTools(source)
            status, card = tools.read_task_card()
        if status is not ReadStatus.AVAILABLE or card is None:
            return InternalNote(NoteStatus.UNAVAILABLE if status is ReadStatus.UNAVAILABLE else NoteStatus.FAILED)
        # Historical deadline risk is the only saved reason whose basis can be
        # represented here without reusing manager-only activity or assignments.
        signal: RiskSignal | None = None
        if card.state is not None and card.deadline_known and row.deadline == card.deadline:
            historical: RiskSignal = RiskSignal.from_saved(snapshot, row)
            if "RR-01" in historical.rules:
                signal = replace(historical, rules=("RR-01",))

        # Each additional read gets a new audience snapshot, not a cursor kept
        # open across calls to the external model.
        source = _FreshAudienceSource(open_source)
        reading: TaskReadRun = TaskReadRun(
            TaskReadMap(source, scenario=ReadScenario.DRAFT),
            TaskReadTools(source), budget=budget, initial=((ReadStep(ReadTool.CARD), card),),
        )
        return generate_internal_note(
            model=InternalNoteModel(port, signal=signal), reading=reading, release=TaskResultRelease(fresh_tools),
        )
    except (ExecutionDenied, AccessError, MissingError):
        return InternalNote(NoteStatus.UNAVAILABLE)


class _FreshAudienceSource:
    """Read one audience projection at a time in a transaction closed before any model call."""

    def __init__(self, open_source: Callable[[], AbstractContextManager[_AudienceSource]]) -> None:
        """Bind the source factory; _FreshAudienceSource(open_source) performs no I/O."""
        self._open_source: Callable[[], AbstractContextManager[_AudienceSource]] = open_source

    def _read[T](self, read: Callable[[_AudienceSource], T], unavailable: T) -> T:
        """Read in one fresh snapshot or give a sanitized denial."""
        try:
            with self._open_source() as source:
                return read(source)
        except ExecutionDenied:
            return unavailable

    def read_types(self) -> tuple[ReadStatus, tuple[ReadTool, ...] | None]:
        """Return currently shared tool types."""
        return self._read(_AudienceSource.read_types, (ReadStatus.UNAVAILABLE, None))

    def card(self) -> tuple[ReadStatus, TaskCard | None]:
        """Return the currently shared card."""
        return self._read(_AudienceSource.card, (ReadStatus.UNAVAILABLE, None))

    def description(self) -> tuple[ReadStatus, str | None, str | None]:
        """Return the currently shared description."""
        return self._read(_AudienceSource.description, (ReadStatus.UNAVAILABLE, None, None))

    def history(self, start: date, end: date) -> tuple[ReadStatus, History | None]:
        """Return shared history for the supplied dates."""
        return self._read(lambda source: source.history(start, end), (ReadStatus.UNAVAILABLE, None))

    def comments(self, start: date, end: date, limit: int) -> tuple[ReadStatus, Comments | None]:
        """Return shared fragments for the supplied dates and limit."""
        return self._read(lambda source: source.comments(start, end, limit), (ReadStatus.UNAVAILABLE, None))

    def worklog(self, start: date, end: date) -> tuple[ReadStatus, Worklog | None]:
        """Return shared worklog data for the supplied dates."""
        return self._read(lambda source: source.worklog(start, end), (ReadStatus.UNAVAILABLE, None))
