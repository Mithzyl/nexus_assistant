"""Prepare one bounded owned-memory snapshot before starting an existing Nexus Agent.

Snapshots are task inputs in NexusRun JSON, not a second long-term fact store.
Only new chat tasks read automatically. All model decisions/continuation remain
with Nexus; this module makes no model request and never changes permissions.
"""
import asyncio
import copy
import re
from datetime import UTC, datetime

import anyio
from sqlalchemy import update

from assistant_api.models import NexusRun
from assistant_api.nexus_client.errors import NexusError
from assistant_api.core.errors import AssistantError
from assistant_api.schemas.memory import BusinessRecallRequest
from assistant_api.services import business_memory, matter_plan

MAX_INPUT_MEMORY_BYTES = 32000


# Optional search terms for planning questions. Other topics still use the original query.
PLANNING_EXPRESSIONS = (
    (("行程", "旅行", "旅游", "出游"), ("出行", "交通", "酒店", "住宿", "作息")),
    (("酒店", "订房", "住哪", "住宿"), ("住宿", "酒店")),
    (("通勤", "上班怎么走", "出行方式"), ("通勤", "交通", "出行")),
    (("作息", "几点起", "几点睡"), ("作息", "起床", "睡觉")),
)


# Strip conversational fillers only from the retrieval query. Keep the original task untouched.
RECALL_FILLERS = re.compile("帮我|麻烦你|请问|可以|多少|什么|怎么|一下|这个|那个|现在")


def model_snapshot(snapshot):
    """Label the active-only results of business_memory.recall independently of historical chat wording."""
    if not snapshot:
        return None
    visible = {k: snapshot[k] for k in ('status', 'confirmed_empty', 'reason', 'error') if k in snapshot}
    recalled = snapshot.get('result')
    if recalled is None:
        return visible
    selected = []
    for fact in recalled['items']:
        entry = {'entry_id': fact['entry_id'], 'version': fact['version'], 'status': 'active', 'text': fact['text']}
        business = {k: v for k, v in (fact.get('business') or {}).items() if v is not None and v != []}
        if business:
            entry['business'] = business
        if fact.get('typed_data'):
            entry['typed_data'] = fact['typed_data']
        provenance = fact.get('provenance') or {}
        if provenance.get('text_origin') == 'model_rewrite':
            entry['text_origin'] = 'model_rewrite'
            entry['source_quote'] = provenance.get('source_quote')
        selected.append(entry)
    visible['result'] = {'items': selected, 'match_status': recalled['match_status'],
                         'coverage': recalled['coverage']['state']}
    for key in ('next_offset', 'additional_matches', 'next_steps'):
        if recalled.get(key):
            visible['result'][key] = recalled[key]
    return visible


async def prefetch(client, user_id, flow, settings):
    """Fetch a small relevant snapshot, retaining unavailable, disabled and incomplete states distinctly."""
    snapshot = {'origin':'assistant_task_prefetch','status':'skipped','confirmed_empty':False,
                'cache_valid':False,'started_at':datetime.now(UTC).isoformat(),'result':None}
    if flow.get('trigger_source','chat') != 'chat':
        return {**snapshot,'reason':'no_new_user_message'}
    task_text = flow['text']
    expressions = list(dict.fromkeys(term for triggers, terms in PLANNING_EXPRESSIONS
                                     if any(trigger in task_text for trigger in triggers) for term in terms))
    # A filler-only question must not fall through to browsing every memory.
    search_text = RECALL_FILLERS.sub(' ', task_text).strip()
    payload = BusinessRecallRequest(query=search_text, queries=expressions, purpose='general',matter_id=flow.get('matter_id'),
                                    limit=settings.memory_prefetch_max_items)
    try:
        result = await asyncio.wait_for(business_memory.recall(client,user_id,payload,
            timezone=flow['timezone'],scan_limit=settings.memory_prefetch_scan_limit,
            max_result_bytes=MAX_INPUT_MEMORY_BYTES, rank_scan=True),timeout=settings.memory_prefetch_timeout_seconds)
    except TimeoutError:
        return {**snapshot,'status':'unavailable','error':{'code':'memory_prefetch_timeout','retryable':True}}
    except (NexusError,AssistantError) as exc:
        return {**snapshot,'status':'unavailable','error':{'code':exc.code,'retryable':getattr(exc,'retryable',False)}}
    return {**snapshot,'status':'disabled' if result['status']=='disabled' else 'completed',
            'confirmed_empty':result['confirmed_empty'],'cache_valid':True,'result':result,
            'retrieved_at':datetime.now(UTC).isoformat()}


