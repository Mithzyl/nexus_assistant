"""Read-only, account-scoped discovery and paging for saved conversations."""

import json
from fastapi import APIRouter, Query, Request

from assistant_api.core.deps import CurrentUser, DatabaseSession
from assistant_api.core.errors import NotFoundError
from assistant_api.services import conversation_history, conversation_topics, operation_intake

router = APIRouter(prefix="/api/v1", tags=["conversation-topics"])
_READ = {"x-assistant": {"effect": "read"}}
_CATALOG = {"get_topic_catalog", "search_topic_archive"}
_HISTORY = {"get_topic_history", "search_conversation_history"}


def _grant_references(targets, node):
    """Grant only public business identifiers actually supplied in this task or an authorized page."""
    if isinstance(node, list):
        for entry in node:
            _grant_references(targets, entry)
    if isinstance(node, dict):
        for name, value in node.items():
            if name == "receipt_id" and isinstance(value, str):
                targets["receipts"].add(value)
            if name in {
                "record_id",
                "matter_id",
                "schedule_id",
                "todo_id",
                "draft_id",
                "reminder_id",
            } and isinstance(value, str):
                targets["entities"].add(value)
            if isinstance(value, (dict, list)):
                _grant_references(targets, value)


async def _grants(db, user_id, request):
    """Rebuild grants only from the actual first payload and successful reads in this task."""
    execution_id = request.scope.get("assistant_execution_run_id")
    if not execution_id:
        return None
    row = await operation_intake.get_conversation_run(db, user_id, execution_id)
    if not row:
        raise NotFoundError()
    try:
        payload = json.loads(row.request_text)
    except (ValueError, TypeError):
        raise NotFoundError() from None
    if not isinstance(payload, dict):
        raise NotFoundError()
    flow = (row.context_json or {}).get("api_flow") or {}
    grants = {
        "matter_id": flow.get("matter_id"),
        "topics": set(),
        "sources": set(),
        "cursors": set(),
        "receipts": set(),
        "entities": set(),
    }
    for topic in payload.get("topic_catalog") or []:
        grants["topics"].add(topic.get("topic_id"))
    grants["initial_topics"] = grants["topics"].copy()
    for entry in [
        *(payload.get("history") or []),
        *(payload.get("p0") or []),
        payload.get("pending_reply") or {},
    ]:
        grants["sources"].add(entry.get("source_run_id"))
        _grant_references(grants, entry)
    for receipt in flow.get("receipts", []):
        operation = receipt.get("operation_id")
        if receipt.get("status") == "succeeded":
            _grant_references(grants, receipt.get("business_receipts", []))
        if operation not in _CATALOG | _HISTORY or receipt.get("status") != "succeeded":
            continue
        page = receipt.get("data") or {}
        _grant_references(grants, page.get("items", []))
        key = "topic_id" if operation in _CATALOG else "source_run_id"
        targets = grants["topics" if operation in _CATALOG else "sources"]
        targets.update(item.get(key) for item in page.get("items", []) if isinstance(item, dict))
        if page.get("next_cursor"):
            grants["cursors"].add((operation, page["next_cursor"]))
    return grants


def _check_grant(grants, field, value):
    """Mask denied and absent sources alike; interactive owner routes still check all ownership."""
    if grants is not None and value not in grants[field]:
        raise NotFoundError()


async def _catalog(db, user_id, request, query, cursor, limit, archived):
    """Return the next authorized discovery page in the task's original matter."""
    grants = await _grants(db, user_id, request)
    if cursor:
        _check_grant(grants, "cursors", ("search_topic_archive" if archived else "get_topic_catalog", cursor))
    return await conversation_topics.catalog_page(
        db,
        user_id,
        matter_id=(grants or {}).get("matter_id"),
        initial_ids=(grants or {}).get("initial_topics", ()),
        archived=archived,
        query=query,
        limit=limit,
        cursor=cursor,
    )


@router.get(
    "/conversation-topics",
    operation_id="get_topic_catalog",
    summary="分页读取当前可见的话题目录",
    description="需要其他话题时翻页查找。返回话题编号、名称、范围与别名。",
    openapi_extra=_READ,
)
async def catalog(
    request: Request,
    db: DatabaseSession,
    user: CurrentUser,
    query: str | None = Query(None, max_length=160),
    limit: int = Query(12, ge=1, le=12),
    cursor: str | None = Query(None, max_length=1200),
):
    """List owned active topics, optionally limited by saved title, scope or alias."""
    return await _catalog(db, user.user_id, request, query, cursor, limit, False)


