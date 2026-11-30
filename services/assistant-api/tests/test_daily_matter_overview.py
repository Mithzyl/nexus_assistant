"""Verify shared public matter summaries against actual saved child records."""
from conftest import auth


async def test_matter_list_and_detail_share_real_upcoming_action(harness):
    """An absolute reminder supplies the next time even when next_step is empty."""
    h = harness
    headers=auth(h.token_a)
    response=await h.client.post('/api/v1/todos',headers=headers,json={
        'title':'查看价格','idempotency_key':'daily-matter-todo','reminder_at':'2099-12-01T18:00:00+08:00'})
    assert response.status_code==201
    mid=response.json()['matter']['matter_id']
    detail=(await h.client.get('/api/v1/matters/'+mid,headers=headers)).json()
    listing=(await h.client.get('/api/v1/matters',headers=headers)).json()['items']
    overview=next(row for row in listing if row['matter_id']==mid)['upcoming_action']
    assert overview==detail['upcoming_action']
    assert overview['kind']=='reminder' and overview['at'].startswith('2099-12-01T10:00')
    assert detail['schedule_count']==0 and detail['open_todos']==1


async def test_archive_can_finish_open_todos_without_changing_legacy_archive(harness):
    """Only the selected account and current matter version may finish its open todos."""
    h = harness
    headers = auth(h.token_a)

    async def create_todo(label):
        """Create an independent matter and todo through the public write API."""
        reply = await h.client.post('/api/v1/todos', headers=headers, json={
            'title': label, 'idempotency_key': 'archive-example-' + label})
        assert reply.status_code == 201
        return reply.json()['matter']

    selected, legacy = await create_todo('selected'), await create_todo('legacy')
    url = '/api/v1/matters/' + selected['matter_id']
    payload = {'expected_version': selected['version'], 'complete_open_todos': True}
    foreign = await h.client.post(url + '/archive', headers=auth(h.token_b), json=payload)
    assert foreign.status_code == 404
    stale = await h.client.post(url + '/archive', headers=headers, json={**payload, 'expected_version': 999})
    assert stale.status_code == 409
    assert (await h.client.get(url, headers=headers)).json()['open_todos'] == 1
    archived = await h.client.post(url + '/archive', headers=headers, json=payload)
    assert archived.status_code == 200
    detail = (await h.client.get(url, headers=headers)).json()
    assert detail['status'] == 'archived' and detail['open_todos'] == 0
    assert detail['todos'][0]['status'] == 'done' and detail['todos'][0]['completed_at']
    assert (await h.client.post(url + '/archive', headers=headers, json=payload)).status_code == 409
    old = await h.client.post('/api/v1/matters/' + legacy['matter_id'] + '/archive',
                              headers=headers, json={'expected_version': legacy['version']})
    assert old.status_code == 200 and old.json()['open_todos'] == 1


async def test_progress_card_supplies_decision_and_summary_instead_of_operation_log(harness):
    """A main card's latest change and decision are distinct from the technical audit history."""
    from assistant_api.models import DisplayCard, MatterProgress

    h = harness
    headers = auth(h.token_a)
    created = await h.client.post('/api/v1/todos', headers=headers, json={
        'title': '旅行', 'idempotency_key': 'itinerary-next-decision', 'reminder_at': '2099-12-02T09:00:00+08:00'})
    mid = created.json()['matter']['matter_id']
    async with h.app.state.session_factory() as db:
        db.add(DisplayCard(user_id=h.user_a, matter_id=mid, progress_matter_id=mid,
                           source_run_id='isolated', source_mode='follow_up', card_type='long_task_progress',
                           content_json={'payload': {'next_decisions': ['选旅店'], 'watching_items': ['留意车票'],
                                                     'latest_changes': ['已经订好返程车票']}}))
        db.add(MatterProgress(user_id=h.user_a, matter_id=mid, text='修改日程'))
        await db.commit()
    listing = (await h.client.get('/api/v1/matters', headers=headers)).json()['items']
    item = next(item for item in listing if item['matter_id'] == mid)
    assert item['progress_summary'] == '已经订好返程车票'
    assert item['upcoming_action'] == {'kind': 'decision', 'title': '选旅店', 'at': None}
    assert item['latest_progress'] == '修改日程'
