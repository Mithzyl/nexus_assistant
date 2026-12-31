"""Exercise confirmed user choices against deferred candidate proposals in isolated SQLite."""
from datetime import UTC, datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from assistant_api.models import MemoryEntry, MemoryOperation, NexusRun, User
from assistant_api.services import conversation_topics as topics, memory_repository, operation_intake
from conftest import auth
from test_owned_memory import owned, command

NOW = datetime(2026, 12, 2, 9, tzinfo=UTC)
QUOTE = '我选酒店时喜欢安静的房间。'
TRIP = '海陵岛酒店三晚报价1,500元，周五下午两点取车。'
PREFERENCE = '出行时我一般喜欢坐火车靠窗的位置'
REWRITE = '乘火车时优先选靠窗座位'


async def completed_run(h, key, text=QUOTE):
    """Save a completed chat with text, side effects and a frozen completion instant."""
    async with h.app.state.session_factory() as db, db.begin():
        row = NexusRun(user_id=h.a, purpose='matter_plan', idempotency_key=key, status='succeeded', created_at=NOW,
                       completed_at=NOW, request_text='不能提取此处的系统说明',
                       context_json={'caller_processed':True,'text': text, 'api_flow': {'trigger_source': 'chat'}},
                       result_json={'final_text':'{"decision":"answer","answer":"收到","cards":[]}'})
        db.add(row)
        await db.flush()
        return row.local_run_id


async def propose(h, run_id, batch_id='sample', text=QUOTE, quote=QUOTE):
    """Stage a mock model proposal and commit through the caller's transaction."""
    from assistant_api.services.memory_candidates import apply_extracted_candidates
    async with h.app.state.session_factory() as db, db.begin():
        row = await db.get(NexusRun, run_id)
        return await apply_extracted_candidates(db, h.app.state.memory_store, h.a, [
            {'source_run_id':run_id,'source_quote':quote,'text':text}], [row], batch_id=batch_id)


async def queue_preference(h, run_id):
    """Register a real after-answer command before the isolated chat reaches its terminal state."""
    async with h.app.state.session_factory.begin() as db:
        row = await db.get(NexusRun, run_id)
        row.status = 'running'
        row.context_json = {**row.context_json, 'api_flow': {'trigger_source': 'chat', 'text': row.context_json['text']}}
    async with h.app.state.session_factory() as db:
        receipt = await memory_repository.agent_command(
            db, h.app.state.memory_store, await db.get(User, h.a), run_id,
            {'action': 'propose', 'intent': 'incidental', 'execution': 'after_answer',
             'source_quote': PREFERENCE, 'text': REWRITE}, key='after-travel')
    async with h.app.state.session_factory.begin() as db:
        (await db.get(NexusRun, run_id)).status = 'succeeded'
    return receipt['operation_id']


@pytest.mark.parametrize('queue_state', ['awaiting_answer', 'ready', 'succeeded'])
async def test_same_quote_from_queue_and_batch_has_one_review(owned, queue_state):
    """The registered quote wins before and after worker execution even with different wording."""
    h = owned
    run_id = await completed_run(h, 'queue-overlap', TRIP + PREFERENCE + '。我更喜欢清晨出发。')
    operation_id = await queue_preference(h, run_id)
    if queue_state != 'awaiting_answer':
        await memory_repository.release_after_answer(h.app, run_id)
    if queue_state == 'succeeded':
        assert await memory_repository.process_pending(h.app) == 1
    async with h.app.state.session_factory() as db:
        assert (await db.get(MemoryOperation, operation_id)).status == queue_state
    assert await propose(h, run_id, 'analysis', '火车选座希望临窗', '喜欢坐火车靠窗的位置') == []
    await memory_repository.process_pending(h.app)
    page = (await h.client.get('/api/v1/memory', headers=auth(h.token))).json()
    entry, = page['items']
    assert entry['status'] == 'candidate' and entry['text'] == REWRITE
    assert (await command(h, action='forget', entry_id=entry['entry_id'], expected_version=1)).status_code == 200
    assert await propose(h, run_id, 'retry', '乘车喜欢临窗', '坐火车靠窗的位置') == []
    assert not [m for m in (await h.client.get('/api/v1/memory', headers=auth(h.token))).json()['items']
                if m['status'] == 'candidate']
    # Rejecting a preference does not reserve every other sentence from that turn.
    other, = await propose(h, run_id, 'different', '偏爱早班', '我更喜欢清晨出发')
    assert other['status'] == 'candidate' and not h.calls