@router.get(
    "/conversation-topics/archive",
    operation_id="search_topic_archive",
    summary="搜索已归档的话题",
    description="翻阅旧话题只读取历史，不能恢复或变更原事项。",
    openapi_extra=_READ,
)
async def archive(
    request: Request,
    db: DatabaseSession,
    user: CurrentUser,
    query: str | None = Query(None, max_length=160),
    limit: int = Query(12, ge=1, le=12),
    cursor: str | None = Query(None, max_length=1200),
):
    """Read archived topics without changing discussion activity or matter status."""
    return await _catalog(db, user.user_id, request, query, cursor, limit, True)


@router.get(
    "/conversation-topics/{topic_id}",
    operation_id="get_topic_context",
    summary="读取话题当前摘要",
    description="使用本次目录或搜索返回的编号。精确价格或当时的答复请读取话题历史。",
    openapi_extra=_READ,
)
async def context(topic_id: str, request: Request, db: DatabaseSession, user: CurrentUser):
    """Expand only an owned topic already supplied to the model."""
    grants = await _grants(db, user.user_id, request)
    _check_grant(grants, "topics", topic_id)
    topic = await conversation_topics.topic_context(db, user.user_id, topic_id)
    if (grants or {}).get("matter_id") and topic["matter_id"] != grants["matter_id"]:
        raise NotFoundError()
    return topic


async def _history(
    db, user_id, request, topic_id, source_run_id, query, limit, cursor, entity_id, receipt_id
):
    """Check both original run/matter grants and page continuity before returning saved evidence."""
    grants = await _grants(db, user_id, request)
    matter_id = (grants or {}).get("matter_id")
    if topic_id:
        _check_grant(grants, "topics", topic_id)
        topic = await conversation_topics.owned_topic(db, user_id, topic_id)
        if matter_id and topic.matter_id != matter_id:
            raise NotFoundError()
    if cursor:
        _check_grant(
            grants, "cursors", ("get_topic_history" if topic_id else "search_conversation_history", cursor)
        )
    if source_run_id:
        _check_grant(grants, "sources", source_run_id)
    if entity_id and entity_id != matter_id:
        _check_grant(grants, "entities", entity_id)
    if receipt_id:
        _check_grant(grants, "receipts", receipt_id)
    return await conversation_history.history_page(
        db,
        user_id,
        topic_id=topic_id,
        matter_id=matter_id,
        source_run_id=source_run_id,
        query=query,
        entity_id=entity_id,
        receipt_id=receipt_id,
        limit=limit,
        cursor=cursor,
    )


@router.get(
    "/conversation-topics/{topic_id}/history",
    operation_id="get_topic_history",
    summary="分页读取该话题当时的对话、可见结果及回执",
    description="按已给出的话题编号读取。当时的报价看历史，现行预订请查业务记录。长对话按返回游标继续拼接。",
    openapi_extra=_READ,
)
async def topic_history(
    topic_id: str,
    request: Request,
    db: DatabaseSession,
    user: CurrentUser,
    source_run_id: str | None = Query(None, max_length=36),
    query: str | None = Query(None, max_length=160),
    entity_id: str | None = Query(None, max_length=128),
    receipt_id: str | None = Query(None, max_length=128),
    limit: int = Query(4, ge=1, le=10),
    cursor: str | None = Query(None, max_length=4096),
):
    """Read delivered records for the explicitly granted topic."""
    return await _history(
        db, user.user_id, request, topic_id, source_run_id, query, limit, cursor, entity_id, receipt_id
    )


@router.get(
    "/conversation-history",
    operation_id="search_conversation_history",
    summary="搜索本账号可见的原始对话",
    description="用于查找尚未分类或超出首轮长度的历史，按内容搜索或继续上一页。指定编号须来自本次任务已提供的来源。",
    openapi_extra=_READ,
)
async def global_history(
    request: Request,
    db: DatabaseSession,
    user: CurrentUser,
    source_run_id: str | None = Query(None, max_length=36),
    query: str | None = Query(None, max_length=160),
    entity_id: str | None = Query(None, max_length=128),
    receipt_id: str | None = Query(None, max_length=128),
    limit: int = Query(4, ge=1, le=10),
    cursor: str | None = Query(None, max_length=4096),
):
    """Search owned history including unassigned turns without exposing internal model inputs."""
    return await _history(
        db, user.user_id, request, None, source_run_id, query, limit, cursor, entity_id, receipt_id
    )
