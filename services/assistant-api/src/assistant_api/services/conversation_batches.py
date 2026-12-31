"""Register visible turns and run independently authorized, fenced topic/knowledge analysis batches."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert

from assistant_api.core.errors import AssistantError, ConflictError
from assistant_api.core.observability import emit_event
from assistant_api.models import NexusRun, User
from assistant_api.models.base import as_utc, new_id, utc_now
from assistant_api.models.conversation_memory import (
    ConversationMemoryAccount as Account,
    ConversationMemoryEvent as Event,
    ConversationMemoryBatch as Batch,
    ConversationMemoryDailyUsage as Usage,
)
from assistant_api.models.memory import MemoryScope

TERMINAL_STATES = ("processed", "no_memory", "unassigned", "excluded")


class LeaseLost(Exception):
    """A timed-out worker may observe the remote result but cannot commit it."""


class AnalysisFailure(Exception):
    """Signal a classified fault; only known non-dispatch or invalid output permits fresh inference."""

    def __init__(self, code):
        """Limit persisted reasons to recognized categories without logging source text."""
        self.code = (
            code
            if code in {"auth", "budget", "temporary", "format", "unknown", "input_limit", "configuration"}
            else "unknown"
        )
        super().__init__(self.code)


@dataclass(frozen=True)
class BatchPolicy:
    """Per-account limits independent of the amount required for each individual request."""

    quiet_seconds: int = 180
    batch_size: int = 5
    lease_seconds: int = 90
    max_attempts: int = 3
    daily_calls: int = 10
    daily_tokens: int = 200_000
    daily_cost_micros: int = 1_000_000

    def __post_init__(self):
        """Reject invalid limits before any work is accepted."""
        if (
            min(
                self.quiet_seconds,
                self.batch_size,
                self.lease_seconds,
                self.max_attempts,
            )
            <= 0
            or min(self.daily_calls, self.daily_tokens, self.daily_cost_micros) < 0
        ):
            raise ValueError("Invalid conversation analysis limits")


@dataclass(frozen=True)
class Lease:
    """A claim valid only for the recorded worker generation."""

    batch_id: str
    user_id: str
    owner: str
    generation: int


async def advance_cursor(db, user_id):
    """Advance through consecutively final states under the caller's account write lock."""
    await db.flush()
    account = await db.get(Account, user_id)
    next_open = await db.scalar(
        select(func.min(Event.memory_event_sequence)).where(
            Event.user_id == user_id,
            Event.memory_event_sequence > account.memory_processed_through_sequence,
            Event.state.not_in(TERMINAL_STATES),
        )
    )
    account.memory_processed_through_sequence = (next_open or account.next_sequence) - 1


async def analysis_settings(db, user_id, app):
    """Read a personal choice without allocating a sequence, even before service activation."""
    account = await db.get(Account, user_id, populate_existing=True)
    return {
        "enabled": account.analysis_authorized if account else True,
        "version": account.analysis_version if account else 0,
        "available": getattr(app.state, "conversation_memory_executor", None) is not None,
    }


async def change_analysis_authorization(db, user_id, enabled, expected_version):
    """Change only this owner's preference under the memory write lock, invalidating outstanding work atomically."""
    await db.execute(insert(Account).values(user_id=user_id).on_conflict_do_nothing())
    account = await db.get(Account, user_id, populate_existing=True)
    if account.analysis_version != expected_version:
        raise ConflictError("memory_version_conflict", "后台分析设置已变化，请刷新后重试。")
    if account.analysis_authorized != enabled:
        account.analysis_authorized = enabled
        account.analysis_version += 1
        # Never revive an old batch on re-enabling, even if the previous worker was offline.
        batch = await db.scalar(
            select(Batch).where(Batch.user_id == user_id, Batch.finished_at.is_(None))
        )
        if batch:
            if batch.state == "prepared" and not batch.recovery_only and batch.budget_date:
                await release_unbilled_reservation(db, batch)
            batch.finished_at = utc_now()
            batch.state = "revoked"
            batch.error_code = "authorization_revoked"
            batch.input_envelope = batch.output_envelope = None
            batch.next_attempt_at = None
            batch.lease_generation += 1
            release_lease(batch)
        await db.execute(
            update(Event)
            .where(Event.user_id == user_id, Event.state.not_in(TERMINAL_STATES))
            .values(state="excluded")
        )
        await advance_cursor(db, user_id)
    return {"enabled": account.analysis_authorized, "version": account.analysis_version}


