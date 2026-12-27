"""Keep source permissions for history and exact fingerprints for live reads and legacy answers."""

from datetime import date
from hashlib import sha256
import json
import re

from .task_read_map import ReadTool
from .task_read_plan import AccessRefs, ReadStep, ReadingContext

type Evidence = tuple[ReadStep, str | AccessRefs]

MAX_EVIDENCE: int = 16
_DIGEST: re.Pattern[str] = re.compile(r"[0-9a-f]{64}")


def collect_evidence(
    context: ReadingContext, previous: tuple[Evidence, ...] = (), *, historical: bool = False,
) -> tuple[Evidence, ...]:
    """Bind a reply to current and inherited reads; collect_evidence(context) keeps no source text."""
    current: tuple[Evidence, ...] = tuple(
        (item.step, item.access if historical and item.access else sha256(item.encoded).hexdigest())
        for item in context.observations
    )
    combined: tuple[Evidence, ...] = tuple(dict.fromkeys((*current, *previous)))
    if not current or len(combined) > MAX_EVIDENCE:
        raise ValueError("Invalid dialogue evidence size")
    return combined


def encode_evidence(evidence: tuple[Evidence, ...]) -> str:
    """Encode checked replay metadata; decode_evidence(encode_evidence(evidence)) restores it."""
    if not 1 <= len(evidence) <= MAX_EVIDENCE:
        raise ValueError("Invalid dialogue evidence size")
    return json.dumps([2, [[step.tool.value, step.start.isoformat() if step.start else None,
                           step.end.isoformat() if step.end else None, step.limit, digest]
                          for step, digest in evidence]], separators=(",", ":"))


def _decode_refs(tool: ReadTool, raw: list[object]) -> AccessRefs:
    """Validate persisted field groups and positive IDs; e.g. _decode_refs(ReadTool.CARD, [['task', [9]]])."""
    allowed: dict[ReadTool, set[str]] = {
        ReadTool.CARD: {"task", "name", "state", "date_deadline", "user_ids", "user", "user_name"},
        ReadTool.DESCRIPTION: {"description"}, ReadTool.COMMENTS: {"comment"},
        ReadTool.HISTORY: {"tracking_stage", "tracking_state", "stage"}, ReadTool.WORKLOG: {"line", "unit"},
    }
    refs: dict[str, tuple[int, ...]] = {}
    for pair in raw:
        if (type(pair) is not list or len(pair) != 2 or type(pair[0]) is not str
                or pair[0] not in allowed[tool] or pair[0] in refs or type(pair[1]) is not list
                or not pair[1] or any(type(i) is not int or i <= 0 for i in pair[1])):
            raise ValueError("Invalid source reference")
        refs[pair[0]] = tuple(pair[1])
    if (not refs or (tool is ReadTool.CARD and "task" not in refs)
            or (tool is ReadTool.WORKLOG and set(refs) != {"line", "unit"})
            or (tool is ReadTool.HISTORY and ("stage" in refs) != ("tracking_stage" in refs))):
        raise ValueError("Incomplete source references")
    return tuple(refs.items())


def decode_evidence(payload: str) -> tuple[Evidence, ...]:
    """Validate persisted replay metadata; decode_evidence('[]') raises ValueError."""
    if type(payload) is not str or len(payload) > 32 * 1024:
        raise ValueError("Invalid dialogue evidence")
    raw: object = json.loads(payload)
    if (type(raw) is not list or len(raw) != 2 or type(raw[0]) is not int or raw[0] not in (1, 2)
            or type(raw[1]) is not list or not 1 <= len(raw[1]) <= MAX_EVIDENCE):
        raise ValueError("Invalid dialogue evidence")
    result: list[Evidence] = []
    for item in raw[1]:
        if type(item) is not list or len(item) != 5:
            raise ValueError("Invalid dialogue evidence row")
        tool, start, end, limit, digest = item
        if (type(tool) is not str or (start is not None and type(start) is not str)
                or (end is not None and type(end) is not str) or (limit is not None and type(limit) is not int)
                or not ((type(digest) is str and _DIGEST.fullmatch(digest))
                        or (raw[0] == 2 and type(digest) is list))):
            raise ValueError("Invalid dialogue evidence row")
        step: ReadStep = ReadStep(ReadTool(tool), date.fromisoformat(start) if start is not None else None,
                                  date.fromisoformat(end) if end is not None else None, limit).checked()
        result.append((step, _decode_refs(step.tool, digest) if isinstance(digest, list) else digest))
    return tuple(result)
