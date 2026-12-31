"""Targeted checks for owned topic history and incremental topic updates."""

from datetime import UTC, datetime, timedelta
import json

import pytest
from sqlalchemy import select

from assistant_api.models import NexusRun, Matter
from assistant_api.services import conversation_topics as topics, matter_plan
from assistant_api.models.conversation_topics import ConversationTopic, TopicSourceRun
from assistant_api.core.errors import ConflictError
from conftest import auth

NOW = datetime(2026, 12, 2, 8, tzinfo=UTC)


async def conversation(db, owner, title, *, day=0, answer="当时是1,500元", matter_id=None):
    """Create a completed user-visible turn with private metadata to test projection."""
    stamp = NOW + timedelta(days=day)
    row = NexusRun(
        user_id=owner,
        purpose=matter_plan.PURPOSE,
        status="succeeded",
        context_json={
            "text": title,
            "caller_processed": True,
            "api_flow": {
                "matter_id": matter_id,
                "visible_result": {
                    "operation_id": "hotel_quote",
                    "status": "succeeded",
                    "data": {
                        "price": "1,500元",
                        "authorization": "private-credential",
                        "reasoning": "private-thought",
                    },
                },
            },
        },
        request_text="private-system-prompt",
        idempotency_key=title + str(day),
        created_at=stamp,
        completed_at=stamp,
        result_json={"final_text": json.dumps({"decision": "answer", "answer": answer, "cards": []})},
    )
    db.add(row)
    await db.flush()
    return row


def create_update(run, title="元旦广东旅行", facts=None, **extra):
    """Build one source-backed topic creation proposal."""
    return {
        "action": "create",
        "topic_title": title,
        "topic_scope": title,
        "source_run_ids": [run.local_run_id],
        "facts": [{"action": "add", "text": s, "source_run_id": run.local_run_id} for s in (facts or [])],
        **extra,
    }


@pytest.mark.asyncio
async def test_travel_work_travel_and_currency(harness):
    """Keep independent facts and an alias, recover the old quotation with account isolation."""
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        travel = await conversation(db, owner, "取车已定，第二晚住佛山。")
        work = await conversation(db, owner, "下周讨论工作")
        more = await conversation(db, owner, "第二晚改住中山")
        await topics.apply_topic_updates(
            db,
            owner,
            [create_update(travel, facts=["取车已定", "第二晚住佛山"]), create_update(work, "工作汇报准备")],
            [travel, work],
            now=NOW,
        )
        catalog = await topics.topic_catalog(db, owner, now=NOW)
        topic = next(t for t in catalog if t["topic_title"] == "元旦广东旅行")
        proposal = {
            "action": "update",
            "topic_id": topic["topic_id"],
            "expected_version": 1,
            "source_run_ids": [more.local_run_id],
            "aliases": ["海陵岛行程"],
            "facts": [
                {
                    "action": "replace",
                    "previous_text": "第二晚住佛山",
                    "text": "第二晚住中山",
                    "source_run_id": more.local_run_id,
                }
            ],
        }
        await topics.apply_topic_updates(db, owner, [proposal], [more], now=NOW)
        await db.commit()
    url = "/api/v1/conversation-topics/" + topic["topic_id"]
    result = (await harness.client.get(url, headers=auth(harness.token_a))).json()
    assert result["summary_version"] == 2 and result["aliases"] == ["海陵岛行程"]
    assert "取车已定" in result["topic_summary"] and "第二晚住中山" in result["topic_summary"]
    assert (await harness.client.get(url, headers=auth(harness.token_b))).status_code == 404
    r = await harness.client.get(url + "/history", params={"limit": 1}, headers=auth(harness.token_a))
    assert r.status_code == 200
    page = r.json()
    assert page["next_cursor"]
    older = (
        await harness.client.get(
            url + "/history",
            params={"cursor": page["next_cursor"], "limit": 1},
            headers=auth(harness.token_a),
        )
    ).json()
    text = json.dumps([page, older], ensure_ascii=False)
    assert "1,500元" in text and "private-" not in text
    assert page["items"][0]["source_run_id"] != older["items"][0]["source_run_id"]