def admitted_turn(row, account):
    """Reject pre-deployment, disabled-period and stale in-flight chats, even if they finish after re-enabling."""
    version = ((row.context_json or {}).get("api_flow") or {}).get("analysis_authorization_version")
    return account.analysis_authorized and type(version) is int and version == account.analysis_version


async def register_completed_turn(db, row, *, visible_at=None):
    """Order visible results once, making only new, continuously authorized text eligible for analysis."""
    from assistant_api.services.operation_intake import response_for
    from assistant_api.services.matter_plan import PURPOSE

    context = row.context_json or {}
    flow = context.get("api_flow") or {}
    if (
        row.purpose != PURPOSE
        or row.status != "succeeded"
        or not context.get("caller_processed")
        or context.get("api_internal")
        or flow.get("trigger_source", "chat") != "chat"
        or not (row.result_json or {}).get("final_text")
    ):
        return
    public = response_for(row)
    if public["outcome"] not in {"answer", "needs_clarification", "draft"}:
        return
    image_only = (
        not (context.get("text") or "").strip()
        and bool(flow.get("attachments"))
        and all(ref.get("kind") == "image" for ref in flow["attachments"])
    )
    # Acquire a SQLite writer lock before inspecting an existing registration or counter.
    await db.execute(
        insert(Account).values(user_id=row.user_id).on_conflict_do_nothing()
    )
    existing = await db.scalar(
        select(Event.memory_event_sequence).where(
            Event.user_id == row.user_id, Event.local_run_id == row.local_run_id
        )
    )
    if existing:
        return
    account = await db.get(Account, row.user_id, populate_existing=True)
    completed = visible_at or row.completed_at or utc_now()
    state = "pending" if admitted_turn(row, account) else "excluded"
    if image_only:
        state = "no_memory"
    db.add(
        Event(
            user_id=row.user_id,
            memory_event_sequence=account.next_sequence,
            local_run_id=row.local_run_id,
            state=state,
            outcome=public["outcome"],
            completed_at=completed,
        )
    )
    account.next_sequence += 1
    account.last_completed_at = max(
        as_utc(completed), as_utc(account.last_completed_at or completed)
    )
    if state != "pending":
        await advance_cursor(db, row.user_id)


async def schedule(app, *, now):
    """Freeze eligible pending membership once, excluding closed or unauthorized accounts."""
    executor = getattr(app.state, "conversation_memory_executor", None)
    if executor is None:
        return 0
    policy = executor.limits
    count = 0
    async with app.state.session_factory.begin() as db:
        # Obtain the SQLite write lock before discovering eligible accounts. A second scheduler
        # sees batches from the first without racing or reconstructing their frozen membership.
        await db.execute(text("BEGIN IMMEDIATE"))
        from assistant_api.services.conversation_topics import archive_inactive_topics

        await archive_inactive_topics(db, now)
        pending_events = select(Event.local_run_id).where(
            Event.user_id == Account.user_id, Event.state == "pending"
        )
        accounts = await db.scalars(
            select(Account)
            .join(User, User.user_id == Account.user_id)
            .where(
                Account.analysis_authorized.is_(True),
                User.status == "active",
                ~select(Batch.batch_id)
                .where(Batch.user_id == Account.user_id, Batch.finished_at.is_(None))
                .exists(),
                pending_events.exists(),
                or_(
                    Account.last_completed_at
                    <= now - timedelta(seconds=policy.quiet_seconds),
                    pending_events.limit(1).offset(4).exists(),
                ),
            )
            .order_by(Account.last_completed_at)
            .limit(32)
        )
        for account in accounts:
            events = list(
                await db.scalars(
                    select(Event)
                    .where(Event.user_id == account.user_id, Event.state == "pending")
                    .order_by(Event.memory_event_sequence)
                    .limit(policy.batch_size)
                )
            )
            batch = Batch(
                batch_id=new_id(),
                user_id=account.user_id,
                state="ready",
                first_sequence=events[0].memory_event_sequence,
                last_sequence=events[-1].memory_event_sequence,
            )
            db.add(batch)
            await db.flush()
            for event in events:
                event.batch_id, event.state = batch.batch_id, "processing"
            count += 1
    return count


