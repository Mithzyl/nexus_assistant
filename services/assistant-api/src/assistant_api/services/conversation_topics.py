"""Maintain stable topic identities and source-backed revisions in the caller's transaction."""

from datetime import timedelta
from difflib import SequenceMatcher
import re
from typing import Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, exists, func, not_, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from assistant_api.core.errors import ConflictError, InvalidRequestError, NotFoundError
from assistant_api.models import Matter
from assistant_api.models.base import as_utc, utc_now
from assistant_api.models.conversation_topics import (
    ConversationTopic,
    TopicAlias,
    TopicBusinessEntity,
    TopicBusinessReceipt,
    TopicSourceRun,
)
from assistant_api.services.conversation_history import public_turn, scrub, cursor_for, cursor_parts

_BLOCKED_TITLES = {"其他", "其它", "杂项", "临时讨论"}
_LIVE_MATTERS = ("active", "waiting")


class TopicFactChange(BaseModel):
    """One fact amendment anchored to a conversation actually included in this batch."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["add", "replace", "remove"]
    text: str = Field(default="", max_length=500)
    previous_text: str = Field(default="", max_length=500)
    source_run_id: str = Field(min_length=1, max_length=36)


class TopicChange(BaseModel):
    """Model proposals cannot set ownership, identifiers of new objects, or completion timestamps."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["create", "update", "archive", "restore", "merge", "split"]
    topic_id: str | None = None
    expected_version: int | None = Field(default=None, ge=1)
    topic_title: str = Field(default="", max_length=80)
    topic_scope: str = Field(default="", max_length=240)
    topic_type: Literal["formal", "temporary"] = "temporary"
    matter_id: str | None = None
    aliases: list[str] = Field(default_factory=list, max_length=5)
    source_run_ids: list[str] = Field(default_factory=list, max_length=100)
    facts: list[TopicFactChange] = Field(default_factory=list, max_length=100)
    target_topic_id: str | None = None
    target_expected_version: int | None = None
    move_run_ids: list[str] = Field(default_factory=list, max_length=100)


def _conflict():
    """Report a stale or ambiguous fact without exposing a different account's content."""
    return ConflictError("topic_version_conflict", "话题已有新的修改，请重新读取后再整理。")


def _invalid():
    """Return one public error for invalid model-authored operations or sources."""
    return InvalidRequestError("invalid_topic_change", "话题修改缺少有效来源或目标。")


async def owned_topic(db, user_id, topic_id):
    """Fetch exactly one owned topic, masking other-account existence."""
    topic = await db.scalar(
        select(ConversationTopic).where(
            ConversationTopic.user_id == user_id, ConversationTopic.topic_id == topic_id
        )
    )
    if topic is None:
        raise NotFoundError()
    return topic


def active_topics(now):
    """Compute effective active state on reads, including elapsed time and closed formal matters."""
    live_formal = exists(
        select(Matter.matter_id).where(
            Matter.matter_id == ConversationTopic.matter_id,
            Matter.user_id == ConversationTopic.user_id,
            Matter.status.in_(_LIVE_MATTERS),
        )
    )
    return or_(
        and_(ConversationTopic.topic_type == "formal", live_formal),
        and_(
            ConversationTopic.topic_type == "temporary",
            ConversationTopic.status == "active",
            ConversationTopic.last_discussed_at > now - timedelta(days=14),
        ),
    )


async def expire_topics(db, user_id, now):
    """Persist derived archival state and cap live temporary topics after changes, with no deletion."""
    await db.execute(
        update(ConversationTopic)
        .where(
            ConversationTopic.user_id == user_id,
            ConversationTopic.status == "active",
            not_(active_topics(now)),
        )
        .values(status="archived")
        .execution_options(synchronize_session=False)
    )
    excess = (
        select(ConversationTopic.topic_id)
        .where(
            ConversationTopic.user_id == user_id,
            ConversationTopic.status == "active",
            ConversationTopic.topic_type == "temporary",
        )
        .order_by(
            ConversationTopic.last_discussed_at.desc(),
            ConversationTopic.created_at.desc(),
            ConversationTopic.topic_id.desc(),
        )
        .offset(8)
    )
    await db.execute(
        update(ConversationTopic)
        .where(ConversationTopic.topic_id.in_(excess))
        .values(status="archived")
        .execution_options(synchronize_session=False)
    )


