"""Exercise the dedicated application identity and loss recovery against a fixed HTTP transport."""

import json

import httpx
import pytest

from assistant_api.nexus_client.client import NexusPilotClient
from assistant_api.services.conversation_analysis import ConversationAnalyzer
from assistant_api.services.conversation_batches import AnalysisFailure


async def test_disconnected_analysis_recovers_original_without_a_second_post():
    """The timed-out workflow is read under its original app and owner, including billed usage."""
    seen = []
    output = {"topic_updates": [], "candidates": [], "outcomes": {"turn": "no_memory"}}

    def upstream(request):
        """Simulate an accepted workflow whose HTTP connection closes before the response."""
        seen.append((request.method, request.url.path))
        assert request.headers["X-Application-Id"] == "analysis-test"
        assert request.headers["X-External-User-Id"] == "user-test"
        if request.url.path.endswith("/runs"):
            return httpx.Response(
                201, json={"run_id": "fixed-run", "status": "pending"}
            )
        if request.method == "POST":
            sent = json.loads(request.content)
            assert sent["role_bindings"]["controller"]["model"] == "gpt-6.1-terra"
            rules = sent["application_protocol_instructions"].split('{"topic_update":', 1)[0]
            assert all(term in rules for term in ('action="update"', 'topic_id', 'expected_version',
                                                   'summary_facts', '第二晚', '取车', '禁止'))
            assert sent["reasoning"]["effort"] == "low"
            assert (
                sent["application_native_tools_enabled"] is False
                and sent["max_model_calls"] == 1
            )
            raise httpx.ReadTimeout("test disconnect")
        if request.url.path.endswith("/diagnostics"):
            return httpx.Response(
                200,
                json={
                    "application_id": "analysis-test",
                    "run": {"run_id": "fixed-run"},
                    "workflow": {"workflow_execution_id": "workflow"},
                },
            )
        return httpx.Response(
            200,
            json={
                "workflow_execution_id": "workflow",
                "run_id": "fixed-run",
                "status": "completed",
                "aggregate_usage": {
                    "input_tokens": 40,
                    "output_tokens": 12,
                    "estimated_cost": "0.000123",
                },
                "final_output": {"final_text": json.dumps(output)},
            },
        )

    client = NexusPilotClient(
        base_url="http://isolation.test",
        application_id="analysis-test",
        application_token="test-only",
        transport=httpx.MockTransport(upstream),
    )
    try:
        adapter = ConversationAnalyzer(client)
        remote = await adapter.prepare("user-test", "batch-test", {"turns": []})
        with pytest.raises(AnalysisFailure, match="unknown"):
            await adapter.execute("user-test", remote, "batch-test", {"turns": []})
        assert await adapter.recover("user-test", remote, "batch-test") == {
            "output": output,
            "tokens": 52,
            "cost_micros": 123,
        }
        assert [method for method, _ in seen] == ["POST", "POST", "GET", "GET"]
    finally:
        await client.aclose()


async def test_proposal_callback_is_owned_and_cannot_dispatch_business_calls(harness):
    """Only the authorized batch owner can finish this response, and a tool request cannot execute."""
    from datetime import UTC, datetime
    from pydantic import SecretStr
    from sqlalchemy import func, select
    from assistant_api.models import Matter
    from assistant_api.models.conversation_memory import (
        ConversationMemoryAccount,
        ConversationMemoryBatch,
    )

    h = harness
    settings = h.app.state.settings
    settings.conversation_analysis_enabled = True
    settings.conversation_analysis_callback_token = SecretStr(
        "isolated-analysis-callback-credential"
    )
    settings.conversation_analysis_application_id = "analysis-test"
    stamp = datetime(2035, 1, 1, tzinfo=UTC)
    async with h.app.state.session_factory.begin() as db:
        db.add(
            ConversationMemoryAccount(
                user_id=h.user_a, analysis_authorized=True, last_completed_at=stamp
            )
        )
        db.add(
            ConversationMemoryBatch(
                user_id=h.user_a,
                model_execution_id="remote-original",
                first_sequence=1,
                last_sequence=1,
                state="submitted",
            )
        )
    env = dict(
        protocol_version="1",
        application_id="analysis-test",
        external_user_id=h.user_a,
        run_id="remote-original",
        workflow_id="workflow-original",
        response_id="body",
        execution_id="execution",
        content=json.dumps({"topic_updates": [], "candidates": [], "outcomes": {}}),
    )
    url = "/internal/nexus/conversation-analysis"
    headers = {"Authorization": "Bearer isolated-analysis-callback-credential"}
    assert (await h.client.post(url, json=env)).status_code == 401
    for field, value in [
        ("application_id", "personal_assistant"),
        ("external_user_id", h.user_b),
        ("run_id", "missing"),
    ]:
        assert (
            await h.client.post(url, json={**env, field: value}, headers=headers)
        ).status_code in {403, 404}
    assert (await h.client.post(url, json=env, headers=headers)).json() == {
        "disposition": "complete",
        "execution_id": "execution",
        "protocol_version": "1",
    }
    env["content"] = '{"decision":"call","operation_id":"create_todo"}'
    rejected = (await h.client.post(url, json=env, headers=headers)).json()
    assert (
        rejected["execution_status"] == "rejected"
        and rejected["error"]["code"] == "analysis_format"
    )
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(Matter)) == 0
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert (
            batch.state == "submitted"
            and batch.callback_error_code == "analysis_format"
        )