async def claim(app, owner, now):
    """Atomically replace an expired lease or claim a fresh batch using one conditional UPDATE."""
    executor = getattr(app.state, "conversation_memory_executor", None)
    if executor is None:
        return None
    async with app.state.session_factory.begin() as db:
        target = (
            select(Batch.batch_id)
            .join(Account, Account.user_id == Batch.user_id)
            .join(User, User.user_id == Account.user_id)
            .where(
                User.status == "active",
                Account.analysis_authorized.is_(True),
                Batch.finished_at.is_(None),
                Batch.state.in_(
                    [
                        "ready",
                        "prepared",
                        "submitted",
                        "saved",
                        "retry_wait",
                        "recovering",
                        "paused_budget",
                    ]
                ),
                or_(Batch.next_attempt_at.is_(None), Batch.next_attempt_at <= now),
                or_(Batch.lease_expires_at.is_(None), Batch.lease_expires_at <= now),
            )
            .order_by(Batch.next_attempt_at, Batch.batch_id)
            .limit(1)
            .scalar_subquery()
        )
        row = (
            await db.execute(
                update(Batch)
                .where(Batch.batch_id == target)
                .values(
                    lease_owner=owner,
                    lease_generation=Batch.lease_generation + 1,
                    lease_expires_at=now
                    + timedelta(seconds=executor.limits.lease_seconds),
                )
                .returning(Batch.batch_id, Batch.user_id, Batch.lease_generation)
            )
        ).one_or_none()
        return (
            Lease(row.batch_id, row.user_id, owner, row.lease_generation)
            if row
            else None
        )


async def fenced_batch(db, lease, now):
    """Obtain a database write lock only if the lease and independent account authorization still hold."""
    claimed = await db.scalar(
        update(Batch)
        .where(
            Batch.batch_id == lease.batch_id,
            Batch.user_id == lease.user_id,
            Batch.finished_at.is_(None),
            Batch.lease_owner == lease.owner,
            Batch.lease_generation == lease.generation,
            Batch.lease_expires_at > now,
            select(Account.user_id)
            .join(User, User.user_id == Account.user_id)
            .where(
                Account.user_id == lease.user_id,
                Account.analysis_authorized.is_(True),
                User.status == "active",
            )
            .exists(),
        )
        .values(lease_owner=lease.owner)
        .returning(Batch.batch_id)
    )
    if not claimed:
        raise LeaseLost()
    return await db.get(Batch, lease.batch_id, populate_existing=True)


async def batch_rows(db, batch):
    """Load the immutable original source membership in assigned completion order."""
    return list(
        await db.scalars(
            select(NexusRun)
            .join(Event, Event.local_run_id == NexusRun.local_run_id)
            .where(
                Event.user_id == batch.user_id,
                NexusRun.user_id == batch.user_id,
                Event.batch_id == batch.batch_id,
                Event.state.not_in(TERMINAL_STATES),
            )
            .order_by(Event.memory_event_sequence)
        )
    )


