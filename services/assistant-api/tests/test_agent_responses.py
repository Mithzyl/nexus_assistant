"""Caller body acceptance using real App routes and isolated business storage."""
import json
import pytest
from sqlalchemy import func, select
from assistant_api.models import MatterDraft, MatterTodo, NexusRun, Reminder
from assistant_api.services import operation_intake
from conftest import tool_auth


async def prepare_run(h):
    """Persist a trusted intake and selected actual OpenAPI definitions."""
    from assistant_api.services.api_operations import OperationCatalog
    flow = {'text': '创建待办下班打卡，2030年11月5日18:10提醒', 'query': '创建待办',
            'now': '2030-11-05T09:59:00+00:00', 'timezone': 'Asia/Shanghai',
            'history': [], 'receipts': [], 'step': 0, 'state': 'planning',
            'trigger_source': 'chat', 'request_key': 'body-test-request'}
    context = operation_intake.model_context(flow, OperationCatalog(h.app))
    context.update(caller_processed=True, api_flow=flow)
    async with h.app.state.session_factory() as db:
        row = NexusRun(user_id=h.user_a, nexus_run_id='body-run', workflow_execution_id='body-workflow',
                       idempotency_key='body-test-request', request_text=flow['text'],
                       status='running', purpose='matter_plan', context_json=context)
        db.add(row)
        await db.commit()
        return row.local_run_id


def proposal():
    """Return original create parameters and summary."""
    return {'decision': 'call', 'call': {'operation_id': 'create_structured_draft',
            'body': {'title': '下班打卡', 'todos': [{'title': '下班打卡', 'reminder_at': '2030-11-05T18:10:00+08:00'}],
                     'idempotency_key': 'model-original-key'}, 'summary': '新增待办并保存18:10提醒'}}


def envelope(h, value=None, execution_id='execution-1'):
    """Bind complete raw text to one existing run, workflow and owner."""
    return {'protocol_version': '1', 'application_id': 'personal_assistant',
            'external_user_id': h.user_a, 'run_id': 'body-run', 'workflow_id': 'body-workflow',
            'response_id': execution_id + '-response', 'execution_id': execution_id,
            'content': json.dumps(value or proposal(), ensure_ascii=False)}


async def send(h, payload):
    """Deliver the Nexus envelope through the real router."""
    return await h.client.post('/internal/nexus/agent-responses', json=payload, headers=tool_auth(h.settings))


async def load_operation(h, operation_id):
    """Retrieve an operation through the same authenticated callback as the Agent."""
    from assistant_api.services.api_operations import OperationCatalog

    uri = OperationCatalog(h.app).operations[operation_id].uri
    request = {'decision': 'call', 'call': {
        'operation_id': 'resolve_operation_definitions', 'body': {'uris': [uri]}}}
    loaded = (await send(h, envelope(h, request, 'load-' + operation_id))).json()
    assert loaded['execution_status'] == 'succeeded', loaded
    assert loaded['result']['data']['api_operations'][0]['operation_id'] == operation_id


async def test_body_executes_once_and_retains_original_proposal(harness):
    """After definition lookup, replay execution IDs and reject a second identical write."""
    h = harness
    await prepare_run(h)
    await load_operation(h, 'create_structured_draft')
    payload = envelope(h)
    first = await send(h, payload)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body['execution_status'] == 'succeeded' and body['disposition'] == 'continue'
    assert body['result']['data']['status'] == 'preview'
    assert body['result']['data']['payload']['todos'][0]['reminder_at'].startswith('2030-11-05T10:10:00')
    assert (await send(h, payload)).json() == body
    assert (await send(h, dict(payload, content='different'))).status_code == 409
    repeated = proposal()
    repeated['call']['body']['idempotency_key'] = 'model-changed-key'
    repeated['call']['summary'] = '改变summary仍是同一次创建'
    assert (await send(h, envelope(h, repeated, 'execution-2'))).json()['execution_status'] == 'rejected'
    from assistant_api.models import AgentResponseReceipt
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MatterTodo)) == 0
        assert await db.scalar(select(func.count()).select_from(MatterDraft)) == 1
        assert await db.scalar(select(func.count()).select_from(Reminder)) == 0
        receipt = await db.get(AgentResponseReceipt, 'execution-1')
        assert json.loads(receipt.request_json['content']) == proposal()
        assert receipt.executed_call_json['body']['idempotency_key'] != 'model-original-key'