@pytest.mark.asyncio
async def test_lifetime_closed_formal_and_capacity(harness):
    """Keep archived matters closed, limit live temporary topics and expire by discussion time."""
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        matter = Matter(user_id=owner, title="已结束的旅行", status="archived")
        db.add(matter)
        await db.flush()
        old = await conversation(db, owner, "再谈旧旅程", matter_id=matter.matter_id)
        await topics.apply_topic_updates(
            db, owner, [create_update(old, topic_type="formal", matter_id=matter.matter_id)], [old], now=NOW
        )
        first = await db.scalar(select(ConversationTopic))
        assert first.topic_type == "temporary" and first.matter_id is None
        for index in range(9):
            turn = await conversation(db, owner, f"另一次旅行{index}", day=1)
            await topics.apply_topic_updates(
                db, owner, [create_update(turn, f"独立旅程{index}")], [turn], now=NOW + timedelta(days=1)
            )
        assert len(await topics.topic_catalog(db, owner, now=NOW + timedelta(days=1))) == 8
        assert not await topics.topic_catalog(db, owner, now=NOW + timedelta(days=16))
        assert matter.status == "archived"


@pytest.mark.parametrize("scenario", ["formal", "same_source", "explicit", "overlap", "alias", "unbound_copy"])
async def test_duplicate_creation_requires_update_of_active_topic(harness, scenario):
    """Require the original versioned topic even if the model renames a continuing discussion."""
    owner = harness.user_a
    async with harness.app.state.session_factory.begin() as db:
        options = {}
        if scenario in ("formal", "unbound_copy"):
            matter = Matter(user_id=owner, title="元旦旅行")
            db.add(matter)
            await db.flush()
            options = {"matter_id": matter.matter_id, "topic_type": "formal"}
        first = await conversation(db, owner, "第二晚住佛山，取车已定", matter_id=options.get("matter_id"))
        create = create_update(first, "海陵岛三晚住宿", topic_scope="元旦海陵岛旅行计划",
                               aliases=["海陵岛订房"], **options)
        await topics.apply_topic_updates(db, owner, [create], [first], now=NOW)
        if scenario == "unbound_copy":
            options = {}
        next_turn = await conversation(db, owner, "第二晚改住中山", matter_id=options.get("matter_id"))
        title, scope = "中山住宿", "新的住宿安排"
        if scenario == "same_source":
            next_turn, scope = first, create["topic_scope"]
        elif scenario == "explicit":
            next_turn.context_json = {**next_turn.context_json, "api_flow": {"reply_to_run_id": first.local_run_id}}
        elif scenario in ("overlap", "unbound_copy"):
            title, scope = "海陵岛三晚住宿安排", "元旦海陵岛旅行计划调整"
        elif scenario == "alias":
            title, scope = "海陵岛订房", create["topic_scope"]
        with pytest.raises(ConflictError) as refused:
            await topics.apply_topic_updates(
                db, owner, [create_update(next_turn, title, topic_scope=scope, **options)], [next_turn], now=NOW)
        assert refused.value.code == "topic_already_active"
        existing, = list(await db.scalars(select(ConversationTopic)))
        assert existing.summary_version == 1