async def source_payload(db, batch, store, now):
    """Use only this authorization period's turns and immediate predecessor, plus existing topic facts."""
    from assistant_api.services import conversation_topics as topics, memory_candidates
    from assistant_api.services.conversation_history import public_turn

    rows = await batch_rows(db, batch)
    account = await db.get(Account, batch.user_id, populate_existing=True)
    previous = await db.scalar(
        select(NexusRun)
        .join(Event, Event.local_run_id == NexusRun.local_run_id)
        .where(
            Event.user_id == batch.user_id,
            NexusRun.user_id == batch.user_id,
            Event.memory_event_sequence == batch.first_sequence - 1,
            Event.state != "excluded",
        )
    )
    from assistant_api.models.conversation_topics import (
        ConversationTopic,
        TopicAlias,
        TopicSourceRun,
    )

    turns = []
    visible_rows = []
    for row in rows:
        turn = public_turn(row) if admitted_turn(row, account) else None
        if turn:
            turns.append(turn)
            visible_rows.append(row)
        else:
            # A source can become unavailable before the first model submission.
            await db.execute(
                update(Event)
                .where(
                    Event.batch_id == batch.batch_id,
                    Event.local_run_id == row.local_run_id,
                )
                .values(state="excluded")
            )
    rows = visible_rows
    predecessor = public_turn(previous) if previous and admitted_turn(previous, account) else None
    scope = await db.get(MemoryScope, batch.user_id)
    enabled = scope is None or scope.enabled
    run_ids = [turn["source_run_id"] for turn in turns]
    if predecessor:
        run_ids.append(predecessor["source_run_id"])
    evidence = await memory_candidates.source_preferences(
        db, batch.user_id, run_ids, store=store,
        statuses=("candidate", "active", "forgotten") if enabled else ("forgotten",), pending=enabled,
    )
    # A registered after-answer command owns only its quoted span, even before its worker runs.
    masks = await memory_candidates.preference_masks(db, batch.user_id, run_ids, evidence=evidence)
    turns = [masks[turn["source_run_id"]].project(turn) for turn in turns]
    if predecessor:
        predecessor = masks[previous.local_run_id].project(predecessor)
    matter_ids = {turn["matter_id"] for turn in turns if turn.get("matter_id")}
    parents = {row.local_run_id: topics.explicit_parent(row) for row in rows}
    continued = {parent for parent in parents.values() if parent}
    user_text = "\n".join(turn["user_message"] for turn in turns)
    referenced_alias = (
        select(TopicAlias.topic_id)
        .where(
            TopicAlias.topic_id == ConversationTopic.topic_id,
            func.instr(user_text, TopicAlias.alias) > 0,
        )
        .exists()
    )
    referenced_turn = (
        select(TopicSourceRun.topic_id)
        .where(
            TopicSourceRun.topic_id == ConversationTopic.topic_id,
            TopicSourceRun.local_run_id.in_(continued | set(run_ids)),
        )
        .exists()
    )
    # Reserve places in the bounded catalogue for a linked predecessor or resumed matter,
    # even if many more recent unrelated formal matters exist.
    active = await db.scalars(
        select(ConversationTopic.topic_id)
        .where(ConversationTopic.user_id == batch.user_id, topics.active_topics(now),
               ConversationTopic.redirect_topic_id.is_(None))
        .order_by(case((referenced_turn, 0), (ConversationTopic.matter_id.in_(matter_ids), 1), else_=2),
                  ConversationTopic.last_discussed_at.desc(), ConversationTopic.topic_id)
        .limit(12)
    )
    archived = await db.scalars(
        select(ConversationTopic.topic_id)
        .where(
            ConversationTopic.user_id == batch.user_id,
            ConversationTopic.status == "archived",
            ConversationTopic.redirect_topic_id.is_(None),
            or_(
                ConversationTopic.matter_id.in_(matter_ids),
                referenced_turn,
                func.instr(user_text, ConversationTopic.topic_title) > 0,
                referenced_alias,
            ),
        )
        .order_by(
            ConversationTopic.last_discussed_at.desc(), ConversationTopic.topic_id
        )
        .limit(4)
    )
    identities = list(dict.fromkeys([*active, *archived]))
    links = await db.execute(
        select(TopicSourceRun.local_run_id, TopicSourceRun.topic_id)
        .where(TopicSourceRun.local_run_id.in_(continued | set(run_ids)),
               TopicSourceRun.topic_id.in_(identities))
        .order_by(TopicSourceRun.topic_id)
    )
    by_source = {}
    for run_id, topic_id in links:
        by_source.setdefault(run_id, []).append(topic_id)
    for turn in [*turns, predecessor]:
        if turn is None:
            continue
        source = turn["source_run_id"]
        parent = parents.get(source)
        linked = by_source.get(parent) or by_source.get(source, [])
        if len(linked) == 1:
            turn["topic_id"] = linked[0]
        elif linked:
            turn["topic_ids"] = linked
    summaries = [
        await topics.batch_topic_context(db, batch.user_id, topic_id, now=now)
        for topic_id in identities
    ]
    for summary in summaries:
        summary["summary_facts"] = summary.pop("facts")
    return {
        "turns": turns,
        "previous_turn": predecessor,
        "topics": summaries,
        "extract_candidates": enabled,
        "related_memories": await memory_candidates.relevant_candidates(
            db, store, batch.user_id, rows, evidence=evidence
        )
        if enabled
        else [],
    }


