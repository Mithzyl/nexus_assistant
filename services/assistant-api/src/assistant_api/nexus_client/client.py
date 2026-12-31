"""HTTP client for the current NexusPilot application boundary.

This module deliberately contains no database code, no provider adapter and no
Agent loop. It only knows how to authenticate as an application, assert the
already-verified local user, and move runs, workflow events and results.

The current server contract is:
  X-Application-Id: <application>
  X-External-User-Id: <local user id>
  POST /api/v1/app/runs {"user_request": ..., optional "capabilities": []}
  POST /api/v1/app/runs/{run_id}/agent-workflows {general_agent body}
  GET  /api/v1/app/runs/{run_id}/agent-workflow
  GET  /api/v1/app/runs/{run_id}/diagnostics
  GET  /api/v1/app/agent-workflows/{id}/events
  GET  /api/v1/app/agent-workflows/{id}/result
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, TypeVar
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from assistant_api.nexus_client.errors import (
    ADMISSION_MESSAGES,
    NexusAdmissionError,
    NexusContextWindowError,
    NexusWindowConfigurationError,
    NexusError,
    NexusMemoryError,
    NexusProtocolError,
    NexusTimeoutError,
    NexusUnavailableError,
    error_for_status,
)
from assistant_api.nexus_client.models import (
    MemoryQueryRequest,
    MemoryQueryResponse,
    RunCreateRequest,
    RunView,
    SseEvent,
    WorkflowCreateRequest,
    WorkflowResultView,
    WorkflowView,
)
from assistant_api.nexus_client.sse import iter_sse

APPLICATION_PREFIX = "/api/v1/app"
RunResponse = TypeVar("RunResponse", RunView, WorkflowView, WorkflowResultView)


def _parse_run_response(model: type[RunResponse], body: dict[str, Any]) -> RunResponse:
    """Treat incomplete upstream projections as a protocol failure, retaining the original Run."""
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise NexusProtocolError("Invalid Nexus run or workflow response") from exc


class NexusPilotClient:
    """Talk to one NexusPilot deployment as one registered application.

    The external user id is a server-side assertion set by the caller after local
    session validation. A browser or model can never supply it.
    """

    def __init__(
        self,
        *,
        base_url: str,
        application_id: str,
        application_token: str,
        request_timeout_seconds: float = 30.0,
        stream_timeout_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
        trust_env: bool = False,
    ) -> None:
        self.application_id = application_id
        self._workflow_observation_timeout_seconds = stream_timeout_seconds
        self._token = application_token
        # trust_env=False on purpose: a deployment that exports HTTP_PROXY must not
        # route application credentials and user requests through an unknown proxy.
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(request_timeout_seconds, read=stream_timeout_seconds),
            transport=transport,
            trust_env=trust_env,
            headers={"User-Agent": "assistant-api/0.1"},
        )

    async def aclose(self) -> None:
        """Close pooled connections; the app lifespan owns this call."""

        await self._client.aclose()

    def _headers(
        self,
        external_user_id: str | None,
        *,
        accept: str = "application/json",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Build the current application credential and trusted user assertion."""

        headers = {
            "Authorization": f"Bearer {self._token}",
            "X-Application-Id": self.application_id,
            "Accept": accept,
        }
        if external_user_id is not None:
            headers["X-External-User-Id"] = external_user_id
        if extra:
            headers.update(extra)
        return headers

    async def _post(self, path: str, payload: dict[str, Any], *, external_user_id: str) -> dict[str, Any]:
        """Send one JSON request and convert every failure into a typed error."""

        try:
            response = await self._client.post(
                path, json=payload, headers=self._headers(external_user_id)
            )
        except httpx.TimeoutException as exc:
            raise NexusTimeoutError("NexusPilot request timed out") from exc
        except httpx.HTTPError as exc:
            raise NexusUnavailableError("NexusPilot is unreachable") from exc
        return self._decode(response)

    async def _get(self, path: str, *, external_user_id: str) -> dict[str, Any]:
        try:
            response = await self._client.get(
                path, headers=self._headers(external_user_id)
            )
        except httpx.TimeoutException as exc:
            raise NexusTimeoutError("NexusPilot request timed out") from exc
        except httpx.HTTPError as exc:
            raise NexusUnavailableError("NexusPilot is unreachable") from exc
        return self._decode(response)

    def _decode(self, response: httpx.Response) -> dict[str, Any]:
        """Decode JSON, preserving allowlisted memory errors without returning private details."""

        if response.status_code >= 400:
            memory_codes = {
                'memory_version_conflict', 'memory_request_conflict', 'memory_scope_conflict',
                'memory_type_confirmation_required', 'memory_confirmation_required',
                'memory_disabled', 'memory_not_allowed', 'memory_project_not_allowed',
                'memory_not_found', 'memory_not_candidate', 'memory_history_unavailable',
                'memory_key_unavailable', 'memory_storage_unavailable', 'memory_content_unavailable',
                'memory_credentials_forbidden', 'memory_invalid_operation', 'memory_app_scope_mismatch',
            }
            if any(part in response.request.url.path for part in ('/user-memories', '/memory-settings')):
                try:
                    detail = response.json().get('detail', {})
                    code = detail.get('code') if isinstance(detail, dict) else None
                except (ValueError, AttributeError):
                    code = None
                if isinstance(code, str) and code in memory_codes and response.status_code in {404, 409, 422, 503}:
                    raise NexusMemoryError(code, response.status_code)
            raise _response_error(response)
        try:
            body = response.json()
        except ValueError as exc:
            raise NexusProtocolError("NexusPilot returned a non-JSON body") from exc
        if not isinstance(body, dict):
            raise NexusProtocolError("NexusPilot returned a non-object body")
        return body

    async def create_run(self, external_user_id: str, payload: RunCreateRequest) -> RunView:
        """Create the durable Run with its optional restriction on native tools."""

        body = await self._post(
            f"{APPLICATION_PREFIX}/runs",
            payload.model_dump(mode="json", exclude_none=True),
            external_user_id=external_user_id,
        )
        return _parse_run_response(RunView, body)

    async def workflow_for_application_run(
        self, external_user_id: str, run_id: str, *, require_pending_if_absent: bool = False
    ) -> str | None:
        """Read owned diagnostics. A new start needs positive evidence of an unused pending Run."""
        diagnostics = await self._get(f"{APPLICATION_PREFIX}/runs/{run_id}/diagnostics", external_user_id=external_user_id)
        run = diagnostics.get("run")
        if (diagnostics.get("application_id") != self.application_id
                or not isinstance(run, dict) or run.get("run_id") != run_id):
            raise NexusProtocolError("Unexpected application run identity")
        workflow = diagnostics.get("workflow")
        if workflow is None and "workflow" in diagnostics:
            if require_pending_if_absent and run.get("status") != "pending":
                raise NexusProtocolError("Run is not awaiting a workflow")
            return None
        workflow_id = workflow.get("workflow_execution_id") if isinstance(workflow, dict) else None
        if not isinstance(workflow_id, str) or not workflow_id:
            raise NexusProtocolError("Missing workflow identity")
        return workflow_id

    async def submit_analysis_workflow(self, external_user_id: str, run_id: str, workflow: dict) -> dict:
        """Submit one no-tools workflow and read its public synchronous result."""
        return await self._post(f"{APPLICATION_PREFIX}/runs/{run_id}/agent-workflows", workflow,
                                external_user_id=external_user_id)

    async def start_workflow_events(
        self, external_user_id: str, run_id: str, payload: WorkflowCreateRequest
    ) -> AsyncIterator[SseEvent]:
        """Start once, then resume finite event batches by cursor until the same workflow ends.

        Current Nexus can close the acceptance response before model execution
        finishes. Subsequent requests only read committed events; no Run or
        workflow creation is retried. Observation is bounded by stream timeout.
        """
        headers = self._headers(external_user_id, accept="text/event-stream", extra={"Cache-Control": "no-cache"})
        workflow_id = None
        cursor = None
        terminal = False
        deadline = asyncio.get_running_loop().time() + self._workflow_observation_timeout_seconds
        method, path = "POST", f"{APPLICATION_PREFIX}/runs/{run_id}/agent-workflows"
        try:
            while True:
                if asyncio.get_running_loop().time() >= deadline:
                    raise NexusTimeoutError("NexusPilot workflow event observation timed out")
                request_headers = {**headers, **({"Last-Event-ID": cursor} if cursor else {})}
                kwargs = {"json": payload.model_dump(mode="json", exclude_none=True)} if method == "POST" else {}
                async with self._client.stream(method, path, headers=request_headers, **kwargs) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        raise _response_error(response)
                    async for event in iter_sse(response.aiter_lines()):
                        data = self.event_payload(event)
                        if data.get("run_id", run_id) != run_id or (
                            workflow_id and data.get("workflow_execution_id", workflow_id) != workflow_id
                        ):
                            raise NexusProtocolError("Workflow event identity mismatch")
                        event_id = event.id
                        if event_id and cursor and event_id.isdigit() and cursor.isdigit() and int(event_id) <= int(cursor):
                            continue
                        if event_id:
                            cursor = event_id
                        workflow_id = data.get("workflow_execution_id") or workflow_id
                        terminal = data.get("workflow_status") in {"completed", "succeeded", "failed", "cancelled", "outcome_unknown", "unknown"}
                        yield event
                        if terminal:
                            return
                if not workflow_id:
                    return
                method, path = "GET", f"{APPLICATION_PREFIX}/agent-workflows/{workflow_id}/events"
                # The first continuation is immediate; empty/running finite
                # batches subsequently wait briefly rather than busy-polling.
                if cursor:
                    await asyncio.sleep(0.25)
        except httpx.TimeoutException as exc:
            raise NexusTimeoutError("NexusPilot workflow stream timed out") from exc
        except httpx.HTTPError as exc:
            raise NexusUnavailableError("NexusPilot workflow stream was interrupted") from exc

    async def get_run_workflow_summary(self, external_user_id: str, run_id: str) -> WorkflowView:
        """Discover a lost acceptance under the original App, external user and Run, without POST."""
        body = await self._get(
            f"{APPLICATION_PREFIX}/runs/{run_id}/agent-workflow", external_user_id=external_user_id
        )
        summary = _parse_run_response(WorkflowView, body)
        if summary.run_id != run_id:
            raise NexusProtocolError("Unexpected application run identity")
        return summary

    async def get_workflow_summary(self, external_user_id: str, workflow_id: str) -> WorkflowView:
        """Read a workflow projection, rejecting incomplete responses during a rolling upgrade."""
        body = await self._get(
            f"{APPLICATION_PREFIX}/agent-workflows/{workflow_id}",
            external_user_id=external_user_id,
        )
        return _parse_run_response(WorkflowView, body)

    async def get_workflow_result(
        self, external_user_id: str, workflow_id: str
    ) -> WorkflowResultView:
        """Decode the saved result without converting a failed lookup into another execution."""
        body = await self._get(
            f"{APPLICATION_PREFIX}/agent-workflows/{workflow_id}/result",
            external_user_id=external_user_id,
        )
        return _parse_run_response(WorkflowResultView, body)

    async def cancel_workflow(self, external_user_id: str, workflow_id: str) -> WorkflowView:
        """Ask NexusPilot to stop future nodes; the remote state stays authoritative."""

        body = await self._post(
            f"{APPLICATION_PREFIX}/agent-workflows/{workflow_id}/cancel",
            {},
            external_user_id=external_user_id,
        )
        return _parse_run_response(WorkflowView, body)

    async def query_memory(
        self, external_user_id: str, payload: MemoryQueryRequest
    ) -> MemoryQueryResponse:
        """Legacy memory proxy retained outside the current App Run scope."""

        body = await self._post(
            f"{APPLICATION_PREFIX}/memory-retrievals",
            payload.model_dump(mode="json", exclude_none=True),
            external_user_id=external_user_id,
        )
        return MemoryQueryResponse.model_validate(body)

    async def list_product_memory(self, external_user_id: str, run_id: str, *, offset: int = 0, limit: int = 20) -> dict:
        """Read current App memory under a server-resolved Run."""
        return await self._get(
            f"{APPLICATION_PREFIX}/runs/{run_id}/user-memories?scope=personal&offset={offset}&limit={limit}",
            external_user_id=external_user_id,
        )

    async def product_memory_settings(self, external_user_id: str, run_id: str) -> dict:
        return await self._get(
            f"{APPLICATION_PREFIX}/runs/{run_id}/memory-settings?scope=personal",
            external_user_id=external_user_id,
        )

    async def mutate_product_memory(self, external_user_id: str, run_id: str, command: dict) -> dict:
        return await self._post(
            f"{APPLICATION_PREFIX}/runs/{run_id}/user-memories",
            command,
            external_user_id=external_user_id,
        )

    async def list_application_memory(self, external_user_id: str, *, offset: int = 0,
                                      limit: int = 20, history_entry_id: str | None = None) -> dict:
        """Read this authenticated App account's memory/history without creating a Run."""
        parameters = {'offset': offset, 'limit': limit}
        if history_entry_id is not None:
            parameters['history_entry_id'] = history_entry_id
        return await self._get(f'{APPLICATION_PREFIX}/me/user-memories?{urlencode(parameters)}',
                               external_user_id=external_user_id)

    async def application_memory_settings(self, external_user_id: str) -> dict:
        """Read the existing App-specific enablement and version, independently of conversations."""
        return await self._get(f'{APPLICATION_PREFIX}/me/memory-settings', external_user_id=external_user_id)

    async def mutate_application_memory(self, external_user_id: str, command: dict) -> dict:
        """Forward a versioned owned command; caller identity stays in trusted headers."""
        return await self._post(f'{APPLICATION_PREFIX}/me/user-memories', command,
                                external_user_id=external_user_id)

    async def stream_events(
        self, external_user_id: str, workflow_id: str, last_event_id: str | None = None
    ) -> AsyncIterator[SseEvent]:
        """Yield committed workflow events, resuming after the last seen sequence.

        The current endpoint is a finite replay of already-persisted events. A
        transport failure is raised rather than swallowed, so a partial answer is
        never presented as complete.
        """

        headers = self._headers(
            external_user_id,
            accept="text/event-stream",
            extra={"Cache-Control": "no-cache"},
        )
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        try:
            async with self._client.stream(
                "GET",
                f"{APPLICATION_PREFIX}/agent-workflows/{workflow_id}/events",
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise _response_error(response)
                async for event in iter_sse(response.aiter_lines()):
                    yield event
        except httpx.TimeoutException as exc:
            raise NexusTimeoutError("NexusPilot event stream timed out") from exc
        except httpx.HTTPError as exc:
            raise NexusUnavailableError("NexusPilot event stream was interrupted") from exc

    @staticmethod
    def event_payload(event: SseEvent) -> dict[str, Any]:
        """Decode one event body; a non-JSON frame is a contract violation."""

        try:
            value = json.loads(event.data)
        except ValueError as exc:
            raise NexusProtocolError(f"Event {event.id or '?'} is not valid JSON") from exc
        if not isinstance(value, dict):
            raise NexusProtocolError(f"Event {event.id or '?'} is not a JSON object")
        return value


def _response_error(response: httpx.Response) -> NexusError:
    """Decode typed routing errors and the two distinct App limits from the public API."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and response.status_code in {400, 413, 422, 429, 503}:
        if response.status_code == 429:
            if body.get("detail") == "Application request limit reached":
                return NexusAdmissionError("rate_limited", retryable=True)
            if body.get("detail") == "Application token allowance exhausted":
                return NexusAdmissionError("budget_exceeded")
        for error in (body.get("detail"), body.get("error"), body):
            if isinstance(error, dict):
                code = error.get("error_code") or error.get("type") or error.get("code")
                if not isinstance(code, str):
                    continue
                if code == "unsupported_capability" and error.get("message") == "Routed request exceeds model context":
                    return NexusContextWindowError(NexusContextWindowError.public_message)
                if code in ADMISSION_MESSAGES:
                    return NexusAdmissionError(code, retryable=error.get("retryable") is True)
                for error_type in (NexusContextWindowError, NexusWindowConfigurationError):
                    if code == error_type.code:
                        return error_type(error_type.public_message)
    return error_for_status(response.status_code, _detail_from(response))


def _detail_from(response: httpx.Response) -> str:
    """Extract a bounded public message, ignoring an HTML error page body."""

    try:
        body = response.json()
    except ValueError:
        return f"NexusPilot returned HTTP {response.status_code}"
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("message")
        if isinstance(detail, str) and detail:
            return detail[:500]
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"][:500]
    return f"NexusPilot returned HTTP {response.status_code}"


__all__ = ["NexusPilotClient", "NexusError"]