async def archive_inactive_topics(db, now):
    """Archive aged temporary topics and closed matters even if an owner sends no new messages."""
    await db.execute(
        update(ConversationTopic)
        .where(ConversationTopic.status == "active", not_(active_topics(now)))
        .values(status="archived")
        .execution_options(synchronize_session=False)
    )


async def _catalog_items(db, rows):
    """Filter the title, scope and each alias independently using evidence from this page's topics."""
    from assistant_api.models.memory import MemoryEntry, MemoryCandidateEvidence
    from assistant_api.services.memory_candidates import visible_topic_facts

    if not rows:
        return []
    by_id = {row.topic_id: [] for row in rows}
    aliases = await db.execute(
        select(TopicAlias.topic_id, TopicAlias.alias)
        .where(TopicAlias.topic_id.in_(by_id))
        .order_by(TopicAlias.alias)
    )
    for topic_id, alias in aliases:
        by_id[topic_id].append(alias)
    user_id = rows[0].user_id
    origins = {topic_id: [] for topic_id in by_id}
    links = await db.execute(
        select(TopicSourceRun.topic_id, TopicSourceRun.local_run_id)
        .join(MemoryCandidateEvidence, MemoryCandidateEvidence.source_run_id == TopicSourceRun.local_run_id)
        .join(MemoryEntry, MemoryEntry.entry_id == MemoryCandidateEvidence.entry_id)
        .where(TopicSourceRun.topic_id.in_(by_id), MemoryCandidateEvidence.user_id == user_id,
               MemoryEntry.user_id == user_id, MemoryEntry.status == "forgotten").distinct()
    )
    for topic_id, source_id in links:
        origins[topic_id].append(source_id)
    projected = {key: {"topic_id": key, "topic_title": "此前讨论", "topic_scope": "", "aliases": []}
                 for key in by_id}
    fields = []
    for row in rows:
        for name, values in (("topic_title", [row.topic_title]), ("topic_scope", [row.topic_scope]),
                             ("aliases", by_id[row.topic_id])):
            fields.extend({"topic_id": row.topic_id, "source_run_ids": origins[row.topic_id],
                           "field": name, "text": value} for value in values)
    for field in await visible_topic_facts(db, user_id, fields):
        target = projected[field["topic_id"]]
        if field["field"] == "aliases":
            target["aliases"].append(field["text"])
        else:
            target[field["field"]] = field["text"]
    return list(projected.values())


def _catalog_query(user_id, matter_id, now, archived=False):
    """Return only rows visible in this account and the currently bound matter."""
    state = active_topics(now)
    q = select(ConversationTopic).where(
        ConversationTopic.user_id == user_id, not_(state) if archived else state
    )
    if matter_id:
        q = q.where(ConversationTopic.matter_id == matter_id)
    return q


async def topic_catalog(db, user_id, *, matter_id=None, continuation_run_id=None, limit=12, now=None):
    """Project a small first-message catalog; an explicitly resumed source takes priority."""
    q = _catalog_query(user_id, matter_id, now or utc_now())
    related = exists(
        select(TopicSourceRun.topic_id).where(
            TopicSourceRun.topic_id == ConversationTopic.topic_id,
            TopicSourceRun.local_run_id == continuation_run_id,
        )
    )
    rows = list(
        await db.scalars(
            q.order_by(
                case((related, 0), else_=1),
                ConversationTopic.last_discussed_at.desc(),
                ConversationTopic.topic_id,
            ).limit(min(12, limit))
        )
    )
    return await _catalog_items(db, rows)


async def catalog_page(
    db, user_id, *, matter_id, archived=False, query=None, limit=12, cursor=None, now=None, initial_ids=()
):
    """Page by immutable identity and verify any title, scope or alias match after redaction."""
    q = _catalog_query(user_id, matter_id, now or utc_now(), archived)
    if initial_ids and not archived and not query:
        q = q.where(ConversationTopic.topic_id.not_in(initial_ids))
    params = [matter_id, archived, query]
    if cursor:
        parts = cursor_parts(cursor)
        if (
            not isinstance(parts, list)
            or len(parts) != 2
            or parts[0] != params
            or not isinstance(parts[1], str)
        ):
            raise InvalidRequestError("invalid_topic_cursor", "请从第一页重新查看。")
        q = q.where(ConversationTopic.topic_id > parts[1])
    if query:
        alias = exists(
            select(TopicAlias.topic_id).where(
                TopicAlias.topic_id == ConversationTopic.topic_id,
                TopicAlias.alias.contains(query, autoescape=True),
            )
        )
        q = q.where(
            or_(
                ConversationTopic.topic_title.contains(query, autoescape=True),
                ConversationTopic.topic_scope.contains(query, autoescape=True),
                alias,
            )
        )
    rows = list(await db.scalars(q.order_by(ConversationTopic.topic_id).limit(limit + 1)))
    items = await _catalog_items(db, rows[:limit])
    if query:
        items = [item for item in items if any(query.casefold() in label.casefold()
                 for label in (item["topic_title"], item["topic_scope"], *item["aliases"]))]
    return {
        "items": items,
        "next_cursor": cursor_for([params, rows[limit - 1].topic_id]) if len(rows) > limit else None,
    }


async def topic_context(db, user_id, topic_id, *, now=None):
    """Read a versioned public summary. Suppressed sources cannot supply personal defaults."""
    data = await batch_topic_context(db, user_id, topic_id, now=now)
    data.pop("facts")
    return data


async def batch_topic_context(db, user_id, topic_id, *, now=None):
    """Expose source-backed facts for a relevant frozen topic, after checking current suppressions."""
    from assistant_api.services.memory_candidates import visible_topic_facts

    topic = await owned_topic(db, user_id, topic_id)
    summary = (await _catalog_items(db, [topic]))[0]
    facts = topic.summary_facts or []
    visible = await visible_topic_facts(db, user_id, facts)
    live = await db.scalar(
        select(ConversationTopic.topic_id).where(
            ConversationTopic.topic_id == topic_id, active_topics(now or utc_now())
        )
    )
    return {
        **summary,
        "topic_type": topic.topic_type,
        "matter_id": topic.matter_id,
        "summary_version": topic.summary_version,
        "topic_summary": _summary(visible),
        "facts": visible,
        "status": "active" if live else "archived",
        "redirect_topic_id": topic.redirect_topic_id,
    }


def rebase_topic_update(raw, old, current):
    """Check unchanged evidence for both older frozen 'facts' and current 'summary_facts' inputs."""
    change = TopicChange.model_validate(raw)
    if (
        change.action != "update"
        or change.expected_version != old["summary_version"]
        or old["topic_id"] != current["topic_id"]
        or change.topic_id != current["topic_id"]
        or current["status"] != "active"
        or current["redirect_topic_id"]
    ):
        raise _conflict()
    for field in ("topic_title", "topic_scope"):
        if getattr(change, field) and old[field] != current[field]:
            raise _conflict()
    before = {fact["text"]: fact for fact in old.get("summary_facts", old.get("facts", []))}
    after = {fact["text"]: fact for fact in current["facts"]}
    for fact in change.facts:
        if fact.action in ("replace", "remove") and (
            fact.previous_text not in before or before[fact.previous_text] != after.get(fact.previous_text)
        ):
            raise _conflict()
        if fact.action == "add" and fact.text in before and fact.text not in after:
            raise _conflict()
    return {**raw, "expected_version": current["summary_version"]}


def _summary(facts):
    """Compose prose from whole source-backed facts up to the display limit."""
    parts = []
    for fact in reversed(facts):
        proposed = [fact["text"], *parts]
        if len("；".join(proposed)) <= 500:
            parts = proposed
    return "；".join(parts)


async def _link(db, topic, row):
    """Associate validated original evidence and delivered receipt/entity IDs, idempotently."""
    run_id = row.local_run_id
    turn = public_turn(row)
    await db.execute(
        insert(TopicSourceRun).values(topic_id=topic.topic_id, local_run_id=run_id).on_conflict_do_nothing()
    )
    entity_ids = {turn.get("matter_id")}
    for receipt in turn["business_receipts"]:
        entity_ids.add(receipt.get("record_id"))
        if receipt.get("receipt_id"):
            await db.execute(
                insert(TopicBusinessReceipt)
                .values(topic_id=topic.topic_id, local_run_id=run_id, receipt_id=receipt["receipt_id"])
                .on_conflict_do_nothing()
            )
    for identifier in entity_ids - {None, ""}:
        await db.execute(
            insert(TopicBusinessEntity)
            .values(topic_id=topic.topic_id, local_run_id=run_id, entity_id=identifier)
            .on_conflict_do_nothing()
        )


def _facts_after(facts, changes, sources):
    """Apply only explicit fact changes; unchanged facts and their evidence survive revisions."""
    values = list(facts)
    for change in changes:
        if change.source_run_id not in sources:
            raise _invalid()
        if change.action in ("replace", "remove"):
            matches = [i for i, fact in enumerate(values) if fact["text"] == change.previous_text]
            if len(matches) != 1:
                raise _conflict()
            index = matches[0]
            values.pop(index)
        else:
            index = len(values)
        if change.action != "remove":
            if not change.text or scrub(change.text) != change.text:
                raise _invalid()
            if not any(fact["text"] == change.text for fact in values):
                values.insert(index, {"text": change.text, "source_run_id": change.source_run_id})
    return values


async def _new_topic(db, user_id, change, source_rows, now):
    """Create a server-assigned identity and downgrade closed formal sources to temporary discussion."""
    if (
        not change.topic_title
        or change.topic_title in _BLOCKED_TITLES
        or not change.topic_scope
        or not source_rows
    ):
        raise _invalid()
    if any(scrub(value) != value for value in (change.topic_title, change.topic_scope)):
        raise _invalid()
    matter_id = change.matter_id
    if change.topic_type == "formal":
        matter = await db.scalar(
            select(Matter).where(Matter.user_id == user_id, Matter.matter_id == matter_id)
        )
        if not matter or matter_id not in {public_turn(row)["matter_id"] for row in source_rows}:
            raise _invalid()
        if matter.status not in _LIVE_MATTERS:
            matter_id = None
    elif matter_id:
        raise _invalid()
    topic = ConversationTopic(
        user_id=user_id,
        topic_type="formal" if matter_id else "temporary",
        matter_id=matter_id,
        topic_title=change.topic_title,
        topic_scope=change.topic_scope,
        topic_summary="",
        summary_facts=[],
        last_discussed_at=max(as_utc(r.completed_at or r.created_at) for r in source_rows),
        created_at=now,
        updated_at=now,
    )
    db.add(topic)
    await db.flush()
    return topic


async def _move_links(db, old, new, run_ids, *, keep_old):
    """Transfer only requested source associations and record their originating topic identities."""
    for run_id in run_ids:
        link = await db.get(TopicSourceRun, (old.topic_id, run_id))
        if link is None:
            raise _invalid()
        target = await db.get(TopicSourceRun, (new.topic_id, run_id))
        if target is None:
            target = TopicSourceRun(topic_id=new.topic_id, local_run_id=run_id, previous_topic_ids=[])
            db.add(target)
        target.previous_topic_ids = list(
            dict.fromkeys([*target.previous_topic_ids, *link.previous_topic_ids, old.topic_id])
        )
        if not keep_old:
            await db.delete(link)
        for model, key in ((TopicBusinessEntity, "entity_id"), (TopicBusinessReceipt, "receipt_id")):
            q = select(model).where(model.topic_id == old.topic_id, model.local_run_id == run_id)
            for prior in list(await db.scalars(q)):
                await db.execute(
                    insert(model)
                    .values(topic_id=new.topic_id, local_run_id=run_id, **{key: getattr(prior, key)})
                    .on_conflict_do_nothing()
                )
                if not keep_old:
                    await db.delete(prior)


def explicit_parent(row):
    """Use only the saved continuation selected by the caller, never a model-supplied parent."""
    context = row.context_json or {}
    return (context.get("api_flow") or {}).get("reply_to_run_id") or context.get("parent_run_id")


def _topic_label(text):
    """Compare labels independently of punctuation, case and display spacing."""
    return re.sub(r'[\W_]+', '', unicodedata.normalize("NFKC", text).casefold())


def _similar_label(left, right):
    """Require a shared specific label, preserving separate numbered trips or dates."""
    if not left or not right:
        return False
    if left == right:
        return True
    if min(len(left), len(right)) < 4 or re.findall(r'\d+', left) != re.findall(r'\d+', right):
        return False
    return SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.8


async def _check_new_topic(db, user_id, change, sources, previous_run_id, now):
    """Reject duplicate creations without reassigning a user to a topic or silently amending it."""
    def duplicate():
        """Signal a correctable model-output conflict without exposing another topic's identifiers."""
        return ConflictError("topic_already_active", "这段讨论已有话题，请读取原话题和版本后更新。")

    parent_ids = {parent for row in sources if (parent := explicit_parent(row))}
    related_ids = parent_ids | {row.local_run_id for row in sources}
    if previous_run_id:
        related_ids.add(previous_run_id)
    matter_ids = {public_turn(row)["matter_id"] for row in sources} - {None}
    query = _catalog_query(user_id, None, now).where(ConversationTopic.redirect_topic_id.is_(None))
    if change.topic_type == "formal":
        # A different matter is allowed to have exactly the same title and scope.
        if change.matter_id in matter_ids and await db.scalar(
            query.where(ConversationTopic.matter_id == change.matter_id).limit(1)
        ):
            raise duplicate()
        return
    def linked_to(run_ids):
        """Test only links to sources or parents already resolved for the current owner."""
        return exists().where(TopicSourceRun.topic_id == ConversationTopic.topic_id,
                              TopicSourceRun.local_run_id.in_(run_ids))

    # An unbound proposal can duplicate a formal trip. Stream labels only, without loading summaries
    # or personal memory. A known different matter always outranks a coincidentally similar name.
    if matter_ids:
        query = query.where(or_(ConversationTopic.matter_id.is_(None), ConversationTopic.matter_id.in_(matter_ids)))
    labels = query.with_only_columns(
        ConversationTopic.topic_title, ConversationTopic.topic_scope, TopicAlias.alias,
        ConversationTopic.matter_id, linked_to(parent_ids), linked_to(related_ids),
    ).outerjoin(TopicAlias, TopicAlias.topic_id == ConversationTopic.topic_id)
    title, scope = _topic_label(change.topic_title), _topic_label(change.topic_scope)
    stream = await db.stream(labels.execution_options(yield_per=32))
    try:
        async for old_title, old_scope, alias, matter_id, continued, related in stream:
            if continued or matter_id in matter_ids:
                raise duplicate()
            names = (_topic_label(old_title), _topic_label(alias or ""))
            prior_scope = _topic_label(old_scope)
            if related and ((title and title in names) or (scope and scope == prior_scope)):
                raise duplicate()
            if _similar_label(scope, prior_scope) and any(_similar_label(title, name) for name in names):
                raise duplicate()
    finally:
        await stream.close()


async def apply_topic_updates(db, user_id, updates, source_runs, *, now, previous_run_id=None):
    """Apply validated proposals, checking live identities within the claimed account's transaction."""
    rows = {r.local_run_id: r for r in source_runs if r.user_id == user_id and public_turn(r)}
    linked = set()
    for raw in updates:
        change = TopicChange.model_validate(raw)
        ids = set(change.source_run_ids)
        if not ids <= rows.keys():
            raise _invalid()
        sources = [rows[i] for i in ids]
        confirmed_sources = {r.local_run_id for r in sources if public_turn(r)["outcome"] == "answer"}
        if any(fact.source_run_id not in confirmed_sources for fact in change.facts):
            raise _invalid()
        if change.action == "create":
            if change.topic_id or change.expected_version is not None:
                raise _invalid()
            await _check_new_topic(db, user_id, change, sources, previous_run_id, now)
            topic = await _new_topic(db, user_id, change, sources, now)
        else:
            topic = await owned_topic(db, user_id, change.topic_id)
            if change.expected_version != topic.summary_version or topic.redirect_topic_id:
                raise _conflict()
            if change.action in ("update", "restore") and topic.topic_type == "formal":
                matter = await db.get(Matter, topic.matter_id)
                if not matter or matter.status not in _LIVE_MATTERS:
                    # The original stays attached to its closed matter. Only new evidence is reused.
                    # A replacement describes a new discussion; do not import facts from the closed matter.
                    amendments = [
                        f.model_copy(update={"action": "add", "previous_text": ""})
                        for f in change.facts
                        if f.action != "remove"
                    ]
                    change = change.model_copy(
                        update={
                            "action": "create",
                            "topic_type": "temporary",
                            "matter_id": None,
                            "facts": amendments,
                            "topic_title": change.topic_title or topic.topic_title,
                            "topic_scope": change.topic_scope or topic.topic_scope,
                        }
                    )
                    topic = await _new_topic(db, user_id, change, sources, now)
            if topic.topic_type == "formal" and change.action in ("archive", "restore", "merge", "split"):
                raise _invalid()
            if change.action == "restore" and not sources:
                raise _invalid()
            if change.action == "split":
                if not change.move_run_ids:
                    raise _invalid()
                old = topic
                topic = await _new_topic(db, user_id, change, sources, now)
                await _move_links(db, old, topic, change.move_run_ids, keep_old=False)
                moved = set(change.move_run_ids)
                topic.summary_facts = [fact for fact in old.summary_facts if fact["source_run_id"] in moved]
                old.summary_facts = [fact for fact in old.summary_facts if fact["source_run_id"] not in moved]
                old.topic_summary = _summary(old.summary_facts)
                old.summary_version += 1
            elif change.action == "merge":
                target = await owned_topic(db, user_id, change.target_topic_id)
                if (
                    target.topic_id == topic.topic_id
                    or target.topic_type != "temporary"
                    or target.redirect_topic_id
                    or target.status != "active"
                    or target.summary_version != change.target_expected_version
                ):
                    raise _conflict()
                members = list(
                    await db.scalars(
                        select(TopicSourceRun.local_run_id).where(TopicSourceRun.topic_id == topic.topic_id)
                    )
                )
                await _move_links(db, topic, target, members, keep_old=True)
                topic.redirect_topic_id = target.topic_id
                topic.status = "archived"
                topic.summary_version += 1
                target.last_discussed_at = max(
                    as_utc(topic.last_discussed_at), as_utc(target.last_discussed_at)
                )
                target.summary_facts = [
                    *target.summary_facts,
                    *[f for f in topic.summary_facts if f not in target.summary_facts],
                ]
                topic = target
            if change.action not in ("split", "create"):
                topic.summary_version += 1
        if change.action == "update":
            if change.topic_title:
                if change.topic_title in _BLOCKED_TITLES or scrub(change.topic_title) != change.topic_title:
                    raise _invalid()
                topic.topic_title = change.topic_title
            if change.topic_scope:
                if scrub(change.topic_scope) != change.topic_scope:
                    raise _invalid()
                topic.topic_scope = change.topic_scope
        if change.action == "archive":
            topic.status = "archived"
        elif change.action == "restore":
            topic.status = "active"
        if topic.matter_id and any(
            public_turn(r)["matter_id"] not in (None, topic.matter_id) for r in sources
        ):
            raise _invalid()
        topic.summary_facts = _facts_after(topic.summary_facts, change.facts, ids)
        topic.topic_summary = _summary(topic.summary_facts)
        existing = set(
            await db.scalars(select(TopicAlias.alias).where(TopicAlias.topic_id == topic.topic_id))
        )
        aliases = set(change.aliases) - {topic.topic_title}
        if len(existing | aliases) > 5 or any(
            not a.strip() or len(a) > 80 or a in _BLOCKED_TITLES or scrub(a) != a for a in aliases
        ):
            raise _invalid()
        for alias in aliases - existing:
            db.add(TopicAlias(topic_id=topic.topic_id, alias=alias))
        for row in sources:
            await _link(db, topic, row)
            topic.last_discussed_at = max(
                as_utc(topic.last_discussed_at), as_utc(row.completed_at or row.created_at)
            )
        linked.update(ids)
        await db.flush()
    await expire_topics(db, user_id, now)
    return linked