async def initialize_task(db, request, user, row):
    """Fill the uniquely claimed local task before remote launch; replaying clients never perform this read.

    Cancelling this preparatory request records a known local failure rather than
    leaving a row that appears to be running a remote model indefinitely. An
    independently cancelled task is never relaunched after the lookup finishes.
    """
    identity, user_id = row.local_run_id, user.user_id
    flow = copy.deepcopy(row.context_json['api_flow'])
    try:
        snapshot = await prefetch(request.app.state.memory_store,user_id,flow,request.app.state.settings)
    except asyncio.CancelledError:
        # Starlette cancellation scopes cancel every await until shielded. Keep
        # this short local write protected so a cancelled HTTP request cannot
        # invalidate its connection halfway through recording the known result.
        with anyio.CancelScope(shield=True):
            await db.execute(update(NexusRun).where(NexusRun.local_run_id==identity,NexusRun.status=='pending',
                NexusRun.nexus_run_id.is_(None)).values(status='failed',error_code='memory_prefetch_interrupted',
                    completed_at=datetime.now(UTC)).execution_options(synchronize_session=False))
            await db.commit()
        raise
    await db.refresh(row)
    if row.status != 'pending' or row.nexus_run_id:
        return False
    old = copy.deepcopy(row.context_json)
    flow = copy.deepcopy(old['api_flow'])
    flow.update(memory_prefetch=snapshot,memory_sources=[item['source'] for item in
        (snapshot.get('result') or {}).get('items',[])],state='planning')
    context = {**old,'api_flow':flow,'memory_context':model_snapshot(snapshot)}
    try:
        request_text = matter_plan.prepare_input(context)
    except AssistantError as exc:
        await db.execute(update(NexusRun).where(NexusRun.local_run_id == identity,
            NexusRun.status == 'pending', NexusRun.nexus_run_id.is_(None)).values(
                status='failed', intake_stage='failed', error_code=exc.code, completed_at=datetime.now(UTC)))
        await db.commit()
        raise
    claimed = await db.execute(update(NexusRun).where(NexusRun.local_run_id==identity,
        NexusRun.status=='pending',NexusRun.nexus_run_id.is_(None),NexusRun.context_json==old
        ).values(context_json=context,request_text=request_text).execution_options(synchronize_session=False))
    await db.commit()
    await db.refresh(row)
    return claimed.rowcount == 1 and row.status == 'pending'


def cached_empty(flow):
    """Reuse a confirmed empty start-of-task snapshot, never an unavailable or partial lookup."""
    snapshot = flow.get('memory_prefetch') or {}
    if not (snapshot.get('status')=='completed' and snapshot.get('confirmed_empty') is True
            and snapshot.get('cache_valid') is True):
        return None
    result = copy.deepcopy(snapshot['result'])
    result.update(retrieval_method='task_snapshot',next_steps=[],
        cache={'scope':'current_task','retrieved_at':snapshot['retrieved_at']})
    return result


def invalidate(flow, reason):
    """Stop reusing the empty snapshot after the same Agent successfully saves a new fact."""
    snapshot = flow.get('memory_prefetch')
    if snapshot:
        snapshot['cache_valid'] = False
        snapshot['invalidated_by'] = reason