async def test_restore_and_unrelated_turn_keep_separate_topic_ids(harness):
    """An unrelated next turn remains independent, and restore keeps the old identity and facts."""
    owner = harness.user_a
    async with harness.app.state.session_factory.begin() as db:
        first = await conversation(db, owner, "旅行取车已定")
        await topics.apply_topic_updates(db, owner, [create_update(first, facts=["取车已定"])], [first], now=NOW)
        original = await db.scalar(select(ConversationTopic))
        work = await conversation(db, owner, "讨论周会")
        await topics.apply_topic_updates(db, owner, [create_update(work, "工作安排")], [work],
                                         now=NOW, previous_run_id=first.local_run_id)
        await topics.apply_topic_updates(db, owner, [{
            "action": "archive", "topic_id": original.topic_id, "expected_version": 1,
        }], [], now=NOW)
        assert original.status == "archived"
        later = await conversation(db, owner, "继续旅行安排", day=1)
        await topics.apply_topic_updates(db, owner, [{
            "action": "restore", "topic_id": original.topic_id, "expected_version": 2,
            "source_run_ids": [later.local_run_id],
        }], [later], now=NOW + timedelta(days=1))
        assert original.status == "active" and original.summary_version == 3
        assert original.topic_summary == "取车已定" and await db.get(TopicSourceRun, (original.topic_id, later.local_run_id))
        assert len(await topics.topic_catalog(db, owner, now=NOW + timedelta(days=1))) == 2


async def test_new_discussion_of_closed_matter_does_not_reopen_it(harness):
    """Revisiting a closed formal topic may still start an unbound, temporary discussion."""
    owner = harness.user_a
    async with harness.app.state.session_factory.begin() as db:
        matter = Matter(user_id=owner, title="已完成行程")
        db.add(matter)
        await db.flush()
        past = await conversation(db, owner, "上次去海陵岛", matter_id=matter.matter_id)
        create = create_update(past, "海陵岛", topic_type="formal", matter_id=matter.matter_id)
        await topics.apply_topic_updates(db, owner, [create], [past], now=NOW)
        original = await db.scalar(select(ConversationTopic))
        matter.status = "archived"
        later = await conversation(db, owner, "这次还去海陵岛")
        await topics.apply_topic_updates(db, owner, [{
            "action": "update", "topic_id": original.topic_id, "expected_version": 1,
            "source_run_ids": [later.local_run_id],
        }], [later], now=NOW)
        live, = await topics.topic_catalog(db, owner, now=NOW)
        current = await db.get(ConversationTopic, live["topic_id"])
        assert current.topic_id != original.topic_id and current.matter_id is None
        assert current.topic_type == "temporary" and matter.status == "archived"


@pytest.mark.asyncio
async def test_agent_grants_global_cursor_and_long_turn(harness):
    """Exercise the actual HTTP endpoints with server-owned execution identity, page grants and guessed IDs."""
    from functools import partial
    import httpx
    from assistant_api.services.execution_context import dispatch_local
    from assistant_api.services.api_operations import OperationCatalog

    catalog = OperationCatalog(harness.app)
    assert {
        "get_topic_catalog",
        "get_topic_context",
        "get_topic_history",
        "search_topic_archive",
        "search_conversation_history",
    } <= catalog.operations.keys()
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        travel = await conversation(db, owner, "海岛行程" * 1300)
        work = await conversation(db, owner, "工作结论")
        stranger = await conversation(db, harness.user_b, "他人报价")
        await topics.apply_topic_updates(db, owner, [create_update(travel)], [travel], now=NOW)
        topic_id = await db.scalar(select(ConversationTopic.topic_id))
        task = NexusRun(
            user_id=owner,
            purpose=matter_plan.PURPOSE,
            status="running",
            idempotency_key="running",
            request_text=json.dumps({"history": [{"source_run_id": work.local_run_id}], "topic_catalog": []}),
            context_json={"api_flow": {"receipts": []}},
        )
        db.add(task)
        await db.commit()
        local_id = task.local_run_id
        travel_id = travel.local_run_id
        foreign_id = stranger.local_run_id
    dispatch = partial(dispatch_local, harness.app, user_id=owner, local_run_id=local_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dispatch), base_url="http://pa") as client:
        detail = "/api/v1/conversation-topics/" + topic_id
        assert (await client.get(detail)).status_code == 404
        for identifier in (travel_id, foreign_id):
            assert (
                await client.get("/api/v1/conversation-history", params={"source_run_id": identifier})
            ).status_code == 404
        assert (
            await client.get("/api/v1/conversation-history/" + work.local_run_id + "/original-message")
        ).json() == {"source_run_id": work.local_run_id, "message": "工作结论"}
        page = (await client.get("/api/v1/conversation-history", params={"query": "海岛"})).json()
        assert page["items"][0]["fragment_format"] == "json_text"
        cursor = page["next_cursor"]
        assert (
            await client.get("/api/v1/conversation-history", params={"query": "海岛", "cursor": cursor})
        ).status_code == 404
        async with harness.app.state.session_factory() as db:
            task = await db.get(NexusRun, local_id)
            task.context_json = {
                "api_flow": {
                    "receipts": [
                        {"operation_id": "search_conversation_history", "status": "succeeded", "data": page},
                        {
                            "operation_id": "get_topic_catalog",
                            "status": "succeeded",
                            "data": {"items": [{"topic_id": topic_id}]},
                        },
                    ]
                }
            }
            await db.commit()
        assert (await client.get(detail)).status_code == 200
        next_page = (
            await client.get("/api/v1/conversation-history", params={"query": "海岛", "cursor": cursor})
        ).json()
        full = json.loads(page["items"][0]["text"] + next_page["items"][0]["text"])
        assert full["user_message"] == "海岛行程" * 1300
        assert full["visible_result"] == {"price": "1,500元"}
        assert (await client.get("/api/v1/conversation-history", params={"query": "他人报价"})).json()[
            "items"
        ] == []