async def test_concurrent_worker_and_batch_share_overlapping_evidence(owned):
    """Competing writers with shifted, overlapping quotes must not commit two review targets."""
    import asyncio
    h = owned
    run_id = await completed_run(h, 'competing-queues', PREFERENCE + '可以看风景。')
    await queue_preference(h, run_id)
    await memory_repository.release_after_answer(h.app, run_id)
    handled, applied = await asyncio.gather(
        memory_repository.process_pending(h.app),
        propose(h, run_id, 'concurrent', '火车上想坐窗口', '我一般喜欢坐火车靠窗的位置可以看风景'),
    )
    assert handled == 1 and applied == []
    async with h.app.state.session_factory() as db:
        assert list(await db.scalars(select(MemoryEntry.status))) == ['candidate']


async def test_active_and_late_queue_reuse_evidence(owned):
    """A previously saved proposal must not be recreated by a late worker or a replay."""
    h = owned
    run_id = await completed_run(h, 'batch-first', TRIP + PREFERENCE)
    first, = await propose(h, run_id, 'first', '火车临窗', '喜欢坐火车靠窗的位置')
    await queue_preference(h, run_id)
    assert await memory_repository.process_pending(h.app) == 1
    assert (await command(h, action='confirm', entry_id=first['entry_id'], expected_version=1)).status_code == 200
    assert await propose(h, run_id, 'again', '优先选窗边', '一般喜欢坐火车靠窗的位置') == []
    async with h.app.state.session_factory() as db:
        entries = list(await db.scalars(select(MemoryEntry)))
        assert [(entry.entry_id, entry.status) for entry in entries] == [(first['entry_id'], 'active')]


async def test_rejection_covers_existing_overlapping_candidates_only(owned):
    """Simulate duplicate rows from an older release without using the new proposal checks."""
    from assistant_api.models.memory import MemoryCandidateEvidence, MemoryVersion
    from assistant_api.services.memory_candidates import index_memory_evidence
    h = owned
    run_id = await completed_run(h, 'duplicates', TRIP + PREFERENCE + '。我喜欢早餐喝茶。')
    first, = await propose(h, run_id, 'first', REWRITE, PREFERENCE)
    other, = await propose(h, run_id, 'separate', '早上喝茶', '我喜欢早餐喝茶')
    store = h.app.state.memory_store
    async with h.app.state.session_factory.begin() as db:
        body = {'text': '临窗座位', 'source': {'local_run_id': run_id, 'proposed_by': 'ai',
                                            'source_quote': '喜欢坐火车靠窗的位置'}}
        duplicate = MemoryEntry(user_id=h.a, status='candidate', body=store.encrypt(h.a, body))
        db.add(duplicate)
        await db.flush()
        db.add(MemoryVersion(entry_id=duplicate.entry_id, entry_version=1, status='candidate',
                             body=duplicate.body, sensitive=False, memory_type='free_text'))
        await index_memory_evidence(db, store, duplicate, body)
    assert (await command(h, action='forget', entry_id=first['entry_id'], expected_version=1)).status_code == 200
    async with h.app.state.session_factory() as db:
        assert list(await db.scalars(select(MemoryEntry.entry_id).where(MemoryEntry.status == 'candidate'))) == [other['entry_id']]
        prior = await db.get(MemoryVersion, (duplicate.entry_id, 1))
        assert prior.status == 'candidate' and (await db.get(MemoryVersion, (duplicate.entry_id, 2))).status == 'forgotten'
        identifiers = list(await db.scalars(select(MemoryCandidateEvidence.content_identifier)))
        assert identifiers and all(isinstance(value, bytes) and len(value) == 32 for value in identifiers)


