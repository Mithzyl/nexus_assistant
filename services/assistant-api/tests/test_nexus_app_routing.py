"""Check Assistant against the two App workflow formats used during the Nexus rollout."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from assistant_api.models import NexusRun
from assistant_api.models.conversation_memory import ConversationMemoryEvent
from assistant_api.nexus_client.client import NexusPilotClient
from assistant_api.services.conversation_analysis import ConversationAnalyzer
from assistant_api.services.conversation_batches import AnalysisFailure
from assistant_api.services import capture_intake
from assistant_api.services.intake_failures import public_failure
from conftest import auth, create_ask


@asynccontextmanager
async def use_test_upstream(h, upstream):
    """Replace only the isolated application's HTTP transport for a single test."""
    client = NexusPilotClient(
        base_url="http://nexus.test", application_id="personal_assistant",
        application_token="test-only", transport=httpx.MockTransport(upstream),
    )
    original, h.app.state.nexus_client = h.app.state.nexus_client, client
    try:
        yield client
    finally:
        h.app.state.nexus_client = original
        await client.aclose()


@pytest.mark.parametrize("platform", [False, True])
async def test_business_workflow_follows_nexus_without_native_memory(harness, platform):
    """Exercise real intake with legacy wire format or explicit platform routing, never both."""
    h = harness
    if platform:
        h.settings.nexus_use_platform_default = True
    h.fake.final_text = '{"decision":"answer","answer":"好的","cards":[]}'
    response = await h.client.post(
        "/api/v1/matters/intake", headers=auth(h.token_a),
        json={"text": "明天有什么安排？", "idempotency_key": "route-business-001"},
    )
    assert response.status_code == 200, response.text
    run, workflow = [
        json.loads(call["body"]) for call in h.fake.calls if call["method"] == "POST"
    ]
    assert json.loads(run["user_request"])["current_message"]["text"] == "明天有什么安排？"
    if platform:
        assert run["capabilities"] == []
        assert workflow["model"] == "default"
    else:
        assert set(run) == {"user_request"}
        assert "model" not in workflow
    assert {"role_bindings", "reasoning", "provider"}.isdisjoint(workflow)
    assert workflow["application_response_mode"] == "caller_processed"
    assert workflow["application_native_tools_enabled"] is False
    assert workflow["max_model_calls"] == h.settings.nexus_business_max_model_calls
    assert workflow["application_protocol_instructions"]


async def test_platform_analysis_retains_single_low_call_and_output_limit():
    """A default-only App grant must never receive a concrete provider or gain native tools."""
    sent = []

    def upstream(request):
        """Capture both requests under a synthetic independent App credential."""
        assert request.headers["X-Application-Id"] == "conversation_memory_analysis"
        assert request.headers["X-External-User-Id"] == "user"
        assert request.headers["Authorization"] == "Bearer npa_opaque-test-credential"
        sent.append(json.loads(request.content))
        if request.url.path.endswith("/runs"):
            return httpx.Response(201, json={"run_id": "analysis-run", "status": "pending"})
        return httpx.Response(201, json={
            "run_id": "analysis-run", "workflow_execution_id": "analysis-workflow",
            "status": "completed", "final_output": {
                "final_text": '{"topic_updates":[],"candidates":[],"outcomes":{"one":"no_memory"}}'
            },
        })

    client = NexusPilotClient(
        base_url="http://nexus.test", application_id="conversation_memory_analysis",
        application_token="npa_opaque-test-credential", transport=httpx.MockTransport(upstream),
    )
    try:
        analyzer = ConversationAnalyzer(client, use_platform_default=True)
        run = await analyzer.prepare("user", "batch-001", {"turns": []})
        await analyzer.execute("user", run, "batch-001", {"turns": []})
    finally:
        await client.aclose()
    assert sent[0]["capabilities"] == []
    body = sent[1]
    assert "model" not in body
    assert body["role_bindings"] == {"controller": {"model": "default", "max_output_tokens": 2048}}
    assert body["max_model_calls"] == 1 and not body["stream"]
    assert not body["application_native_tools_enabled"]
    assert body["application_response_mode"] == "caller_processed"
    assert body["reasoning"] == {"enabled": True, "effort": "low"}
    assert body["final_output_schema"]["additionalProperties"] is False


