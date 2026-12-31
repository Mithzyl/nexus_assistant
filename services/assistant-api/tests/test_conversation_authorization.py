"""Verify new-turn eligibility and owner revocation across real intake and isolated background workers."""

import base64
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from assistant_api.models import NexusRun
from assistant_api.models.base import utc_now
from assistant_api.models.conversation_memory import (
    ConversationMemoryAccount,
    ConversationMemoryBatch,
    ConversationMemoryDailyUsage,
    ConversationMemoryEvent,
)
from assistant_api.services import conversation_batches as batches
from assistant_api.services.memory_repository import MemoryStore
from conftest import auth
from test_conversation_batches import MockAnalyzer


@pytest.fixture
async def isolated(harness, tmp_path):
    """Give a pair of local users an isolated encryption key and keep automatic analysis off initially."""
    path = tmp_path / "isolated.key"
    path.write_bytes(base64.urlsafe_b64encode(bytes(32)))
    harness.app.state.memory_store = MemoryStore(harness.app.state.session_factory, path)
    assert harness.app.state.conversation_memory_executor is None
    return harness


def enable_service(h):
    """Simulate configuring the service without modifying any account."""
    analyzer = MockAnalyzer()
    analyzer.limits = batches.BatchPolicy(quiet_seconds=1)
    h.app.state.conversation_memory_executor = analyzer
    return analyzer


async def submit(h, text, *, mode="sync_chat"):
    """Submit via the real intake so replay and async preparation use their original permissions."""
    h.fake.final_text = json.dumps({"decision": "answer", "answer": "收到。", "cards": []})
    response = await h.client.post(
        "/api/v1/matters/intake", headers=auth(h.token_a),
        json={"text": text, "idempotency_key": str(uuid4()), "entry_mode": mode},
    )
    assert response.status_code in {200, 202}, response.text
    return response.json()["local_run_id"]


async def change(h, enabled, version):
    """Exercise the authenticated user command, never a direct database toggle."""
    response = await h.client.post(
        "/api/v1/memory/commands", headers=auth(h.token_a),
        json={"action": "conversation_analysis", "enabled": enabled,
              "expected_version": version, "key": str(uuid4())},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"enabled": enabled, "version": version + 1}


async def test_global_off_no_retroactive_analysis_or_previous_turn(isolated):
    """A disabled-period turn remains visible in chat but never enters the first automatic request."""
    h = isolated
    old = await submit(h, "启动服务以前的原话")
    analyzer = enable_service(h)
    now = utc_now() + timedelta(minutes=5)
    assert not await batches.schedule(h.app, now=now)
    new = await submit(h, "只整理这轮新对话")
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "local", clock=lambda: now)
    assert [turn["source_run_id"] for turn in analyzer.payload["turns"]] == [new]
    assert analyzer.payload["previous_turn"] is None
    assert old not in str(analyzer.payload) and "启动服务以前" not in str(analyzer.payload)
    assert "analysis_authorization_version" not in str(h.fake.calls)


@pytest.mark.parametrize("phase", ["pending", "prepared", "submitted", "saved"])
async def test_revoke_blocks_late_results_and_never_resumes_old_batch(isolated, phase):
    """Revoke before and after dispatch, preserve incurred cost, fence stale workers and skip intervening chats."""
    h = isolated
    analyzer = enable_service(h)
    now = utc_now() + timedelta(minutes=5)
    before = await submit(h, "撤销前未整理")
    if phase != "pending":
        assert await batches.schedule(h.app, now=now) == 1
        lease = await batches.claim(h.app, "old-worker", now)
        state = await batches.reserve(h.app, lease, now)
        if phase == "saved":
            await batches.dispatch(h.app, lease, state, lambda: now)
        elif phase == "submitted":
            async with h.app.state.session_factory.begin() as db:
                batch = await batches.fenced_batch(db, lease, now)
                batch.state, batch.recovery_only = "submitted", True
    await change(h, False, 0)
    during = await submit(h, "关闭期间的原话")
    await change(h, True, 1)
    assert not await batches.schedule(h.app, now=now)
    if phase != "pending":
        with pytest.raises(batches.LeaseLost):
            await batches.apply_output(h.app, lease, now)
    async with h.app.state.session_factory() as db:
        account = await db.get(ConversationMemoryAccount, h.user_a)
        assert account.memory_processed_through_sequence == account.next_sequence - 1
        events = list(await db.scalars(select(ConversationMemoryEvent)))
        assert all(event.state == "excluded" for event in events)
        if phase != "pending":
            batch = await db.get(ConversationMemoryBatch, lease.batch_id)
            assert batch.finished_at and batch.input_envelope is None and batch.output_envelope is None
            usage = await db.scalar(select(ConversationMemoryDailyUsage))
            assert usage.calls == int(phase != "prepared")
    new = await submit(h, "重新开启后发来的新对话")
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "new-worker", clock=lambda: now)
    assert [turn["source_run_id"] for turn in analyzer.payload["turns"]] == [new]
    assert analyzer.payload["previous_turn"] is None
    assert all(marker not in str(analyzer.payload) for marker in (before, during, "关闭期间", "撤销前"))


async def test_unstamped_legacy_result_not_eligible_even_when_completed_late(isolated):
    """A chat originally accepted by 0038 may complete after deployment without becoming a new source."""
    h = isolated
    enable_service(h)
    async with h.app.state.session_factory.begin() as db:
        legacy = NexusRun(
            local_run_id=str(uuid4()), user_id=h.user_a, purpose="matter_plan", status="succeeded",
            trigger="chat", idempotency_key=str(uuid4()), request_text="legacy",
            context_json={"caller_processed": True, "text": "旧版提交", "api_flow": {"trigger_source": "chat"}},
            result_json={"final_text": json.dumps({"decision": "answer", "answer": "收到。", "cards": []})},
        )
        db.add(legacy)
        await db.flush()
        await batches.register_completed_turn(db, legacy)
        event = await db.scalar(select(ConversationMemoryEvent))
        assert event is None or event.state == "excluded"
    assert not await batches.schedule(h.app, now=utc_now() + timedelta(days=1))