async def test_mixed_turn_keeps_trip_but_not_forgotten_preference(owned, monkeypatch):
    """Verify the directory, facts, history, original-message tool and first request on the same source."""
    h = owned
    monkeypatch.setattr(topics, 'utc_now', lambda: NOW)
    source = await completed_run(h, 'mixed', TRIP + PREFERENCE + '。')
    received, = await propose(h, source, 'mixed', REWRITE, PREFERENCE)
    async with h.app.state.session_factory.begin() as db:
        row = await db.get(NexusRun, source)
        row.result_json = {'final_text': json.dumps({'decision': 'answer', 'answer': TRIP + REWRITE, 'cards': []})}
        await topics.apply_topic_updates(db, h.a, [{
            'action': 'create', 'topic_title': '海陵岛酒店及取车', 'topic_scope': '周末出行',
            'aliases': ['海陵岛', PREFERENCE, '靠窗'], 'source_run_ids': [source],
            'facts': [{'action': 'add', 'source_run_id': source, 'text': text}
                      for text in ['海陵岛酒店三晚报价1,500元', '周五下午两点取车', REWRITE]],
        }], [row], now=NOW)
    assert (await command(h, action='forget', entry_id=received['entry_id'], expected_version=1)).status_code == 200
    headers = auth(h.token)
    catalog, = (await h.client.get('/api/v1/conversation-topics', headers=headers)).json()['items']
    assert catalog['topic_title'] == '海陵岛酒店及取车' and catalog['aliases'] == ['海陵岛']
    hidden_alias = await h.client.get('/api/v1/conversation-topics', headers=headers, params={'query': '靠窗'})
    assert hidden_alias.json()['items'] == []
    topic_url = '/api/v1/conversation-topics/' + catalog['topic_id']
    original_url = f'/api/v1/conversation-history/{source}/original-message'
    for url in (topic_url, topic_url + '/history', '/api/v1/conversation-history?query=海陵岛', original_url):
        response = await h.client.get(url, headers=headers)
        assert response.status_code == 200
        assert '1,500元' in response.text and '两点取车' in response.text
        assert '靠窗' not in response.text
    assert (await h.client.get(original_url, headers=auth(h.other))).status_code == 404
    async with h.app.state.session_factory() as db:
        first, = await operation_intake.message_history(db, SimpleNamespace(user_id=h.a), '继续', source)
        assert first['source_run_id'] == source
        assert all('靠窗' not in msg['text'] and TRIP in msg['text'] for msg in first['messages'])
        stored = await db.get(NexusRun, source)
        assert PREFERENCE in stored.context_json['text'] and REWRITE in json.loads(stored.result_json['final_text'])['answer']


