"""Read saved public conversation projections with bounded, keyset-paginated history."""

import base64
from datetime import datetime
import json
import re

from sqlalchemy import String, and_, cast, func, or_, select

from assistant_api.core.errors import InvalidRequestError, NotFoundError
from assistant_api.models import NexusRun
from assistant_api.models.conversation_topics import TopicSourceRun
from assistant_api.services import matter_plan, operation_intake


_PRIVATE_FIELD = re.compile(
    r"secret|password|credential|authorization|token|api.?key|device.?key|private|cookie|signature|reasoning|instructions|prompt|request_text|request_json|headers|executed_call|provider|workflow|raw_|^internal|^api_flow$|^tools?$|^schemas?$|^components$|^api_operations$|^operation_index$|^model_request$|^memory_context$|^source_quote$",
    re.I,
)
_PRIVATE_TEXT = re.compile(
    r"(?i)\b(?:bearer\s+|sk-|sn_pat_|np_[a-f0-9-]+\.)[^\s，。；]+|(?:api[_ -]?key|password|secret|密码|密钥)\s*[:：=]\s*[^\s，。；]+|https?://api\.day\.app/[^\s，。；]+"
)
_INTERNAL_TOOLS = {
    "resolve_operation_definitions",
    "search_operations",
    "read_history_message",
    "recall_business_memory",
    "mutate_business_memory",
    "save_business_memory_fact",
    "read_submitted_markdown_section",
    "get_topic_catalog",
    "get_topic_context",
    "get_topic_history",
    "search_topic_archive",
    "search_conversation_history",
}


def scrub(value):
    """Strip private fields and credential literals from explicitly user-visible stored projections."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not _PRIVATE_FIELD.search(k)}
    if isinstance(value, list):
        return [scrub(entry) for entry in value]
    if isinstance(value, str):
        return _PRIVATE_TEXT.sub("〔已隐去凭据〕", value)
    return value


def public_turn(row):
    """Build internal evidence for validation. Apply the current owner's mask before model delivery."""
    context = row.context_json or {}
    flow = context.get("api_flow") or {}
    if (
        row.status != "succeeded"
        or row.purpose != matter_plan.PURPOSE
        or context.get("api_internal")
        or flow.get("trigger_source", "chat") != "chat"
    ):
        return None
    visible = operation_intake.response_for(row)
    if visible["outcome"] not in {"answer", "draft", "needs_clarification"}:
        return None
    pending = visible.get("pending_context") or {}
    output = {
        "source_run_id": row.local_run_id,
        "matter_id": visible.get("matter_id"),
        "user_message": context.get("text") or flow.get("text") or "",
        "assistant_reply": visible.get("answer") or visible.get("clarify") or "",
        "outcome": visible["outcome"],
        "business_receipts": [
            {k: v for k, v in entry.items() if k in {"receipt_id", "record_id", "label", "title", "at"}}
            for entry in pending.get("business_receipts", [])
            if isinstance(entry, dict)
        ],
    }
    if pending.get("cards"):
        output["cards"] = pending["cards"]
    if pending.get("choices"):
        output["choices"] = pending["choices"]
    result = pending.get("execution_result") or {}
    if (
        isinstance(result, dict)
        and result.get("status") == "succeeded"
        and result.get("operation_id")
        and result["operation_id"] not in _INTERNAL_TOOLS
        and result.get("data") is not None
    ):
        output["visible_result"] = result["data"]
    elif not pending.get("cards"):
        output["detail_notice"] = "当时未保存可供查阅的结果明细。"
    return scrub(output)


def owned_runs(user_id, matter_id=None):
    """Restrict candidate rows before pagination and before materializing any other account data."""
    flow = NexusRun.context_json["api_flow"]
    origin = flow["trigger_source"].as_string()
    query = select(NexusRun).where(
        NexusRun.user_id == user_id,
        NexusRun.purpose == matter_plan.PURPOSE,
        NexusRun.status == "succeeded",
        NexusRun.context_json["api_internal"].as_boolean().is_not(True),
        or_(origin.is_(None), origin == "chat"),
    )
    if matter_id:
        query = query.where(
            or_(
                flow["matter_id"].as_string() == matter_id,
                NexusRun.context_json["unified_intake_result"]["matter_id"].as_string() == matter_id,
            )
        )
    return query