def release_lease(batch):
    """Allow another worker to reacquire a persisted step after its retry delay."""
    batch.lease_owner = None
    batch.lease_expires_at = None


async def release_unbilled_reservation(db, batch):
    """Release only a known unpaid attempt, using the date and amounts recorded when it was reserved."""
    usage = await db.get(Usage, (batch.user_id, batch.budget_date))
    usage.calls -= 1
    usage.tokens -= batch.reserved_tokens
    usage.cost_micros -= batch.reserved_cost_micros
    batch.reserved_tokens = batch.reserved_cost_micros = 0
    batch.budget_date = None


async def reserve(app, lease, now):
    """Price the authorized input in the same transaction that freezes it and reserves the daily quota."""
    executor = app.state.conversation_memory_executor
    policy = executor.limits
    async with app.state.session_factory.begin() as db:
        batch = await fenced_batch(db, lease, now)
        if batch.recovery_only and batch.state not in {
            "saved",
            "submitted",
            "recovering",
        }:
            batch.state = "recovering"
        if batch.state in {"saved", "submitted", "recovering"}:
            return batch.state
        if batch.state == "prepared":
            # No paid workflow was submitted. A replacement lease may see different permissions,
            # a different day or new content. Re-price it without consuming an extra attempt.
            await release_unbilled_reservation(db, batch)
            batch.attempts -= 1
            batch.request_key = None
            batch.input_envelope = None
            batch.model_execution_id = None
        payload = await source_payload(db, batch, app.state.memory_store, now)
        if not payload["turns"]:
            batch.state = "completed"
            batch.finished_at = now
            release_lease(batch)
            await advance_cursor(db, batch.user_id)
            return batch.state
        tokens, cost_micros = executor.reservation_for(payload)
        usage = await db.get(Usage, (batch.user_id, now.date()))
        if usage is None:
            usage = Usage(
                user_id=batch.user_id,
                budget_date=now.date(),
                calls=0,
                tokens=0,
                cost_micros=0,
            )
            db.add(usage)
        if (
            usage.calls + 1 > policy.daily_calls
            or usage.tokens + tokens > policy.daily_tokens
            or usage.cost_micros + cost_micros > policy.daily_cost_micros
        ):
            batch.state, batch.error_code = "paused_budget", "daily_limit"
            batch.next_attempt_at = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            release_lease(batch)
            return batch.state
        batch.input_envelope = app.state.memory_store.encrypt(batch.user_id, payload)
        usage.calls += 1
        usage.tokens += tokens
        usage.cost_micros += cost_micros
        batch.reserved_tokens, batch.reserved_cost_micros = tokens, cost_micros
        batch.budget_date = now.date()
        batch.attempts += 1
        batch.model_execution_id = None
        await db.execute(
            update(Event)
            .where(
                Event.batch_id == batch.batch_id, Event.state.not_in(TERMINAL_STATES)
            )
            .values(state="processing")
        )
        batch.callback_error_code = None
        # A prior worker may have created an unpaid objective before losing its lease.
        # Give the rechecked snapshot a new key. Submitted work always recovers by its saved ID.
        batch.request_key = f"conversation-analysis-{batch.batch_id}-{batch.attempts}-{lease.generation}"
        batch.state = "prepared"
        batch.next_attempt_at = None
        return batch.state