@pytest.mark.parametrize('reply', [
    '另外，低枕头这条我已经单独存成一条待确认的偏好，还没生效。',
    '已经登记「低枕头」；你还可以调整。',
    '低 枕 头这项等你决定。',
    '酒店报价为1,500元，低枕头已登记，周五下午两点取车。',
])
async def test_rejected_choice_before_preference_verb_never_reaches_history(owned, reply, monkeypatch):
    """A declined choice can precede the preference verb or have no verb in the assistant's answer."""
    h = owned
    monkeypatch.setattr(topics, 'utc_now', lambda: NOW)
    quote = '我住酒店一向喜欢低枕头。'
    # The user can repeat the same choice outside the cited preference, for example in a formatting request.
    user_message = TRIP + quote + '我还喜欢早餐喝茶。第二行用“低枕头”开头描述我的习惯。'
    source = await completed_run(h, 'rewritten', user_message)
    receipt, = await propose(h, source, text='住酒店时喜欢低枕头', quote=quote)
    async with h.app.state.session_factory.begin() as db:
        row = await db.get(NexusRun, source)
        answer = TRIP + reply + '早餐喝茶。'
        row.result_json = {'final_text': json.dumps({'decision': 'answer', 'answer': answer, 'cards': []})}
        await topics.apply_topic_updates(db, h.a, [{
            'action': 'create', 'topic_title': '海陵岛酒店及取车', 'topic_scope': '周末出行',
            'source_run_ids': [source], 'facts': [{'action': 'add', 'source_run_id': source, 'text': answer}],
        }], [row], now=NOW)
    assert (await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)).status_code == 200
    headers = auth(h.token)
    catalog, = (await h.client.get('/api/v1/conversation-topics', headers=headers)).json()['items']
    topic_url = '/api/v1/conversation-topics/' + catalog['topic_id']
    for path in (topic_url, topic_url + '/history', '/api/v1/conversation-history?query=海陵岛'):
        visible = await h.client.get(path, headers=headers)
        assert visible.status_code == 200
        assert '低枕头' not in visible.text.replace(' ', '')
        assert all(word in visible.text for word in ('1,500元', '取车', '早餐喝茶'))
    hidden = await h.client.get('/api/v1/conversation-history', params={'query': '低枕头'}, headers=headers)
    assert hidden.json()['items'] == []
    async with h.app.state.session_factory() as db:
        turn, = await operation_intake.message_history(db, SimpleNamespace(user_id=h.a), '查报价', source)
        assert '低枕头' not in str(turn).replace(' ', '')
        saved = await db.get(NexusRun, source)
        assert saved.context_json['text'] == user_message
        assert json.loads(saved.result_json['final_text'])['answer'] == answer


async def test_confirmed_model_fact_excludes_workflow_notes_without_editing_owner_words(owned):
    """New model text and legacy projections must distinguish an active preference from review metadata."""
    from assistant_api.services.task_memory import model_snapshot
    h = owned
    store = h.app.state.memory_store
    quote = '坐火车我习惯选靠窗座位。'
    fact = '用户坐火车习惯选靠窗座位。'
    source = await completed_run(h, 'window-seat', quote)
    annotated = '用户坐火车习惯选靠窗座位（AI改写，待用户确认，尚未生效）。'
    receipt, = await propose(h, source, text=annotated, quote=quote)
    identity = receipt['entry_id']
    async with h.app.state.session_factory.begin() as db:
        row = await db.get(MemoryEntry, identity)
        body = store.decrypt(h.a, row.body)
        assert body['text'] == fact
        assert body['source']['source_quote'] == quote
        # Simulate a pre-upgrade candidate without modifying the immutable history.
        row.body = store.encrypt(h.a, {**body, 'text': annotated})
    assert (await store.list_application_memory(h.a))['items'][0]['text'] == fact
    assert (await command(h, action='confirm', entry_id=identity, expected_version=1)).status_code == 200
    async with h.app.state.session_factory() as db:
        row = await db.get(MemoryEntry, identity)
        assert row.status == 'active' and store.decrypt(h.a, row.body)['text'] == fact
        legacy = SimpleNamespace(**{key: getattr(row, key) for key in (
            'entry_id', 'entry_version', 'status', 'sensitive', 'memory_type', 'created_at', 'updated_at')})
        legacy.body = store.encrypt(h.a, {**store.decrypt(h.a, row.body), 'text': annotated})
        assert store.project(h.a, legacy)['text'] == fact
    recalled = await h.client.post('/api/v1/business-memory/query', headers=auth(h.token), json={'mode': 'browse'})
    item, = model_snapshot({'status': 'completed', 'result': recalled.json()})['result']['items']
    assert (item['text'], item['version'], item['status']) == (fact, 2, 'active')
    own = '我在等酒店确认（待确认，尚未生效）。'
    assert (await command(h, action='correct', entry_id=identity, text=own, expected_version=2)).status_code == 200
    assert (await store.list_application_memory(h.a))['items'][0]['text'] == own