@pytest.mark.asyncio
async def test_split_merge_and_three_way_fact_conflict(harness):
    """Retain the old identity and provenance after splitting/merging, and rebase only unrelated changes."""
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        travel = await conversation(db, owner, "取车已定")
        hotel = await conversation(db, owner, "海岛酒店待定")
        new = await conversation(db, owner, "海岛酒店入住三晚")
        await topics.apply_topic_updates(
            db, owner, [create_update(travel, facts=["已定取车"])], [travel], now=NOW
        )
        original = await db.scalar(select(ConversationTopic))
        base = {
            "action": "update",
            "topic_id": original.topic_id,
            "expected_version": 1,
            "source_run_ids": [hotel.local_run_id],
            "facts": [{"action": "add", "text": "酒店待定", "source_run_id": hotel.local_run_id}],
        }
        old = await topics.batch_topic_context(db, owner, original.topic_id, now=NOW)
        await topics.apply_topic_updates(db, owner, [base], [hotel], now=NOW)
        current = await topics.batch_topic_context(db, owner, original.topic_id, now=NOW)
        update = {
            **base,
            "facts": [
                {
                    "action": "replace",
                    "previous_text": "已定取车",
                    "text": "改为乘车",
                    "source_run_id": hotel.local_run_id,
                }
            ],
        }
        assert topics.rebase_topic_update(update, old, current)["expected_version"] == 2
        with pytest.raises(ConflictError):
            topics.rebase_topic_update(update, old, {**current, "facts": []})
        await topics.apply_topic_updates(
            db,
            owner,
            [
                {
                    "action": "split",
                    "topic_id": original.topic_id,
                    "expected_version": 2,
                    "source_run_ids": [new.local_run_id],
                    "topic_title": "海岛住宿安排",
                    "topic_scope": "酒店",
                    "move_run_ids": [hotel.local_run_id],
                }
            ],
            [new],
            now=NOW,
        )
        child = await db.scalar(
            select(ConversationTopic).where(ConversationTopic.topic_id != original.topic_id)
        )
        assert child.topic_summary == "酒店待定" and original.topic_summary == "已定取车"
        assert (await db.get(TopicSourceRun, (child.topic_id, hotel.local_run_id))).previous_topic_ids == [
            original.topic_id
        ]
        await topics.apply_topic_updates(
            db,
            owner,
            [
                {
                    "action": "merge",
                    "topic_id": child.topic_id,
                    "expected_version": 1,
                    "target_topic_id": original.topic_id,
                    "target_expected_version": 3,
                }
            ],
            [],
            now=NOW,
        )
        assert child.redirect_topic_id == original.topic_id
        assert "酒店待定" in original.topic_summary and "已定取车" in original.topic_summary
        assert await db.get(NexusRun, hotel.local_run_id)