@pytest.mark.parametrize("status, body, code, reason", [
    (503, {"error": {"type": "provider_not_configured", "message": "private model", "retryable": False}},
     "provider_not_configured", "configuration"),
    (503, {"error": {"type": "provider_not_configured", "message": "private model", "retryable": True}},
     "provider_not_configured", "temporary"),
    (429, {"detail": "Application request limit reached"}, "rate_limited", "temporary"),
    (429, {"detail": "Application token allowance exhausted"}, "budget_exceeded", "budget"),
    (422, {"error": {"type": "unsupported_capability", "message": "private model"}},
     "unsupported_capability", "configuration"),
    (422, {"error": {"type": "unsupported_capability", "message": "Routed request exceeds model context"}},
     "model_context_window_exceeded", "input_limit"),
    (403, {"detail": "No pool member approved for this application"}, "nexus_permission_denied", "auth"),
])
async def test_rejected_workflow_has_no_phantom_execution(harness, status, body, code, reason):
    """A definitive denial is actionable, never polled or automatically submitted again."""
    h = harness
    calls = []

    async def upstream(request):
        """Refuse admission after accepting the Run and reject every unexpected read."""
        calls.append(request.url.path)
        assert request.method == "POST"
        if request.url.path.endswith("/runs"):
            return await h.fake.handler(request)
        return httpx.Response(status, json=body)

    async with use_test_upstream(h, upstream) as client:
        for _ in range(2):
            response = await create_ask(h, token=h.token_a, key="denied-run-001")
            assert "private model" not in response.text and "No pool member" not in response.text
        assert len(calls) == 2
        async with h.app.state.session_factory() as db:
            row = await db.scalar(select(NexusRun))
            assert row.status == "failed" and row.workflow_execution_id is None
            assert row.error_code == code
            error = public_failure(row)["error"]
            assert error["outcome_is_known"] and error["error_code"] == code
            assert error["is_retryable"] == (reason == "temporary")
        with pytest.raises(AnalysisFailure) as failure:
            await ConversationAnalyzer(client).execute("user", "other-run", "batch-test", {})
        assert failure.value.code == reason


@pytest.mark.parametrize("response_run", ["run_remote_1", "unrelated"])
async def test_lost_acceptance_reads_existing_workflow_only(harness, response_run):
    """Recover an interrupted first frame by Run, without replaying work or adopting another Run."""
    h = harness
    calls = []

    async def upstream(request):
        """Simulate an in-flight restart between workflow acceptance and its first frame."""
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/agent-workflows"):
            raise httpx.ReadTimeout("test disconnect")
        if path.endswith("/agent-workflow"):
            return httpx.Response(200, json={
                "run_id": response_run, "workflow_execution_id": "wf_remote_1", "status": "completed",
            })
        return await h.fake.handler(request)

    async with use_test_upstream(h, upstream):
        await create_ask(h, token=h.token_a, key="lost-workflow-001")
        async with h.app.state.session_factory() as db:
            row = await db.scalar(select(NexusRun))
            assert row.status == "unknown" and row.workflow_execution_id is None
            local_id = row.local_run_id
        read = await h.client.get(f"/api/v1/asks/{local_id}", headers=auth(h.token_a))
        assert read.status_code == 200
        assert calls[2] == ("GET", "/api/v1/app/runs/run_remote_1/agent-workflow")
        assert sum(method == "POST" for method, _ in calls) == 2
        if response_run == "unrelated":
            assert read.json()["workflow_execution_id"] is None and not read.json()["answer"]
            assert len(calls) == 3
        else:
            assert read.json()["answer"] == h.fake.final_text
            assert read.json()["status"] == "succeeded" and read.json()["error_code"] is None
            assert calls[-1] == ("GET", "/api/v1/app/agent-workflows/wf_remote_1/result")


@pytest.mark.parametrize("diagnosis", ["accepted", "missing", "wrong_app", "wrong_run", "busy"])
async def test_migration_replay_does_not_restart_an_old_run(harness, diagnosis):
    """Changing the model selector must not reissue a possibly accepted old request."""
    h = harness
    key = "pending-during-upgrade"
    text = "查询原来的工作"
    async with h.app.state.session_factory() as db:
        db.add(NexusRun(user_id=h.user_a, idempotency_key=key, request_text=text,
                        status="pending", nexus_run_id="run_remote_1"))
        await db.commit()
    h.settings.nexus_use_platform_default = True
    calls = []

    async def upstream(request):
        """Recreate an interrupted upgrade with either valid or inconclusive diagnostics."""
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/diagnostics"):
            body = {
                "application_id": "other" if diagnosis == "wrong_app" else "personal_assistant",
                "run": {"run_id": "other" if diagnosis == "wrong_run" else "run_remote_1",
                        "status": "running" if diagnosis in {"accepted", "busy"} else "pending"},
            }
            if diagnosis != "missing":
                body["workflow"] = {"workflow_execution_id": "wf_remote_1"} if diagnosis == "accepted" else None
            return httpx.Response(200, json=body)
        return await h.fake.handler(request)

    async with use_test_upstream(h, upstream):
        replay = await create_ask(h, token=h.token_a, key=key, text=text)
        assert replay.status_code == 202 and replay.json()["replayed"]
        assert calls[0] == ("GET", "/api/v1/app/runs/run_remote_1/diagnostics")
        assert all(method == "GET" for method, _ in calls)
        if diagnosis == "accepted":
            assert replay.json()["workflow_execution_id"] == "wf_remote_1"
            assert calls[-1][1] == "/api/v1/app/agent-workflows/wf_remote_1/result"
        else:
            assert len(calls) == 1 and replay.json()["workflow_execution_id"] is None