@pytest.mark.parametrize('whole_quote', [False, True])
async def test_rejecting_one_preference_preserves_the_other_and_the_price(owned, whole_quote):
    """An overlong model citation or the same preference verb must not hide independent clauses."""
    from assistant_api.services.memory_candidates import visible_topic_facts
    h = owned
    independent = '我喜欢早餐喝茶'
    message = TRIP + PREFERENCE + '。' + independent
    source = await completed_run(h, 'two-preferences', message)
    receipt, = await propose(h, source, 'review', REWRITE, message if whole_quote else PREFERENCE)
    assert (await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)).status_code == 200
    other, = await propose(h, source, 'unrelated', '早餐饮茶', independent)
    assert other['status'] == 'candidate'
    async with h.app.state.session_factory() as db:
        facts = [{'source_run_id': source, 'text': phrase} for phrase in
                 [independent, '酒店三晚报价1,500元', '周五下午两点取车', '习惯在周五取车', '喜欢坐火车靠窗']]
        assert await visible_topic_facts(db, h.a, facts) == facts[:4]
        combined, = await visible_topic_facts(db, h.a, [{'source_run_id': source, 'text': message}])
        assert TRIP in combined['text'] and independent in combined['text'] and '靠窗' not in combined['text']
    response = await h.client.get('/api/v1/conversation-history', params={'query': '靠窗'}, headers=auth(h.token))
    assert response.json()['items'] == []
    visible = await h.client.get(f'/api/v1/conversation-history/{source}/original-message', headers=auth(h.token))
    assert TRIP in visible.text and independent in visible.text and '靠窗' not in visible.text


@pytest.mark.parametrize('later_quote', ['长途乘车的话我会选靠窗那一排', '我会选靠窗那一排'])
async def test_repeated_rewrite_does_not_reveal_a_second_source(owned, later_quote):
    """A duplicate with a new quotation must stay hidden even when the entry retains its first source."""
    h = owned
    first = await completed_run(h, 'train-first', PREFERENCE)
    second = await completed_run(h, 'train-second', TRIP + '长途乘车的话我会选靠窗那一排。')
    receipt, = await propose(h, first, 'receipt', REWRITE, PREFERENCE)
    assert await propose(h, second, 'copy', REWRITE, later_quote) == []
    await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)
    response = await h.client.get(f'/api/v1/conversation-history/{second}/original-message', headers=auth(h.token))
    assert TRIP in response.text and '靠窗' not in response.text
    assert await propose(h, second, 'copy-retry', '希望坐在窗边', '选靠窗那一排') == []


async def test_real_intake_sends_only_visible_history_to_mock_agent(harness, tmp_path, monkeypatch):
    """Inspect the actual next App request after rejecting a preference through the account API."""
    import base64
    key = tmp_path / 'account.key'
    key.write_bytes(base64.urlsafe_b64encode(bytes(32)))
    monkeypatch.setattr(harness.app.state.memory_store, 'key_path', key)
    h = SimpleNamespace(app=harness.app, client=harness.client, token=harness.token_a, a=harness.user_a)
    harness.fake.final_text = json.dumps({'decision': 'answer', 'answer': TRIP + REWRITE, 'cards': []})
    url = '/api/v1/matters/intake'
    first = await h.client.post(url, headers=auth(h.token), json={'text': TRIP + PREFERENCE, 'idempotency_key': 'trip-start'})
    assert first.status_code == 200, first.text
    source = first.json()['local_run_id']
    receipt, = await propose(h, source, 'quoted', REWRITE, PREFERENCE)
    assert (await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)).status_code == 200
    harness.fake.final_text = json.dumps({'decision': 'answer', 'answer': '1,500元', 'cards': []})
    follow = await h.client.post(url, headers=auth(h.token), json={'text': '酒店多少钱？', 'idempotency_key': 'trip-price'})
    assert follow.status_code == 200, follow.text
    wire = next(call for call in reversed(harness.fake.calls) if call['path'] == '/api/v1/app/runs')
    submitted = json.loads(json.loads(wire['body'])['user_request'])
    turn, = submitted['history']
    assert turn['source_run_id'] == source
    assert all(TRIP in msg['text'] and '靠窗' not in msg['text'] for msg in turn['messages'])
    assert '靠窗' not in str(submitted.get('memory_context'))


