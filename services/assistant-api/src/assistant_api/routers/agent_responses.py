"""Bounded, authenticated endpoint for complete Nexus main-Agent bodies."""
from typing import Literal

from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from assistant_api.core.deps import DatabaseSession, SettingsDependency
from assistant_api.routers.internal_tools import _require_callback_token
from assistant_api.services.agent_responses import process_response

router = APIRouter(prefix='/internal/nexus', tags=['internal-tools'])


class AgentResponseEnvelope(BaseModel):
    """Identity is asserted by Nexus; content never selects the actor or service."""
    model_config = ConfigDict(extra='forbid')
    protocol_version: Literal['1']
    application_id: str = Field(min_length=1, max_length=64)
    external_user_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    workflow_id: str = Field(min_length=1, max_length=128)
    response_id: str = Field(min_length=1, max_length=128)
    execution_id: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1, max_length=1048576)


@router.post('/agent-responses')
async def agent_response(request: Request, db: DatabaseSession, settings: SettingsDependency) -> dict:
    """Read at most 1 MiB, then execute and return one durable processing result."""
    _require_callback_token(request, settings)
    payload = await read_envelope(request)
    return await process_response(db, request.app, payload.model_dump())



async def read_envelope(request: Request) -> AgentResponseEnvelope:
    """Bound and validate the existing Nexus body envelope before either handler uses it."""
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 1048576:
            raise HTTPException(413, 'Callback exceeds 1 MiB')
    try:
        payload = AgentResponseEnvelope.model_validate_json(data)
    except ValidationError as exc:
        raise HTTPException(422, 'Invalid caller envelope') from exc
    return payload


@router.post('/conversation-analysis')
async def conversation_analysis_response(request: Request, db: DatabaseSession, settings: SettingsDependency) -> dict:
    """Acknowledge only a submitted batch owned by its authorized dedicated App; execute no tools."""
    import hmac
    import json
    from sqlalchemy import select, update
    from assistant_api.models.conversation_memory import ConversationMemoryAccount, ConversationMemoryBatch
    from assistant_api.services.conversation_analysis import FINAL_SCHEMA

    credential = settings.conversation_analysis_callback_token
    if not settings.conversation_analysis_enabled or credential is None:
        raise HTTPException(404)
    scheme, _, presented = request.headers.get('authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not hmac.compare_digest(presented.encode(), credential.get_secret_value().encode()):
        raise HTTPException(401)
    payload = await read_envelope(request)
    if payload.application_id != settings.conversation_analysis_application_id:
        raise HTTPException(403)
    owner = await db.scalar(select(ConversationMemoryBatch.batch_id).join(ConversationMemoryAccount,
        ConversationMemoryAccount.user_id==ConversationMemoryBatch.user_id).where(
        ConversationMemoryBatch.user_id==payload.external_user_id, ConversationMemoryBatch.model_execution_id==payload.run_id,
        ConversationMemoryBatch.finished_at.is_(None), ConversationMemoryAccount.analysis_authorized.is_(True)))
    if not owner:
        raise HTTPException(404)
    # Nexus retains the original text. Only the leased worker may validate evidence and commit.
    try:
        output = json.loads(payload.content)
        if not isinstance(output, dict) or set(output) != set(FINAL_SCHEMA['required']):
            raise ValueError
        if not isinstance(output['outcomes'],dict) or not all(isinstance(output[k],list) for k in ('topic_updates','candidates')):
            raise ValueError
    except (TypeError, ValueError):
        await db.execute(update(ConversationMemoryBatch).where(
            ConversationMemoryBatch.batch_id==owner,ConversationMemoryBatch.model_execution_id==payload.run_id,
            ConversationMemoryBatch.finished_at.is_(None)).values(callback_error_code='analysis_format'))
        await db.commit()
        # The submitted workflow allows just one model call. The worker retries only a known final failure.
        return {'protocol_version':'1','execution_id':payload.execution_id,'disposition':'continue',
                'execution_status':'rejected','result':None,'error':{'code':'analysis_format','message':'分析结果格式无效。','retryable':False}}
    return {'protocol_version':'1','execution_id':payload.execution_id,'disposition':'complete'}