@pytest.mark.parametrize("analysis_default", [False, True])
async def test_separate_application_prices_the_actual_request_under_the_route_ceiling(harness, analysis_default):
    """Include the instructions and full output, price larger payloads higher, and cap at the window."""
    from pydantic import SecretStr
    from assistant_api.services.conversation_analysis import configured_analyzer

    settings = harness.app.state.settings.model_copy()
    settings.nexus_use_platform_default = not analysis_default
    settings.conversation_analysis_use_platform_default = analysis_default
    assert configured_analyzer(settings) is None
    settings.conversation_analysis_enabled = True
    with pytest.raises(ValueError, match="separate App"):
        configured_analyzer(settings)
    settings.conversation_analysis_application_id = "analysis-test"
    settings.conversation_analysis_application_token = SecretStr(
        "isolated-app-token-for-reserve"
    )
    settings.conversation_analysis_callback_token = SecretStr(
        "isolated-callback-for-reserve"
    )
    with pytest.raises(ValueError, match="verified route window"):
        configured_analyzer(settings)
    settings.conversation_analysis_model_window_tokens = 32768
    settings.conversation_analysis_input_micros_per_million = 2000000
    settings.conversation_analysis_output_micros_per_million = 15000000
    adapter = configured_analyzer(settings)
    try:
        assert adapter.use_platform_default is analysis_default
        from assistant_api.services.conversation_analysis import analysis_rules
        small, cost = adapter.reservation_for({"turns": [{"user_message": "出发"}]})
        longer, larger_cost = adapter.reservation_for({"turns": [{"user_message": "明天出发" * 250}]})
        assert 2048 + len(analysis_rules().encode()) < small < longer < 34816
        assert cost == (small - 2048) * 2 + 2048 * 15 < larger_cost
        assert adapter.reservation_for({"turns": [{"user_message": "行程" * 10000}]}) == (34816, 96256)
    finally:
        await adapter.client.aclose()


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [("insufficient_quota", "budget"), ("permission_denied", "auth"),
     ("model_context_window_exceeded", "input_limit"), ("model_context_window_unconfigured", "configuration")],
)
def test_public_workflow_failure_uses_nexus_error_code(error_code, expected):
    """Read the stable field emitted by Nexus' public WorkflowErrorRead contract."""
    from assistant_api.services.conversation_analysis import read_analysis_result

    with pytest.raises(AnalysisFailure, match=expected):
        read_analysis_result(
            {
                "run_id": "original",
                "status": "failed",
                "error": {
                    "error_code": error_code,
                    "error_type": "provider",
                    "outcome_is_known": True,
                },
            },
            "original",
        )


@pytest.mark.parametrize("code,http_status", [("model_context_window_exceeded", 422),
                                               ("model_context_window_unconfigured", 503)])
def test_direct_provider_preflight_errors_keep_public_code(code, http_status):
    """Decode the direct Nexus HTTP error envelope without exposing private upstream details."""
    from assistant_api.nexus_client.client import _response_error
    error = _response_error(httpx.Response(http_status, json={"error": {"type": code, "message": "private"}}))
    assert error.code == code and not error.retryable and "private" not in str(error)