@pytest.mark.asyncio
async def test_same_name_formal_bounds_and_saved_receipt_filters(harness, monkeypatch):
    """Two current matters can share a title; entity and receipt lookups use delivered records only."""
    monkeypatch.setattr(topics, "utc_now", lambda: NOW)
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        matters = [Matter(user_id=owner, title="五月海岛旅行") for _ in range(2)]
        db.add_all(matters)
        await db.flush()
        runs = []
        for i, matter in enumerate(matters):
            turn = await conversation(db, owner, f"同名旅行安排{i}", matter_id=matter.matter_id)
            flow = turn.context_json["api_flow"]
            turn.context_json = {
                **turn.context_json,
                "api_flow": {
                    **flow,
                    "receipts": [
                        {
                            "operation_id": "create_todo",
                            "status": "succeeded",
                            "business_receipts": [
                                {
                                    "record_id": f"todo-{i}",
                                    "receipt_id": f"saved-{i}",
                                    "label": "已新增待办",
                                    "title": "预订酒店",
                                }
                            ],
                        }
                    ],
                },
            }
            await topics.apply_topic_updates(
                db,
                owner,
                [create_update(turn, "五月海岛旅行", topic_type="formal", matter_id=matter.matter_id)],
                [turn],
                now=NOW,
            )
            runs.append(turn.local_run_id)
        rows = list(
            await db.scalars(select(ConversationTopic).where(ConversationTopic.topic_type == "formal"))
        )
        assert len({t.topic_id for t in rows}) == 2
        await db.commit()
    for params in ({"entity_id": "todo-0"}, {"receipt_id": "saved-0"}, {"entity_id": matters[0].matter_id}):
        response = await harness.client.get(
            "/api/v1/conversation-history", params=params, headers=auth(harness.token_a)
        )
        assert response.status_code == 200
        assert [r["source_run_id"] for r in response.json()["items"]] == [runs[0]]


@pytest.mark.asyncio
async def test_first_twelve_authorized_topic_pages_and_original_history(harness, monkeypatch):
    """A new agent sees twelve topics, then discovers the rest once and expands their actual saved history."""
    from functools import partial
    import httpx
    from assistant_api.services.execution_context import dispatch_local

    monkeypatch.setattr(topics, "utc_now", lambda: NOW)
    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        turns = []
        for i in range(14):
            args = {}
            matter_id = None
            if i < 8:
                matter = Matter(user_id=owner, title=f"出行正式事项{i}")
                db.add(matter)
                await db.flush()
                matter_id = matter.matter_id
                args = {"topic_type": "formal", "matter_id": matter_id}
            turn = await conversation(db, owner, f"旧报价来源{i}", day=-13 + i, matter_id=matter_id)
            await topics.apply_topic_updates(
                db, owner, [create_update(turn, f"出行安排{i}", **args)], [turn], now=NOW
            )
            turns.append(turn)
        initial = await topics.topic_catalog(db, owner, continuation_run_id=turns[0].local_run_id, now=NOW)
        assert len(initial) == 12 and initial[0]["topic_title"] == "出行安排0"
        bound_catalog = await topics.topic_catalog(
            db, owner, matter_id=turns[1].context_json["api_flow"]["matter_id"], now=NOW
        )
        assert [entry["topic_title"] for entry in bound_catalog] == ["出行安排1"]
        task = NexusRun(
            user_id=owner,
            purpose=matter_plan.PURPOSE,
            status="running",
            idempotency_key="topic-pagination",
            request_text=json.dumps({"topic_catalog": initial}),
            context_json={"api_flow": {"receipts": []}},
        )
        db.add(task)
        await db.commit()
        local_id = task.local_run_id
    dispatch = partial(dispatch_local, harness.app, user_id=owner, local_run_id=local_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dispatch), base_url="http://pa") as agent:
        next_page = (await agent.get("/api/v1/conversation-topics", params={"limit": 1})).json()
        initial_ids = {t["topic_id"] for t in initial}
        assert len(next_page["items"]) == 1 and next_page["next_cursor"]
        async with harness.app.state.session_factory() as db:
            task = await db.get(NexusRun, local_id)
            task.context_json = {
                "api_flow": {
                    "receipts": [
                        {"operation_id": "get_topic_catalog", "status": "succeeded", "data": next_page}
                    ]
                }
            }
            await db.commit()
        last_page = (
            await agent.get(
                "/api/v1/conversation-topics", params={"limit": 1, "cursor": next_page["next_cursor"]}
            )
        ).json()
        assert last_page["next_cursor"] is None and len(last_page["items"]) == 1
        extra = [*next_page["items"], *last_page["items"]]
        assert len(initial_ids | {t["topic_id"] for t in extra}) == 14
        first = extra[0]
        retrieved = await agent.get("/api/v1/conversation-topics/" + first["topic_id"] + "/history")
        assert retrieved.status_code == 200 and retrieved.json()["items"][0]["user_message"] == first[
            "topic_title"
        ].replace("出行安排", "旧报价来源")