@pytest.mark.parametrize("entry", ["sync_chat", "async_capture"])
async def test_intake_lost_first_frame_can_recover_without_user_resubmission(harness, entry):
    """A stream or worker that lost acceptance can still fetch its own final answer by Run."""
    h = harness
    h.fake.final_text = '{"decision":"answer","answer":"原结果","cards":[]}'
    calls = []

    async def upstream(request):
        """Leave the original paid workflow on the server after a gateway disconnect."""
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/agent-workflows"):
            return httpx.Response(502, text="gateway closed")
        if path.endswith("/agent-workflow"):
            return httpx.Response(200, json={
                "run_id": "run_remote_1", "workflow_execution_id": "wf_remote_1", "status": "completed",
            })
        return await h.fake.handler(request)

    async with use_test_upstream(h, upstream):
        path = "/api/v1/matters/intake" + ("/stream" if entry == "sync_chat" else "")
        response = await h.client.post(path, headers=auth(h.token_a), json={
            "text": "查明天安排", "idempotency_key": "recover-intake-001", "entry_mode": entry,
        })
        if entry == "sync_chat":
            assert "event: result" in response.text and "event: error" not in response.text
            assert "原结果" in response.text
        else:
            assert response.status_code == 202
            assert await capture_intake.worker_tick(h.app)
            async with h.app.state.session_factory() as db:
                row = await db.get(NexusRun, response.json()["record_id"])
                assert row.status == "unknown" and row.nexus_run_id and not row.workflow_execution_id
                await capture_intake.reconcile_abandoned(h.app, db, datetime.now(UTC) + timedelta(hours=1))
        async with h.app.state.session_factory() as db:
            row = await db.scalar(select(NexusRun))
            assert row.status == "succeeded" and not row.error_code
            assert row.result_json["final_text"] == h.fake.final_text
        assert [method for method, _ in calls] == ["POST", "POST", "GET", "GET"]


async def test_rate_limit_on_run_is_preserved_for_status_lookup(harness):
    """An App limit before admission must stay distinguishable from a lost response on refresh."""
    h = harness
    calls = []

    async def upstream(request):
        """Return Nexus's public App rate limit before creating the Run."""
        calls.append(request.url.path)
        return httpx.Response(429, json={"detail": "Application request limit reached"})

    async with use_test_upstream(h, upstream):
        payload = {"text": "查询安排", "idempotency_key": "rate-limit-001"}
        for _ in range(2):
            stream = await h.client.post("/api/v1/matters/intake/stream", headers=auth(h.token_a), json=payload)
            frame = next(f for f in stream.text.split("\n\n") if f.startswith("event: error\n"))
            error = json.loads(frame.splitlines()[1].removeprefix("data: "))["error"]
            assert error["error_code"] == "rate_limited" and error["outcome_is_known"]
            assert error["is_retryable"] and "请稍后" in error["public_message"]
        assert calls == ["/api/v1/app/runs"]
        async with h.app.state.session_factory() as db:
            assert await db.scalar(select(ConversationMemoryEvent)) is None


@pytest.mark.parametrize("fault", ["incomplete", "wrong_owner", "offline"])
async def test_interrupted_terminal_result_is_read_again_by_id(harness, fault):
    """A terminal event cannot publish another Run's answer or turn a failed read into success."""
    h = harness
    h.fake.final_text = '{"decision":"answer","answer":"正确结果","cards":[]}'
    posts, reads = [], []
    available = False

    async def upstream(request):
        """Keep a completed workflow and simulate a temporarily unreadable result after cutover."""
        path = request.url.path
        if request.method == "POST":
            posts.append(path)
        if path.endswith("/result"):
            reads.append(path)
            if not available:
                if fault == "offline":
                    return httpx.Response(503, text="gateway")
                invalid = {"status": "completed", "final_output": {"final_text": "其他内容"}}
                if fault == "wrong_owner":
                    invalid.update(run_id="other-run", workflow_execution_id="wf_remote_1")
                return httpx.Response(200, json=invalid)
        return await h.fake.handler(request)

    async with use_test_upstream(h, upstream):
        response = await h.client.post("/api/v1/matters/intake", headers=auth(h.token_a),
            json={"text": "查询安排", "idempotency_key": "terminal-recovery-001"})
        assert "其他内容" not in response.text
        async with h.app.state.session_factory() as db:
            row = await db.scalar(select(NexusRun))
            assert row.status == "unknown" and not row.result_json
            assert await db.scalar(select(ConversationMemoryEvent)) is None
        unavailable = await h.client.get(f"/api/v1/matters/intake/{row.local_run_id}", headers=auth(h.token_a))
        assert unavailable.status_code == 200 and unavailable.json()["outcome"] == "unknown"
        assert "其他内容" not in unavailable.text
        available = True
        correct = await h.client.get(f"/api/v1/matters/intake/{row.local_run_id}", headers=auth(h.token_a))
        assert correct.json()["answer"] == "正确结果"
        assert len(posts) == 2 and len(reads) >= 2 and len(set(reads)) == 1