async def test_redact_before_paging_and_only_decrypt_this_source(owned, monkeypatch):
    """A quote crossing a page boundary must be masked before slicing; unrelated bodies stay encrypted."""
    from assistant_api.models.memory import MemoryCandidateEvidence
    h = owned
    unrelated = await completed_run(h, 'elsewhere')
    unrelated_entry, = await propose(h, unrelated, 'elsewhere')
    source = await completed_run(h, 'long-history', TRIP + '资料' * 1550 + '。' + PREFERENCE + '。尾页' * 100)
    entry, = await propose(h, source, 'review', REWRITE, PREFERENCE)
    for receipt in (unrelated_entry, entry):
        assert (await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)).status_code == 200
    async with h.app.state.session_factory() as db:
        forbidden = (await db.get(MemoryEntry, unrelated_entry['entry_id'])).body
    store = h.app.state.memory_store
    decrypt = store.decrypt

    def check_source(user_id, ciphertext):
        """Fail if a read of this turn ever opens another turn's preference."""
        assert ciphertext != forbidden
        return decrypt(user_id, ciphertext)

    monkeypatch.setattr(store, 'decrypt', check_source)
    params = {'source_run_id': source}
    parts = []
    for _ in range(3):
        page = (await h.client.get('/api/v1/conversation-history', params=params, headers=auth(h.token))).json()
        parts.append(page['items'][0]['text'])
        if not page['next_cursor']:
            break
        params['cursor'] = page['next_cursor']
    message = json.loads(''.join(parts))['user_message']
    assert len(parts) == 2 and '靠窗' not in message and TRIP in message and '尾页' in message
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(MemoryCandidateEvidence.entry_id).where(
            MemoryCandidateEvidence.source_run_id == source))


async def test_unindexed_forgotten_entry_never_exposes_history(owned):
    """During a legacy upgrade do not return possibly rejected text until evidence can be located."""
    from sqlalchemy import delete
    from assistant_api.models.memory import MemoryCandidateEvidence
    from assistant_api.services.memory_candidates import rebuild_legacy_evidence
    h = owned
    source = await completed_run(h, 'old', TRIP + PREFERENCE)
    receipt, = await propose(h, source, 'old', REWRITE, PREFERENCE)
    await command(h, action='forget', entry_id=receipt['entry_id'], expected_version=1)
    async with h.app.state.session_factory.begin() as db:
        await db.execute(delete(MemoryCandidateEvidence))
    url = f'/api/v1/conversation-history/{source}/original-message'
    original = (await h.client.get(url, headers=auth(h.token))).json()
    assert '靠窗' not in original['message']
    assert await rebuild_legacy_evidence(h.app.state.memory_store) == 1
    restored = (await h.client.get(url, headers=auth(h.token))).json()
    assert TRIP in restored['message'] and '靠窗' not in restored['message']


async def test_background_review_cannot_quote_around_an_explicit_refusal(owned):
    """A model cannot drop the local refusal from its quote, or discard an independent permitted preference."""
    denied = '我住酒店喜欢低枕头'
    allowed = '我坐火车喜欢靠窗'
    identity = await completed_run(owned, 'declined-fragment', f'请不要记住{denied}。可以记住{allowed}。')
    assert not await propose(owned, identity, 'declined', text='住酒店偏好低枕头', quote=denied)
    assert len(await propose(owned, identity, 'permitted', text=allowed, quote=allowed)) == 1
    entries = (await owned.app.state.memory_store.list_application_memory(owned.a))['items']
    assert [(entry['status'],entry['text']) for entry in entries] == [('candidate',allowed)]