async def test_queued_capture_and_replay_keep_their_original_authorization(isolated):
    """Changing permission before preparation cannot enroll a queued note or an idempotent retry."""
    from assistant_api.services.capture_intake import worker_tick
    from test_intake_capture_flow import await_stage

    h = isolated
    analyzer = enable_service(h)
    h.fake.final_text = json.dumps({"decision": "answer", "answer": "收到。", "cards": []})

    async def accept(key):
        """Create or replay a note with the exact same key and content."""
        response = await h.client.post(
            "/api/v1/matters/intake", headers=auth(h.token_a),
            json={"text": key, "idempotency_key": key, "entry_mode": "async_capture"},
        )
        assert response.status_code in (200, 202), response.text
        return response.json()["record_id"]

    before = await accept("queued-before-revoke")
    await change(h, False, 0)
    during = await accept("queued-while-disabled")
    await change(h, True, 1)
    assert await accept("queued-while-disabled") == during
    after = await accept("queued-after-regrant")
    for key in ("queued-before-revoke", "queued-while-disabled", "queued-after-regrant"):
        assert await worker_tick(h.app)
        await await_stage(h, key, "completed")
    now = utc_now() + timedelta(minutes=5)
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "capture-worker", clock=lambda: now)
    assert [turn["source_run_id"] for turn in analyzer.payload["turns"]] == [after]
    assert analyzer.payload["previous_turn"] is None
    assert before not in str(analyzer.payload) and during not in str(analyzer.payload)


async def test_processed_predecessor_cannot_cross_a_revocation(isolated):
    """Even without a message during the pause, the old raw turn must not reappear as the previous turn."""
    h = isolated
    analyzer = enable_service(h)
    now = utc_now() + timedelta(minutes=5)
    old = await submit(h, "这轮已整理")
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "first", clock=lambda: now)
    await change(h, False, 0)
    await change(h, True, 1)
    await submit(h, "重新开启后第一轮")
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "second", clock=lambda: now)
    assert analyzer.payload["previous_turn"] is None
    assert old not in str(analyzer.payload)


async def test_agent_cannot_change_analysis_and_personal_opt_out_blocks_candidates(isolated):
    """Model tools cannot grant permissions; the owner can keep only topic organization."""
    h = isolated
    analyzer = enable_service(h)
    response = await h.client.post(
        "/api/v1/business-memory/commands", headers=auth(h.token_a),
        json={"action": "conversation_analysis", "enabled": True, "source_quote": "同意"},
    )
    assert response.status_code == 422
    response = await h.client.post(
        "/api/v1/memory/commands", headers=auth(h.token_a),
        json={"key": str(uuid4()), "action": "settings", "enabled": False, "expected_version": 0},
    )
    assert response.status_code == 200
    settings = (await h.client.get("/api/v1/memory/settings", headers=auth(h.token_a))).json()
    assert settings["conversation_analysis"] == {"enabled": True, "version": 0, "available": True}
    await submit(h, "讨论明天的出行")
    now = utc_now() + timedelta(minutes=5)
    assert await batches.schedule(h.app, now=now) == 1
    assert await batches.process_one(h.app, "topics-only", clock=lambda: now)
    assert not analyzer.payload["extract_candidates"] and analyzer.payload["related_memories"] == []


async def test_callback_after_regrant_cannot_publish_the_revoked_attempt(isolated):
    """Simulate a remote workflow completing while its original account permission is withdrawn and reinstated."""
    from pydantic import SecretStr

    h = isolated
    analyzer = enable_service(h)
    settings = h.app.state.settings
    settings.conversation_analysis_enabled = True
    settings.conversation_analysis_application_id = "analysis-isolated"
    settings.conversation_analysis_callback_token = SecretStr("isolated-memory-worker-callback")
    await submit(h, "回调前撤销")
    now = utc_now() + timedelta(minutes=5)
    assert await batches.schedule(h.app, now=now) == 1
    callback_statuses = []
    previous_execute = analyzer.execute

    async def withdraw_before_callback(user_id, execution_id, key, payload):
        """Send a genuine callback envelope after re-enabling and then simulate a late successful response."""
        response = await previous_execute(user_id, execution_id, key, payload)
        await change(h, False, 0)
        await change(h, True, 1)
        callback = await h.client.post(
            "/internal/nexus/conversation-analysis",
            headers={"Authorization": "Bearer isolated-memory-worker-callback"},
            json={
                "protocol_version": "1", "application_id": "analysis-isolated", "external_user_id": user_id,
                "run_id": execution_id, "workflow_id": "original", "response_id": "original-response",
                "execution_id": "original-call", "content": json.dumps(response["output"]),
            },
        )
        callback_statuses.append(callback.status_code)
        return response

    analyzer.execute = withdraw_before_callback
    assert not await batches.process_one(h.app, "first", clock=lambda: now)
    assert not await batches.process_one(h.app, "replacement", clock=lambda: now + timedelta(hours=1))
    assert callback_statuses == [404]
    assert analyzer.calls == 1 and analyzer.reads == 0
    async with h.app.state.session_factory() as db:
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert batch.state == "revoked" and batch.output_envelope is None
        assert (await db.scalar(select(ConversationMemoryEvent))).state == "excluded"