def cursor_for(parts):
    """Encode the keyset position and original query, leaving authorization to the current request."""
    return (
        base64.urlsafe_b64encode(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def cursor_parts(cursor):
    """Reject malformed cursors with a public actionable error."""
    try:
        return json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise InvalidRequestError("invalid_history_cursor", "请从第一页重新查看。") from exc


async def history_page(
    db,
    user_id,
    *,
    topic_id=None,
    matter_id=None,
    source_run_id=None,
    query=None,
    entity_id=None,
    receipt_id=None,
    limit=5,
    cursor=None,
):
    """Redact owner-rejected preferences before matching visible text or splitting a long turn."""
    from assistant_api.services.memory_candidates import preference_masks
    query_key = [topic_id, matter_id, source_run_id, query, entity_id, receipt_id]
    stmt = owned_runs(user_id, matter_id)
    if topic_id:
        stmt = stmt.join(TopicSourceRun, TopicSourceRun.local_run_id == NexusRun.local_run_id).where(
            TopicSourceRun.topic_id == topic_id
        )
    if source_run_id:
        stmt = stmt.where(NexusRun.local_run_id == source_run_id)
    # Use the saved projection as a prefilter even for turns that have never been classified.
    # Match exact public identifiers below before exposing the row.
    flow = NexusRun.context_json["api_flow"]
    resolution = NexusRun.context_json["unified_intake_result"]
    for identifier in (entity_id, receipt_id):
        if identifier:
            stmt = stmt.where(
                or_(
                    func.instr(cast(flow["receipts"], String), identifier) > 0,
                    func.instr(cast(resolution, String), identifier) > 0,
                    flow["matter_id"].as_string() == identifier,
                )
            )
    if query:
        ctx = NexusRun.context_json
        stmt = stmt.where(
            or_(
                ctx["text"].as_string().contains(query, autoescape=True),
                NexusRun.result_json["final_text"].as_string().contains(query, autoescape=True),
                ctx["unified_intake_result"]["answer"].as_string().contains(query, autoescape=True),
            )
        )
    offset = 0
    if cursor:
        try:
            saved_key, stamp, identifier, offset = cursor_parts(cursor)
            stamp = datetime.fromisoformat(stamp)
            if (
                query_key != saved_key
                or type(offset) is not int
                or offset < 0
                or not isinstance(identifier, str)
            ):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError("invalid_history_cursor", "请从第一页重新查看。") from exc
        stmt = stmt.where(
            or_(
                NexusRun.created_at < stamp,
                and_(
                    NexusRun.created_at == stamp,
                    NexusRun.local_run_id <= identifier if offset else NexusRun.local_run_id < identifier,
                ),
            )
        )
    rows = list(
        await db.scalars(
            stmt.order_by(NexusRun.created_at.desc(), NexusRun.local_run_id.desc()).limit(limit + 1)
        )
    )
    if source_run_id and not rows and not cursor:
        raise NotFoundError()
    masks = await preference_masks(db, user_id, [row.local_run_id for row in rows[:limit]])
    items = []
    next_cursor = None
    for row in rows[:limit]:
        key = [query_key, row.created_at.isoformat(), row.local_run_id]
        next_cursor = cursor_for([*key, 0])
        turn = public_turn(row)
        if not turn:
            if source_run_id:
                raise NotFoundError()
            continue
        turn = masks[row.local_run_id].project(turn)
        receipts = turn["business_receipts"]
        if (
            entity_id
            and entity_id != turn["matter_id"]
            and not any(r.get("record_id") == entity_id for r in receipts)
        ):
            continue
        if receipt_id and not any(r.get("receipt_id") == receipt_id for r in receipts):
            continue
        serialized = json.dumps(turn, ensure_ascii=False, separators=(",", ":"))
        if query and query.casefold() not in serialized.casefold():
            offset = 0
            continue
        if len(serialized) > 3200:
            fragment = serialized[offset : offset + 3200]
            items.append(
                {
                    "source_run_id": row.local_run_id,
                    "fragment_format": "json_text",
                    "offset": offset,
                    "text": fragment,
                }
            )
            if offset + len(fragment) < len(serialized):
                return {"items": items, "next_cursor": cursor_for([*key, offset + len(fragment)])}
            offset = 0
        else:
            items.append(turn)
    return {"items": items, "next_cursor": next_cursor if len(rows) > limit else None}