async def test_candidate_replay_confirm_forget_and_reject(owned):
    """Confirmation promotes only the displayed version; old evidence stays suppressed after forgetting."""
    from assistant_api.services.memory_candidates import suppressed_source_ids
    h=owned
    run_id=await completed_run(h,'first-preference')
    receipts = await propose(h,run_id,'one')
    assert receipts[0]['source_run_id'] == run_id
    assert await propose(h,run_id,'two') == []
    page=(await h.client.get('/api/v1/memory',headers=auth(h.token))).json()['items']
    assert len(page)==1 and page[0]['status']=='candidate'
    assert page[0]['source']['local_run_id']==run_id and page[0]['source']['source_quote']==QUOTE
    entry_id=page[0]['entry_id']
    confirmed=await command(h, action='confirm',entry_id=entry_id,expected_version=1)
    assert confirmed.json()['status']=='active'
    stale=await command(h,action='forget',entry_id=entry_id,expected_version=1)
    assert stale.status_code==409
    assert (await command(h,action='forget',entry_id=entry_id,expected_version=2)).json()['status']=='forgotten'
    await propose(h,run_id,'after-forget',text='住宿希望周围安静。')
    new_run=await completed_run(h,'same-preference')
    await propose(h,new_run,'after-forget-new-source')
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(MemoryEntry)) == 1
        assert run_id in await suppressed_source_ids(db,h.a,[run_id])
        assert not await suppressed_source_ids(db,h.b,[run_id])
    from assistant_api.services.memory_candidates import visible_topic_facts
    from assistant_api.core.errors import ConflictError
    async with h.app.state.session_factory() as db:
        # Exact, forgotten preferences must also disappear when a model reused the wording under
        # a different source; unrelated current business facts are still visible.
        facts = [{'source_run_id':'independent','text':QUOTE},
                 {'source_run_id':'independent','text':'第二晚已订房。'}]
        assert await visible_topic_facts(db,h.a,facts) == facts[1:]
    with pytest.raises(ConflictError):
        await h.app.state.memory_store.mutate_application_memory(h.a,{'action':'propose','text':QUOTE,
            '_source':{'proposed_by':'ai','local_run_id':new_run,'source_quote':QUOTE},'key':'late-queued-proposal'})
    assert (await command(h,action='save',text=QUOTE)).json()['status']=='active'
    assert not h.calls


async def test_batch_rollback_permission_and_settings(owned):
    """Creation, revision, source and receipt roll back together; disabled and unsupported sources never write."""
    from assistant_api.services.memory_candidates import apply_extracted_candidates
    from assistant_api.core.errors import AssistantError
    h=owned
    run_id=await completed_run(h,'rollback-preference')
    candidate={'source_run_id':run_id,'source_quote':QUOTE,'text':QUOTE}
    async with h.app.state.session_factory() as db:
        row=await db.get(NexusRun,run_id)
        with pytest.raises(AssistantError):
            await apply_extracted_candidates(db,h.app.state.memory_store,h.b,[candidate],[row],batch_id='foreign')
        await apply_extracted_candidates(db,h.app.state.memory_store,h.a,[candidate],[row],batch_id='rollback')
        await db.rollback()
        assert await db.scalar(select(func.count()).select_from(MemoryEntry))==0
        assert await db.scalar(select(func.count()).select_from(MemoryOperation))==0
    with pytest.raises(AssistantError):
        await propose(h,run_id,quote='助手自己写的内容')
    assert (await command(h,action='settings',enabled=False,expected_version=0)).status_code==200
    await propose(h,run_id)
    assert (await h.client.get('/api/v1/memory',headers=auth(h.token))).json()['items']==[]