@pytest.mark.asyncio
async def test_pending_proposal_can_link_but_cannot_confirm_topic_fact(harness):
    """An unresolved proposal remains retrievable as a source, and cannot justify a confirmed fact."""
    from assistant_api.core.errors import InvalidRequestError

    owner = harness.user_a
    async with harness.app.state.session_factory() as db:
        turn = await conversation(db, owner, "也许第二晚去中山？")
        turn.context_json = {
            "text": "也许第二晚去中山？",
            "unified_intake_result": {
                "outcome": "needs_clarification",
                "clarify": "第二晚确定入住中山吗？",
                "pending_context": {},
            },
        }
        with pytest.raises(InvalidRequestError):
            async with db.begin_nested():
                await topics.apply_topic_updates(
                    db, owner, [create_update(turn, facts=["第二晚确认入住中山"])], [turn], now=NOW
                )
        await topics.apply_topic_updates(db, owner, [create_update(turn)], [turn], now=NOW)
        topic = await db.scalar(select(ConversationTopic))
        assert topic.topic_summary == ""
        assert await db.get(TopicSourceRun, (topic.topic_id, turn.local_run_id))


@pytest.mark.asyncio
async def test_database_assigns_persistent_topic_uuid_without_client_default(harness):
    """A direct SQL writer omits the ID and gets two distinct canonical UUIDs that survive commit."""
    from uuid import UUID
    from sqlalchemy import text

    insert_topic = text("""
        INSERT INTO conversation_topics
            (user_id, topic_type, topic_title, topic_scope, topic_summary, summary_facts,
             summary_version, status, last_discussed_at, created_at, updated_at)
        VALUES
            (:owner, 'temporary', :title, '交通', '', '[]', 1, 'active', :now, :now, :now)
        RETURNING topic_id
    """)
    async with harness.app.state.session_factory() as db:
        identifiers = [
            await db.scalar(insert_topic, {"owner": harness.user_a, "title": title, "now": NOW.isoformat()})
            for title in ("广西公交出行", "广东公交出行")
        ]
        await db.commit()
    assert identifiers[0] != identifiers[1]
    assert all(
        UUID(identifier).version == 4 and str(UUID(identifier)) == identifier for identifier in identifiers
    )
    async with harness.app.state.session_factory() as db:
        assert set(await db.scalars(select(ConversationTopic.topic_id))) == set(identifiers)