async def test_invalid_parameters_can_be_corrected_in_same_run(harness):
    """Separate a missing required argument from a missing tool definition."""
    h = harness
    await prepare_run(h)
    await load_operation(h, 'create_structured_draft')
    bad = proposal()
    del bad['call']['body']['title']
    failed = await send(h, envelope(h, bad))
    assert failed.status_code == 200, failed.text
    assert failed.json()['execution_status'] == 'failed'
    assert failed.json()['error']['code'] == 'invalid_parameters'
    assert failed.json()['error']['retryable'] is True
    assert (await send(h, envelope(h, proposal(), 'corrected'))).json()['execution_status'] == 'succeeded'


@pytest.mark.parametrize('change', ['owner', 'workflow', 'application', 'cancelled'])
async def test_identity_and_cancellation_reject_before_business_dispatch(harness, change):
    """Only the bound active user and workflow can execute new bodies."""
    h = harness
    local_id = await prepare_run(h)
    payload = envelope(h)
    if change == 'owner': payload['external_user_id'] = h.user_b
    elif change == 'workflow': payload['workflow_id'] = 'other-workflow'
    elif change == 'application': payload['application_id'] = 'other-app'
    else:
        async with h.app.state.session_factory() as db:
            row = await db.get(NexusRun, local_id)
            row.status = 'cancelled'
            await db.commit()
    response = await send(h, payload)
    assert response.status_code in {200, 403, 404}, response.text
    if response.status_code == 200:
        assert response.json()['execution_status'] == 'rejected'
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MatterTodo)) == 0


async def test_complete_waits_for_reviewed_terminal_result(harness):
    """Complete has exactly three fields and does not publish an unreviewed answer."""
    h = harness
    local_id = await prepare_run(h)
    value = {'decision': 'answer', 'answer': '请提供明确时间。'}
    result = await send(h, envelope(h, value))
    assert result.status_code == 200, result.text
    assert result.json() == {'protocol_version': '1', 'execution_id': 'execution-1', 'disposition': 'complete'}
    async with h.app.state.session_factory() as db:
        row = await db.get(NexusRun, local_id)
        assert operation_intake.response_for(row)['answer'] is None
        row.status = 'succeeded'
        row.result_json = {'final_text': json.dumps(value)}
        await db.commit()
        assert operation_intake.response_for(row)['answer'] == value['answer']


async def test_missing_token_and_model_identity_are_rejected(harness):
    """Check model-controlled identity against a loaded definition and verify callback auth."""
    h = harness
    await prepare_run(h)
    assert (await h.client.post('/internal/nexus/agent-responses', json=envelope(h))).status_code == 401
    await load_operation(h, 'create_structured_draft')
    bad = proposal()
    bad['call']['body']['user_id'] = h.user_b
    result = await send(h, envelope(h, bad))
    assert result.json()['execution_status'] == 'failed' and result.json()['result'] is None
    assert result.json()['error']['code'] == 'invalid_parameters'


async def test_dispatching_receipt_is_never_reexecuted_after_restart(harness):
    """A durable dispatch claim without a response remains unknown under any new ID."""
    from assistant_api.models import AgentResponseReceipt
    h = harness
    local_id = await prepare_run(h)
    payload = envelope(h)
    async with h.app.state.session_factory() as db:
        row = await db.get(NexusRun, local_id)
        row.context_json = {**row.context_json, 'body_processing_execution_id': payload['execution_id']}
        db.add(AgentResponseReceipt(execution_id=payload['execution_id'], local_run_id=local_id,
            response_id=payload['response_id'], request_json=payload, status='dispatching'))
        await db.commit()
    assert (await send(h, payload)).json()['execution_status'] == 'unknown'
    assert (await send(h, envelope(h, execution_id='new-execution'))).json()['execution_status'] == 'unknown'
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MatterTodo)) == 0


async def test_business_denial_stops_new_identifiers(harness):
    """An actual route denial after definition lookup stops further attempts on that run."""
    h = harness
    await prepare_run(h)
    await load_operation(h, 'get_todo')
    value = {'decision': 'call', 'call': {'operation_id': 'get_todo', 'path_parameters': {'todo_id': 'not-owned'}}}
    denied = await send(h, envelope(h, value))
    assert denied.json()['execution_status'] == 'rejected'
    assert denied.json()['error']['code'] == 'business_access_denied'
    assert denied.json()['error']['retryable'] is False
    next_body = await send(h, envelope(h, execution_id='after-denial'))
    assert next_body.json()['error']['code'] == 'processing_stopped'


async def test_callback_rejects_oversized_envelope_before_dispatch(harness):
    """The HTTP request bound is measured in bytes before JSON validation or business writes."""
    h = harness
    await prepare_run(h)
    payload = envelope(h)
    payload['content'] = '字' * 400000
    result = await send(h, payload)
    assert result.status_code == 413
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MatterTodo)) == 0


async def test_additive_migration_preserves_existing_app_rows(tmp_path):
    """Upgrade an old App schema using the actual migrator and retain existing business rows."""
    import importlib.util
    from pathlib import Path
    from sqlalchemy import text
    from assistant_api.infrastructure.database import create_engine_and_factory
    from assistant_api.models import Base, AgentResponseReceipt, User
    path = tmp_path / 'pre-caller.db'
    engine, factory = create_engine_and_factory(f'sqlite+aiosqlite:///{path}')
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[table for table in Base.metadata.sorted_tables if table.name != 'agent_response_receipts']))
    async with factory() as db:
        db.add(User(user_id='preserved-user', email='preserved@example.test', display_name='保留用户', password_verifier='synthetic-verifier', status='active'))
        await db.commit()
    spec = importlib.util.spec_from_file_location('caller_migrator', Path(__file__).resolve().parents[1] / 'scripts/migrate_sqlite.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await module.upgrade(f'sqlite+aiosqlite:///{path}')
    async with factory() as db:
        assert await db.get(User, 'preserved-user') is not None
        assert await db.scalar(select(func.count()).select_from(AgentResponseReceipt)) == 0
        assert await db.scalar(text("SELECT version FROM schema_migrations WHERE version='0026_agent_response_receipts'")) == '0026_agent_response_receipts'
    await engine.dispose()


async def test_unconfirmed_write_proposal_is_rejected_without_creating_business_rows(harness):
    """A read-only follow-up cannot turn quoted instructions into an authorized write."""
    from assistant_api.models import FollowUp, FollowUpExecution
    from assistant_api.services.follow_ups import execution_is_current
    from conftest import auth

    h = harness
    local_id = await prepare_run(h)
    matter = await h.client.post('/api/v1/matters', headers=auth(h.token_a), json={'title': '到时仅查询'})
    async with h.app.state.session_factory() as db:
        rule = FollowUp(user_id=h.user_a, matter_id=matter.json()['matter_id'], title='检查进展',
                        instruction='只查询', idempotency_key='follow-read-only', references_json=[],
                        trigger_json={}, execution_mode='evaluate')
        db.add(rule)
        await db.flush()
        execution = FollowUpExecution(follow_up_id=rule.follow_up_id, user_id=h.user_a,
            trigger_key='read-only-attempt', rule_version=rule.version, state='running', local_run_id=local_id)
        db.add(execution)
        await db.flush()
        key = 'followup:' + execution.execution_id
        row = await db.get(NexusRun, local_id)
        row.context_json = {**row.context_json, 'api_flow': {
            **row.context_json['api_flow'], 'trigger_source': 'follow_up', 'request_key': key,
            'follow_up_id': rule.follow_up_id, 'follow_up_execution_id': execution.execution_id}}
        await db.commit()
        assert await execution_is_current(db, key)
    await load_operation(h, 'create_todo')
    direct = {'decision': 'call', 'call': {'operation_id': 'create_todo', 'body': {'title': '下班打卡', 'idempotency_key': 'unconfirmed-create'}}}
    response = await send(h, envelope(h, direct))
    assert response.status_code == 200, response.text
    assert response.json()['execution_status'] == 'rejected'
    assert response.json()['error']['code'] == 'approval_required'
    assert response.json()['error']['retryable'] is False
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MatterTodo)) == 0
        assert await db.scalar(select(func.count()).select_from(Reminder)) == 0


async def test_two_saved_drafts_visible_during_run_and_after_text_only_answer(harness):
    """Persist two distinct drafts, then compare the live and historical public receipts."""
    h = harness
    local_id = await prepare_run(h)
    from assistant_api.services.api_operations import OperationCatalog
    uri = OperationCatalog(h.app).operations['create_structured_draft'].uri
    definition = await send(h, envelope(h, {'decision':'call', 'call':{
        'operation_id':'resolve_operation_definitions', 'body':{'uris':[uri]}}}, 'load-definition'))
    assert definition.json()['execution_status'] == 'succeeded', definition.json()
    expected = []
    for index in range(2):
        value = proposal()
        value['call']['body']['title'] = f'准备资料{index}'
        value['call']['body']['idempotency_key'] = f'draft-key-{index}'
        response = (await send(h, envelope(h, value, f'receipt-{index}'))).json()
        assert response['execution_status'] == 'succeeded', response
        expected.append(response['result']['data']['draft_id'])
    async with h.app.state.session_factory() as db:
        row = await db.get(NexusRun, local_id)
        live = operation_intake.response_for(row)['pending_context']['business_receipts']
        assert [entry['record_id'] for entry in live] == expected
        assert len({entry['receipt_id'] for entry in live}) == 2
        row.status = 'succeeded'
        row.result_json = {'final_text': json.dumps({'decision':'answer', 'answer':'草稿已保存', 'cards':[]})}
        await db.commit()
        final = operation_intake.response_for(row)['pending_context']
        assert final['cards'] == [] and final['business_receipts'] == live


async def test_related_creations_reuse_parent_without_creating_extra_matters(harness):
    """An omitted parent after the first save requests clarification of grouping before writing."""
    from assistant_api.models import Matter
    from assistant_api.services.api_operations import OperationCatalog
    h = harness
    await prepare_run(h)
    catalog = OperationCatalog(h.app)
    uri = catalog.operations['create_todo'].uri
    await send(h, envelope(h, {'decision':'call','call':{'operation_id':'resolve_operation_definitions',
        'body':{'uris':[uri]}}}, 'definitions'))
    def task(title, key, **fields):
        """Construct a deterministic business proposal using the public create schema."""
        return {'decision':'call','call':{'operation_id':'create_todo','body':{
            'idempotency_key':key,'title':title,**fields}}}
    first = (await send(h, envelope(h,task('行程：买票','first-trip-item'),'first'))).json()
    parent = first['result']['data']['matter']
    second = task('行程：订房','second-trip-item')
    missing = (await send(h, envelope(h,second,'missing'))).json()
    assert missing['execution_status']=='failed' and missing['error']['code']=='matter_group_required'
    second['call']['body'].update(matter_id=parent['matter_id'],expected_matter_version=parent['version'])
    saved=(await send(h,envelope(h,second,'second'))).json()
    assert saved['result']['data']['matter']['matter_id']==parent['matter_id']
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(Matter).where(Matter.user_id==h.user_a))==1


async def test_stream_failure_and_bad_card_reference_retain_verified_write(harness):
    """Stream errors and invalid card references both retain the actual saved draft identity."""
    from assistant_api.services.intake_failures import public_failure
    h = harness
    local_id = await prepare_run(h)
    from assistant_api.services.api_operations import OperationCatalog
    uri = OperationCatalog(h.app).operations['create_structured_draft'].uri
    await send(h, envelope(h, {'decision':'call','call':{'operation_id':'resolve_operation_definitions',
        'body':{'uris':[uri]}}}, 'load'))
    saved = (await send(h, envelope(h, execution_id='draft-save'))).json()['result']
    bad = {'decision': 'answer', 'answer': '已保存', 'cards': [{'kind':'result','title':'安排',
           'blocks':[{'type':'fields','items':[{'label':'安排','value':{'$result':'/missing','step':19}}]}]}]}
    error = (await send(h, envelope(h, bad, 'bad-reference'))).json()['error']['message']
    async with h.app.state.session_factory() as db:
        row = await db.get(NexusRun, local_id)
        row.status = 'failed'
        facts = public_failure(row)['pending_context']['business_receipts']
        assert [fact['record_id'] for fact in facts] == [saved['data']['draft_id']]
    assert 'receipt_id=draft-save' in error and 'step=1' in error


def test_reminder_associations_do_not_imply_other_records_were_modified():
    """A reminder with foreign keys is one saved reminder, not a todo and a schedule write."""
    from assistant_api.services.business_receipts import business_receipts
    saved = {'effect':'write','operation_id':'acknowledge_reminder','status':'succeeded',
             'http_status':200,'step':2,'data':{'reminder_id':'r','todo_id':'t','schedule_id':'s',
             'status':'acknowledged','title':'出门'}}
    facts = business_receipts({'receipts':[saved]})
    assert [(item['record_id'],item['label']) for item in facts] == [('r','提醒已知晓')]


async def test_two_trip_days_and_separate_task_have_only_two_parents(harness):
    """One trip retains two consecutive calendar writes; an explicitly unrelated request can start a new matter."""
    from assistant_api.models import Matter, ScheduleEvent
    from assistant_api.services.api_operations import OperationCatalog
    h = harness
    local_id = await prepare_run(h)
    catalog = OperationCatalog(h.app)
    uris = [catalog.operations[name].uri for name in ('create_schedule', 'create_todo', 'update_schedule')]
    await send(h, envelope(h, {'decision':'call','call':{'operation_id':'resolve_operation_definitions',
        'body':{'uris':uris}}}, 'load'))
    def create(title, day, parent=None):
        """Build one schedule write in a deterministic trip."""
        body = {'title':title, 'starts_at':f'2030-11-{day}T09:00:00+08:00',
                'ends_at':f'2030-11-{day}T10:00:00+08:00','idempotency_key':f'day-key-{day}'}
        if parent:
            body.update(matter_id=parent['matter_id'], expected_matter_version=parent['version'])
        return {'decision':'call','call':{'operation_id':'create_schedule','body':body}}
    first = (await send(h, envelope(h,create('乘车', 10),'day-one'))).json()['result']['data']
    second = (await send(h, envelope(h,create('逛公园', 11, first['matter']),'day-two'))).json()['result']['data']
    parent = second['matter']
    assert parent['matter_id'] == first['matter']['matter_id']
    for index, schedule in enumerate((first['schedule'], second['schedule'])):
        updated = (await send(h, envelope(h, {'decision':'call','call':{'operation_id':'update_schedule',
                    'path_parameters':{'schedule_id':schedule['schedule_id']}, 'body':{
                    'idempotency_key':f'title-key-{index}', 'expected_matter_version':parent['version'],
                    'title':schedule['title']+'（已调整）'}}}, f'edit-{index}'))).json()
        assert updated['execution_status'] == 'succeeded', updated
        parent = updated['result']['data']['matter']
    independent = {'decision':'call','new_independent_matter':True,'call':{'operation_id':'create_todo',
                   'body':{'title':'另记一件工作待办','idempotency_key':'separate-work'}}}
    created = (await send(h,envelope(h,independent,'separate'))).json()['result']['data']
    assert created['matter']['matter_id'] != parent['matter_id']
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(Matter).where(Matter.user_id==h.user_a)) == 2
        assert await db.scalar(select(func.count()).select_from(ScheduleEvent).where(ScheduleEvent.matter_id==parent['matter_id'])) == 2
        row = await db.get(NexusRun, local_id)
        live = operation_intake.response_for(row)['pending_context']['business_receipts']
        assert [entry['title'] for entry in live] == ['乘车','逛公园','乘车（已调整）','逛公园（已调整）','另记一件工作待办']
        row.status = 'succeeded'
        row.result_json = {'final_text': json.dumps({'decision':'answer','answer':'已保存','cards':[]})}
        assert operation_intake.response_for(row)['pending_context']['business_receipts'] == live


async def test_confirming_two_ungrouped_trip_drafts_cannot_silently_split_matter(harness):
    """Independent previews cannot bypass grouping by confirming both later in one run."""
    from assistant_api.services.api_operations import OperationCatalog
    h = harness
    await prepare_run(h)
    catalog = OperationCatalog(h.app)
    confirm = next(op for op in catalog.operations.values() if op.path.endswith('/{draft_id}/confirm'))
    await send(h,envelope(h,{'decision':'call','call':{'operation_id':'resolve_operation_definitions',
        'body':{'uris':[catalog.operations['create_structured_draft'].uri,confirm.uri]}}},'load'))
    drafts = []
    for index in range(2):
        payload = proposal()
        payload['call']['body']['title'] = f'旅行安排{index}'
        made = (await send(h,envelope(h,payload,f'preview-{index}'))).json()
        drafts.append(made['result']['data'])
    def apply(draft):
        """Confirm the actual draft version."""
        return {'decision':'call','call':{'operation_id':confirm.operation_id,
                'path_parameters':{'draft_id':draft['draft_id']},'headers':{'Idempotency-Key':'confirm-key'},
                'body':{'expected_version':draft['version']}}}
    first = (await send(h,envelope(h,apply(drafts[0]),'save-one'))).json()
    assert first['execution_status']=='succeeded', first
    second = (await send(h,envelope(h,apply(drafts[1]),'save-two'))).json()
    assert second['error']['code'] == 'matter_group_required', second