async def record_output(app, lease, response, now):
    """Persist completed output independently of application so a failed local commit can be retried."""
    if not isinstance(response, dict) or not isinstance(response.get("output"), dict):
        raise AnalysisFailure("format")
    async with app.state.session_factory.begin() as db:
        batch = await fenced_batch(db, lease, now)
        usage = await db.get(Usage, (batch.user_id, batch.budget_date))
        for column, field, reserved in [
            ("tokens", "tokens", batch.reserved_tokens),
            ("cost_micros", "cost_micros", batch.reserved_cost_micros),
        ]:
            actual = response.get(field)
            if type(actual) is int and actual >= 0:
                setattr(usage, column, getattr(usage, column) + actual - reserved)
        batch.output_envelope = app.state.memory_store.encrypt(
            batch.user_id, response["output"]
        )
        batch.state = "saved"
        batch.recovery_only = False
        batch.next_attempt_at = None
        emit_event(
            "conversation_analysis_result_saved",
            batch_id=batch.batch_id,
            tokens=response.get("tokens")
            if type(response.get("tokens")) is int
            else None,
            cost_micros=response.get("cost_micros")
            if type(response.get("cost_micros")) is int
            else None,
        )


async def apply_output(app, lease, now):
    """Commit changes and cursor together. A claimed extraction needs a proposal for that exact turn."""
    from assistant_api.services import conversation_topics as topics, memory_candidates

    async with app.state.session_factory.begin() as db:
        batch = await fenced_batch(db, lease, now)
        result = app.state.memory_store.decrypt(batch.user_id, batch.output_envelope)
        sources = await batch_rows(db, batch)
        outcomes = result.get("outcomes")
        if (
            not isinstance(outcomes, dict)
            or set(outcomes) != {r.local_run_id for r in sources}
            or any(
                v not in ("processed", "unassigned", "no_memory")
                for v in outcomes.values()
            )
            or set(result) != {"outcomes", "topic_updates", "candidates"}
            or not isinstance(result["topic_updates"], list)
            or not isinstance(result["candidates"], list)
        ):
            raise AnalysisFailure("format")
        frozen = app.state.memory_store.decrypt(batch.user_id, batch.input_envelope)
        proposed_candidates = {
            candidate["source_run_id"] for candidate in result["candidates"]
            if isinstance(candidate, dict) and isinstance(candidate.get("source_run_id"), str)
        }
        offered = {t["topic_id"] for t in frozen["topics"]}
        if any(
            not isinstance(t, dict)
            or any(
                t.get(key) and t[key] not in offered
                for key in ("topic_id", "target_topic_id")
            )
            for t in result["topic_updates"]
        ):
            raise AnalysisFailure("format")
        prior_topics = {t["topic_id"]: t for t in frozen["topics"]}
        changes = []
        for proposed in result["topic_updates"]:
            if identity := proposed.get("topic_id"):
                old = prior_topics[identity]
                if proposed.get("expected_version") != old["summary_version"]:
                    raise AnalysisFailure("format")
                current = await topics.batch_topic_context(
                    db, batch.user_id, identity, now=now
                )
                if current["summary_version"] != old["summary_version"]:
                    proposed = topics.rebase_topic_update(proposed, old, current)
            target = proposed.get("target_topic_id")
            if (
                target
                and proposed.get("target_expected_version")
                != prior_topics[target]["summary_version"]
            ):
                raise AnalysisFailure("format")
            changes.append(proposed)
        topic_sources = await topics.apply_topic_updates(
            db, batch.user_id, changes, sources, now=now,
            previous_run_id=(frozen.get("previous_turn") or {}).get("source_run_id"),
        )
        answer_ids = set(
            await db.scalars(
                select(Event.local_run_id).where(
                    Event.batch_id == batch.batch_id, Event.outcome == "answer"
                )
            )
        )
        valid_sources = [row for row in sources if row.local_run_id in answer_ids]
        candidate_sources = set()
        if frozen.get("extract_candidates") and result["candidates"]:
            from assistant_api.models.memory import MemoryScope

            scope = await db.get(MemoryScope, batch.user_id, populate_existing=True)
            if scope is None or scope.enabled:
                offered_memories = {
                    entry["entry_id"] for entry in frozen["related_memories"]
                }
                if any(
                    not isinstance(c, dict)
                    or not set(c.get("related_entry_ids", [])) <= offered_memories
                    for c in result["candidates"]
                ):
                    raise AnalysisFailure("format")
                applied = await memory_candidates.apply_extracted_candidates(
                    db,
                    app.state.memory_store,
                    batch.user_id,
                    result["candidates"],
                    valid_sources,
                    batch_id=batch.batch_id,
                )
                candidate_sources = {entry["source_run_id"] for entry in applied}
        for event in await db.scalars(
            select(Event).where(
                Event.batch_id == batch.batch_id, Event.state.not_in(TERMINAL_STATES)
            )
        ):
            state = outcomes[event.local_run_id]
            if (
                event.local_run_id in topic_sources
                or event.local_run_id in candidate_sources
            ):
                if state != "processed":
                    raise AnalysisFailure("format")
            elif state == "processed":
                # A valid candidate may have been disabled, rejected or recorded by the chat worker.
                # Without even a proposal, silently advancing the cursor would lose the original topic.
                if event.local_run_id not in proposed_candidates:
                    raise AnalysisFailure("format")
                state = "no_memory"
            event.state = state
        await advance_cursor(db, batch.user_id)
        batch.state = "completed"
        batch.finished_at = now
        batch.error_code = None
        release_lease(batch)