async def test_legacy_revisions_index_and_candidate_receipt(owned):
    """Index prior revisions without touching personal settings and keep rejected sources suppressed."""
    from sqlalchemy import delete
    from assistant_api.models.memory import MemoryCandidateEvidence, MemoryScope
    from assistant_api.services.memory_candidates import rebuild_legacy_evidence, suppressed_source_ids
    h=owned
    run_id=await completed_run(h,'receipt')
    receipt,=await propose(h,run_id)
    url='/api/v1/memory/operations/'+receipt['operation_id']
    detail=(await h.client.get(url,headers=auth(h.token))).json()
    assert detail['candidate_review']=={'text':QUOTE,'entry_id':receipt['entry_id'],'version':1}
    assert (await command(h,action='forget',entry_id=receipt['entry_id'],expected_version=1)).json()['status']=='forgotten'
    assert (await h.client.get(url,headers=auth(h.token))).json()['candidate_review'] is None
    # Model the incremental deployment: old revisions are intact and the new lookup table is empty.
    async with h.app.state.session_factory() as db, db.begin():
        await db.execute(delete(MemoryCandidateEvidence))
        original_update = (await db.get(MemoryScope, h.a)).updated_at
    assert await rebuild_legacy_evidence(h.app.state.memory_store) == 1
    assert await rebuild_legacy_evidence(h.app.state.memory_store) == 0
    async with h.app.state.session_factory() as db:
        assert (await db.get(MemoryScope, h.a)).updated_at == original_update
    assert await propose(h,run_id,'replayed-old-batch') == []
    async with h.app.state.session_factory() as db:
        assert run_id in await suppressed_source_ids(db,h.a,[run_id])
        assert await db.scalar(select(func.count()).select_from(MemoryEntry)) == 1



async def test_analysis_exposes_only_frozen_visible_nonsecret_evidence(owned):
    """Unmarked old personal records cannot send credentials; internal objectives never authorize proposals."""
    from assistant_api.services.memory_candidates import relevant_candidates
    from assistant_api.core.errors import AssistantError
    secret_quote = '我之前提供的密码：unit-test-only'
    h = owned
    secret = (await command(h,action='save',text=secret_quote)).json()['entry_id']
    run_id = await completed_run(h,'privacy-verify',text=secret_quote)
    async with h.app.state.session_factory() as db, db.begin():
        run = await db.get(NexusRun,run_id)
        run.context_json = {**run.context_json,'api_flow':{'trigger_source':'chat','memory_sources':[{'entry_id':secret}]}}
        projected = await relevant_candidates(db,h.app.state.memory_store,h.a,[run])
        assert secret_quote not in str(projected)
    with pytest.raises(AssistantError):
        await propose(h,run_id,quote=secret_quote,text=secret_quote)
    async with h.app.state.session_factory() as db, db.begin():
        run = await db.get(NexusRun,run_id)
        run.purpose = 'private-analysis'
    with pytest.raises(AssistantError):
        await propose(h,run_id,quote='我之前',text='天气偏好')


async def test_rejected_preference_hidden_in_real_catalog_and_topic_summary(owned):
    """A rejected quote cannot re-enter the online topic catalogue or its summary, even under another run."""
    from assistant_api.services import conversation_topics as topics
    h = owned
    source = await completed_run(h, 'candidate-setting')
    other = await completed_run(h, 'independent-topic', text='订完房了。')
    receipt, = await propose(h, source)
    async with h.app.state.session_factory() as db, db.begin():
        sources = [await db.get(NexusRun, rid) for rid in (source, other)]
        await topics.apply_topic_updates(db, h.a, [{
            'action':'create', 'topic_title':'这次旅行住宿', 'topic_scope':QUOTE,
            'aliases':[QUOTE, '酒店'], 'source_run_ids':[source, other],
            'facts':[
                {'action':'add','source_run_id':source,'text':'喜欢清静的住宿。'},
                {'action':'add','source_run_id':other,'text':QUOTE},
                {'action':'add','source_run_id':other,'text':'第二晚房间已订。'},
            ],
        }], sources, now=NOW)
        initial, = await topics.topic_catalog(db, h.a, now=NOW)
        assert initial['topic_scope'] == QUOTE
    assert (await command(h,action='forget',entry_id=receipt['entry_id'],expected_version=1)).status_code == 200
    async with h.app.state.session_factory() as db:
        projected, = await topics.topic_catalog(db, h.a, now=NOW)
        # The neutral title is independent of the rejected scope and alias.
        assert projected == {'topic_id':initial['topic_id'],'topic_title':'这次旅行住宿','topic_scope':'','aliases':['酒店']}
        detail = await topics.topic_context(db, h.a, initial['topic_id'], now=NOW)
        assert detail['topic_summary'] == '第二晚房间已订。'
