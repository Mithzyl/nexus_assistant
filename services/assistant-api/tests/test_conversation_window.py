"""Check the Assistant request at the boundary with the model platform."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from assistant_api.models import NexusRun
from assistant_api.services import intake_history, matter_plan, operation_intake
from conftest import auth

WHEN = datetime(2035, 6, 2, 12, tzinfo=UTC)


async def insert_turn(db, owner, index, *, text=None):
    """Save an old compatible public answer at a fixed completion time."""
    instant = WHEN + timedelta(minutes=index)
    turn = NexusRun(
        user_id=owner,
        purpose=matter_plan.PURPOSE,
        status="succeeded",
        created_at=instant,
        completed_at=instant,
        request_text="private system prompt",
        idempotency_key=f"window-turn-{index}",
        context_json={
            "text": text or f"原话{index}",
            "unified_intake_result": {"outcome": "answer", "answer": f"回答{index}"},
            "api_flow": {
                "receipts": [{"receipt_id": f"receipt-{index}", "status": "succeeded"}]
            },
        },
    )
    db.add(turn)
    await db.flush()
    return turn


async def test_two_complete_turns_and_explicit_parent_at_soft_limit(
    harness, monkeypatch
):
    """Three distinct protected turns survive trimming, including long originals and receipt IDs."""
    monkeypatch.setattr(intake_history, "TASK_INPUT_CHARACTER_BUDGET", 1)
    async with harness.app.state.session_factory() as db:
        rows = [
            await insert_turn(db, harness.user_a, i, text="原话" * 500 + str(i))
            for i in range(4)
        ]
        ranks = []
        selected = await operation_intake.message_history(
            db,
            SimpleNamespace(user_id=harness.user_a),
            "继续",
            rows[0].local_run_id,
            source_priority=ranks,
        )
        msg = intake_history.model_task_payload(
            {
                "history": selected,
                "api_flow": {"history_source_priority": ranks},
                "topic_catalog": [],
                "current_message": {"text": "继续"},
                "memory_context": {},
                "reply_to_run_id": rows[0].local_run_id,
            }
        )
        assert [r["source_run_id"] for r in msg["history"]] == [
            rows[i].local_run_id for i in (0, 2, 3)
        ]
        for entry, i in zip(msg["history"], (0, 2, 3)):
            assert entry["messages"][0]["text"] == rows[i].context_json["text"]
            assert entry["references"][0]["receipt_id"] == f"receipt-{i}"
        assert (
            list(msg).index("topic_catalog")
            < list(msg).index("memory_context")
            < list(msg).index("history")
        )


async def test_new_intake_contains_authorized_catalog_even_on_first_turn(harness):
    """Run the normal App endpoint and inspect exactly what its isolated fake Nexus received."""
    harness.fake.final_text = '{"decision":"answer","answer":"收到","cards":[]}'
    response = await harness.client.post(
        "/api/v1/matters/intake",
        headers=auth(harness.token_a),
        json={"text": "你好", "idempotency_key": "first-with-catalog"},
    )
    assert response.status_code == 200
    wire = next(
        call for call in harness.fake.calls if call["path"] == "/api/v1/app/runs"
    )
    msg = json.loads(json.loads(wire["body"])["user_request"])
    assert msg["topic_catalog"] == []
    assert msg["history"] == [] and msg["current_message"]["text"] == "你好"


async def test_cursor_hole_does_not_read_later_terminal_events_as_backlog(harness):
    """Protect the newest two plus an older retry, regardless of where contiguous processing stopped."""
    from assistant_api.models.conversation_memory import (
        ConversationMemoryAccount,
        ConversationMemoryEvent,
    )

    async with harness.app.state.session_factory.begin() as db:
        owner = harness.user_a
        db.add(
            ConversationMemoryAccount(
                user_id=owner, next_sequence=107, memory_processed_through_sequence=101
            )
        )
        rows = {}
        for sequence, state in [
            (102, "retry_wait"),
            (103, "processed"),
            (104, "no_memory"),
            (105, "processed"),
            (106, "pending"),
        ]:
            rows[sequence] = await insert_turn(db, owner, sequence)
            db.add(
                ConversationMemoryEvent(
                    user_id=owner,
                    local_run_id=rows[sequence].local_run_id,
                    memory_event_sequence=sequence,
                    state=state,
                    completed_at=WHEN,
                    outcome="answer",
                )
            )
        await db.flush()
        history = await operation_intake.message_history(
            db, SimpleNamespace(user_id=owner), "原话", None
        )
        assert [entry["source_run_id"] for entry in history] == [
            rows[i].local_run_id for i in (102, 105, 106)
        ]


async def test_app_request_limit_rejects_before_remote_creation(harness, monkeypatch):
    """An unshrinkable protected input reports a local error and sends no paid request."""
    monkeypatch.setattr(intake_history, "NEXUS_APP_REQUEST_CHARACTER_LIMIT", 1000)
    response = await harness.client.post(
        "/api/v1/matters/intake",
        headers=auth(harness.token_a),
        json={"text": "继续", "idempotency_key": "over-app-limit"},
    )
    assert response.status_code == 422 and "分开提问" in response.text
    assert not any(call["path"] == "/api/v1/app/runs" for call in harness.fake.calls)


def test_actual_44000_character_limit_only_removes_whole_optional_turns():
    """Force real-sized eviction using old replies, retaining current definitions and entity identities."""
    turns = [
        {
            "source_run_id": str(i),
            "messages": [
                {"origin": "user", "text": "记录" + str(i)},
                {"origin": "assistant", "text": "完整回答" * 1750},
            ],
            "references": [{"receipt_id": f"receipt-{i}"}],
        }
        for i in range(8)
    ]
    ctx = {
        "operation_index": {"catalog": "真实目录"},
        "api_operations": [{"operation_id": "create_schedule"}],
        "components": {"schemas": {"schedule": {"type": "object"}}},
        "card_schema": {"type": "object"},
        "caller_workflow": {"application_protocol_instructions": "先读再改。" * 600},
        "history": turns,
        "topic_catalog": [],
        "memory_context": {},
        "api_flow": {"history_source_priority": [str(i) for i in reversed(range(8))]},
        "current_message": {"text": "往后推两小时"},
        "reply_to_run_id": "0",
    }
    sent = intake_history.model_task_payload(ctx)
    assert 3 <= len(sent["history"]) < 8
    assert {e["source_run_id"] for e in sent["history"]} >= {"0", "6", "7"}
    assert all(e == turns[int(e["source_run_id"])] for e in sent["history"])
    assert all(
        sent[k] == ctx[k]
        for k in (
            "operation_index",
            "api_operations",
            "components",
            "card_schema",
            "current_message",
        )
    )
    assert (
        intake_history.encoded_length(sent)
        + len(ctx["caller_workflow"]["application_protocol_instructions"])
        <= 44000
    )


async def test_new_chat_reads_topic_created_by_completed_conversations(
    harness, tmp_path, monkeypatch
):
    """Enable analysis before the first chat, commit a batch and return to the topic through a new fake Agent."""
    import base64
    from assistant_api.models.conversation_memory import ConversationMemoryAccount
    from assistant_api.services import (
        conversation_batches,
        conversation_topics,
        run_service,
    )
    from assistant_api.services.memory_repository import MemoryStore
    from test_conversation_batches import MockAnalyzer

    class Clock(datetime):
        """Give conversation completion, topic expiry and batch triggers the same fixed business clock."""

        @classmethod
        def now(cls, tz=None):
            return WHEN.astimezone(tz) if tz else WHEN.replace(tzinfo=None)

    monkeypatch.setattr(run_service, "datetime", Clock)
    monkeypatch.setattr(operation_intake, "datetime", Clock)
    monkeypatch.setattr(conversation_topics, "utc_now", lambda: WHEN)
    h = harness
    path = tmp_path / "isolated.key"
    path.write_bytes(base64.urlsafe_b64encode(bytes(32)))
    h.app.state.memory_store = MemoryStore(h.app.state.session_factory, path)

    async def submit(key, user_text, answer):
        """Return the local receipt and the first message of this particular simulated App run."""
        h.fake.final_text = json.dumps(
            {"decision": "answer", "answer": answer, "cards": []}, ensure_ascii=False
        )
        response = await h.client.post(
            "/api/v1/matters/intake",
            headers=auth(h.token_a),
            json={"text": user_text, "idempotency_key": key},
        )
        assert response.status_code == 200, response.text
        wire = next(
            c for c in reversed(h.fake.calls) if c["path"] == "/api/v1/app/runs"
        )
        return response.json()["local_run_id"], json.loads(
            json.loads(wire["body"])["user_request"]
        )

    analyzer = MockAnalyzer()
    analyzer.limits = conversation_batches.BatchPolicy()
    h.app.state.conversation_memory_executor = analyzer
    first, initial = await submit(
        "journey-first", "海陵岛旅行取车已定", "当时报价是1,500元。"
    )
    assert initial["topic_catalog"] == initial["history"] == []
    work, _ = await submit("journey-work", "换个话题，讨论工作周会", "已讨论工作周会。")
    other, _ = await submit("journey-other", "准备工作周报", "已讨论周报。")
    async with h.app.state.session_factory.begin() as db:
        account = await db.get(ConversationMemoryAccount, h.user_a)
        assert account and account.analysis_authorized and account.analysis_version == 0
    analyzer.proposed = {
        "outcomes": {first: "processed", work: "unassigned", other: "no_memory"},
        "topic_updates": [
            {
                "action": "create",
                "topic_title": "海陵岛旅行",
                "topic_scope": "元旦出行",
                "source_run_ids": [first],
                "facts": [
                    {"action": "add", "text": "旅行取车已定", "source_run_id": first}
                ],
            }
        ],
    }
    clock = WHEN + timedelta(minutes=3)
    assert await conversation_batches.schedule(h.app, now=clock) == 1
    assert await conversation_batches.process_one(h.app, "worker", clock=lambda: clock)
    _, returned = await submit(
        "journey-return", "之前海陵岛那段怎么走？", "可继续查看当时的安排。"
    )
    assert set(turn["source_run_id"] for turn in returned["history"]) == {work, other}
    assert (
        len(returned["topic_catalog"]) == 1
        and returned["topic_catalog"][0]["topic_title"] == "海陵岛旅行"
    )
    assert "1,500" not in json.dumps(returned, ensure_ascii=False)
    topic = returned["topic_catalog"][0]["topic_id"]
    history = await h.client.get(
        f"/api/v1/conversation-topics/{topic}/history", headers=auth(h.token_a)
    )
    assert (
        history.json()["items"][0]["source_run_id"] == first
        and "1,500元" in history.text
    )