async def handle_failure(app, lease, reason, now):
    """Persist explicit pauses or bounded retry; unknown executions retain their reservation and handle."""
    policy = app.state.conversation_memory_executor.limits
    async with app.state.session_factory.begin() as db:
        batch = await fenced_batch(db, lease, now)
        if (
            (batch.state == "prepared" or reason in {"auth", "temporary", "budget", "input_limit", "configuration"})
            and not batch.recovery_only
            and batch.budget_date
        ):
            # The adapter guarantees these faults precede any billable execution. An uncertain
            # dispatch or a failed read of an existing execution retains the reservation.
            await release_unbilled_reservation(db, batch)
        batch.error_code = reason
        release_lease(batch)
        if reason == "format":
            # A malformed terminal body is known to have completed, including a recovered one.
            batch.recovery_only = False
        if reason == "unknown" or (batch.recovery_only and reason == "temporary"):
            batch.state = "recovering"
            batch.next_attempt_at = now + timedelta(minutes=2)
        elif reason in ("auth", "budget", "configuration"):
            batch.state = "paused_" + reason
            batch.next_attempt_at = (
                (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                if reason == "budget"
                else None
            )
        elif reason == "input_limit" or batch.attempts >= policy.max_attempts:
            batch.state = "excluded"
            batch.finished_at = now
            await db.execute(
                update(Event)
                .where(
                    Event.batch_id == batch.batch_id,
                    Event.state.not_in(TERMINAL_STATES),
                )
                .values(state="excluded")
            )
            await advance_cursor(db, batch.user_id)
        else:
            batch.state = "retry_wait"
            batch.next_attempt_at = now + timedelta(
                seconds=30 * 2 ** (batch.attempts - 1)
            )
            batch.model_execution_id = None
            batch.output_envelope = None
            await db.execute(
                update(Event)
                .where(
                    Event.batch_id == batch.batch_id,
                    Event.state.not_in(TERMINAL_STATES),
                )
                .values(state="retry_wait")
            )
        emit_event(
            "conversation_analysis_failure",
            category="queue_failure",
            batch_id=batch.batch_id,
            reason=reason,
            state=batch.state,
            attempt_number=batch.attempts,
        )


async def resume_authorized_batch(db, user_id, batch_id, now):
    """Resume a specific authorized batch after repairing credentials or model configuration."""
    authorized = (
        select(Account.user_id)
        .join(User, User.user_id == Account.user_id)
        .where(
            Account.user_id == user_id,
            Account.analysis_authorized.is_(True),
            User.status == "active",
        )
        .exists()
    )
    changed = await db.execute(
        update(Batch)
        .where(
            Batch.batch_id == batch_id,
            Batch.user_id == user_id,
            Batch.state.in_(("paused_auth", "paused_configuration")),
            Batch.finished_at.is_(None),
            Batch.lease_owner.is_(None),
            authorized,
        )
        .values(state="retry_wait", next_attempt_at=now, error_code=None)
    )
    return changed.rowcount == 1


async def renew(app, lease, clock):
    """Extend ownership during a long network call without holding its database session."""
    seconds = app.state.conversation_memory_executor.limits.lease_seconds
    while True:
        await asyncio.sleep(seconds / 3)
        now = clock()
        async with app.state.session_factory.begin() as db:
            batch = await fenced_batch(db, lease, now)
            batch.lease_expires_at = now + timedelta(seconds=seconds)


async def dispatch(app, lease, state, clock):
    """Read uncertain outcomes or dispatch only the authorized payload covered by this reservation."""
    executor = app.state.conversation_memory_executor
    async with app.state.session_factory.begin() as db:
        batch = await fenced_batch(db, lease, clock())
        execution_id, key = batch.model_execution_id, batch.request_key
        if state not in {"submitted", "recovering"}:
            payload = app.state.memory_store.decrypt(batch.user_id, batch.input_envelope)
            if payload != await source_payload(db, batch, app.state.memory_store, clock()):
                # A change in visibility invalidates both the request and its cost estimate.
                raise AnalysisFailure("temporary")
    if state in {"submitted", "recovering"}:
        if not execution_id:
            raise AnalysisFailure("unknown")
        try:
            response = await executor.recover(lease.user_id, execution_id, key)
        except AnalysisFailure as fault:
            if fault.code in {"format", "input_limit", "configuration"}:
                # The result proves a terminal invalid answer or a rejection before dispatch.
                async with app.state.session_factory.begin() as db:
                    batch = await fenced_batch(db, lease, clock())
                    batch.recovery_only = False
            raise
        if response is None:
            raise AnalysisFailure("unknown")
    else:
        if not execution_id:
            execution_id = await executor.prepare(lease.user_id, key, payload)
        async with app.state.session_factory.begin() as db:
            batch = await fenced_batch(db, lease, clock())
            current = await source_payload(db, batch, app.state.memory_store, clock())
            if current != payload:
                # Never launch an unpaid remote objective holding revoked data. Preparing a
                # fresh objective later is safe because no model execution was submitted.
                raise AnalysisFailure("temporary")
            batch.model_execution_id = execution_id
            batch.state = "submitted"
            batch.recovery_only = True
        try:
            response = await executor.execute(lease.user_id, execution_id, key, payload)
        except AnalysisFailure as exc:
            if exc.code != "unknown":
                # The adapter must distinguish definitive refusal/completion from a lost response.
                async with app.state.session_factory.begin() as db:
                    batch = await fenced_batch(db, lease, clock())
                    batch.recovery_only = False
            raise
    await record_output(app, lease, response, clock())


async def process_one(app, owner, *, clock=utc_now):
    """Run one bounded batch, persisting remote results before any local semantic writes."""
    lease = await claim(app, owner, clock())
    if not lease:
        return False
    renewal = asyncio.create_task(renew(app, lease, clock))
    try:
        state = await reserve(app, lease, clock())
        if state == "paused_budget":
            return False
        if state == "completed":
            return True
        if state != "saved":
            await dispatch(app, lease, state, clock)
        try:
            await apply_output(app, lease, clock())
        except (ValueError, KeyError, TypeError) as err:
            raise AnalysisFailure("format") from err
        except AssistantError as err:
            # Validation conflicts need a fresh version and narrowly scoped model output;
            # operational failures leave the saved envelope intact for reapplication.
            if 400 <= err.status_code < 500:
                raise AnalysisFailure("format") from err
            raise
        return True
    except LeaseLost:
        return False
    except AnalysisFailure as err:
        try:
            await handle_failure(app, lease, err.code, clock())
        except LeaseLost:
            # A newer worker or an authorization revocation now owns the outcome.
            return False
        return False
    finally:
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)


async def worker_loop(app, owner, stop):
    """Poll analysis independently so a remote wait cannot block notifications, captures or follow-ups."""
    while not stop.is_set():
        try:
            await process_one(app, owner)
        except Exception:
            emit_event(
                "conversation_analysis_worker_failure",
                level="error",
                category="queue_failure",
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass
