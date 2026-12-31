"""Verify bounded conversational history and persisted clarification state in isolated SQLite."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from assistant_api.models import NexusRun
from assistant_api.services import matter_plan, operation_intake
from conftest import auth


async def saved_run(h, key, text, *, minutes=5, question=None, receipts=None, user_id=None, matter_id=None, status="succeeded"):
    """Seed a completed historical turn with its actual typed business references."""
    now = datetime.now(UTC) - timedelta(minutes=minutes)
    saved = {"outcome": "needs_clarification", "clarify": question,
             "pending_context": {"choices": ["下午三点"]}} if question else {
                 "outcome": "answer", "answer": "已处理"}
    async with h.app.state.session_factory() as db:
        row = NexusRun(user_id=user_id or h.user_a, purpose=matter_plan.PURPOSE, status=status,
            idempotency_key=key, request_text=text, created_at=now, completed_at=now,
            context_json={"text": text, "unified_intake_result": saved,
                          "api_flow": {"receipts": receipts or [], "matter_id": matter_id}})
        db.add(row)
        await db.commit()
        return row.local_run_id


async def test_short_follow_up_retains_recent_entity_reference(harness):
    """A pronoun-only edit receives two recent turns and the original schedule ID."""
    h = harness
    reference = {"operation_id": "create_schedule", "status": "succeeded",
                 "data": {"schedule_id": "schedule-101", "title": "项目会", "starts_at": "10:00"}}
    previous = await saved_run(h, "prev-schedule", "下周召开项目会", receipts=[reference], minutes=4)
    older = await saved_run(h, "prev-todo", "记得取快递", minutes=9)
    await saved_run(h, "too-old", "午饭吃什么", minutes=35)
    await saved_run(h, "not-mine", "其他账户的会", user_id=h.user_b, minutes=1)
    async with h.app.state.session_factory() as db:
        history = await operation_intake.message_history(db, SimpleNamespace(user_id=h.user_a), "往后推两小时", None)
    assert [entry["source_run_id"] for entry in history] == [older, previous]
    assert history[-1]["references"] == [reference]


async def test_clarification_can_be_recovered_expired_and_dismissed(harness):
    """The history response exposes expiry and cancellation only to the record owner."""
    h = harness
    recent = await saved_run(h, "ask-recent", "周三安排会议", question="请问几点？")
    expired = await saved_run(h, "ask-old", "下次安排会议", minutes=45, question="请问几点？")
    headers = auth(h.token_a)
    response = await h.client.get("/api/v1/matters/intake", headers=headers)
    rows = {row["local_run_id"]: row for row in response.json()}
    assert rows[recent]["status"] == "succeeded"
    assert rows[recent]["reply_state"] == "awaiting_reply"
    assert rows[expired]["reply_state"] == "expired"
    target = f"/api/v1/matters/intake/{recent}/dismiss-reply"
    assert (await h.client.post(target, headers=auth(h.token_b))).status_code == 404
    assert (await h.client.post(target, headers=headers)).status_code == 204
    assert (await h.client.post(target, headers=headers)).status_code == 204
    result = await h.client.get(f"/api/v1/matters/intake/{recent}", headers=headers)
    assert result.json()["reply_state"] == "cancelled"
    assert result.json()["clarify"] == "请问几点？"


async def test_explicit_and_implicit_replies_close_the_saved_parent(harness):
    """Check real Assistant request assembly, terminal storage, and key replay with fixed Nexus results."""
    import json

    h = harness
    headers = auth(h.token_a)
    url = "/api/v1/matters/intake"

    async def submit(text, key, final, **kwargs):
        """Return the Assistant response and the actual payload sent to the isolated Nexus transport."""
        h.fake.final_text = json.dumps(final, ensure_ascii=False)
        response = await h.client.post(url, headers=headers,
            json={"text": text, "idempotency_key": key, **kwargs})
        assert response.status_code == 200, response.text
        sent = next(call for call in reversed(h.fake.calls) if call['path'] == '/api/v1/app/runs')
        return response.json(), json.loads(json.loads(sent['body'])['user_request'])

    first, _ = await submit("周三开会", "real-test-first", {"decision": "ask_user", "question": "周三几点开会？"})
    assert first["reply_state"] == "awaiting_reply"
    parent_id = first["local_run_id"]
    assert first["continuation_run_id"] == parent_id
    assert first["clarification_summary"] == "周三几点开会？"
    expires = datetime.fromisoformat(first["reply_expires_at"])
    assert timedelta(minutes=29, seconds=55) < expires - datetime.now(UTC) <= timedelta(minutes=30)
    end, payload = await submit("下午三点", "real-test-reply", {"decision": "answer", "answer": "收到"},
                                continuation_run_id=parent_id)
    assert end["parent_run_id"] == parent_id and payload["reply_to_run_id"] == parent_id
    response = await h.client.get(f"{url}/{parent_id}", headers=headers)
    assert response.json()["reply_state"] == "resolved"
    replay, _ = await submit("下午三点", "real-test-reply", {"decision": "answer", "answer": "收到"},
                             continuation_run_id=parent_id)
    assert replay["local_run_id"] == end["local_run_id"] and h.fake.run_seq == 2

    older = await saved_run(h, "ask-older", "取资料", question="几点取资料？", minutes=8)
    pending = await saved_run(h, "ask-last", "周五开会", question="周五几点开会？", minutes=2)
    implicit, payload = await submit("中午十二点", "implicit-reply",
        {"decision": "answer", "answer": "收到", "pending_reply_disposition": "answered"})
    assert payload["pending_reply"]["source_run_id"] == pending
    assert implicit["parent_run_id"] == pending
    assert (await h.client.get(f"{url}/{pending}", headers=headers)).json()["reply_state"] == "resolved"
    _, payload = await submit("相对提醒是什么", "new-topic-123",
        {"decision": "answer", "answer": "以事件为基准", "pending_reply_disposition": "new_topic"})
    assert payload["pending_reply"]["source_run_id"] == older
    assert (await h.client.get(f"{url}/{older}", headers=headers)).json()["reply_state"] == "cancelled"

    other = await saved_run(h, "ask-ignore", "取快递", question="几点去取？", minutes=1)
    _, payload = await submit("相对提醒的例子", "ignore-pending-123",
        {"decision": "answer", "answer": "开始前十分钟"}, ignore_pending_reply=True)
    assert "pending_reply" not in payload
    assert other not in {item["source_run_id"] for item in payload["history"]}


async def test_old_unregistered_history_keeps_only_visible_neighbors(harness):
    """Reserve recent records and pick the best older lexical matches, independent of recency."""
    h = harness
    stronger = await saved_run(h, "older-stronger", "项目预算 发布会议", minutes=70)
    middling = await saved_run(h, "older-middling", "项目预算", minutes=55)
    oldest = await saved_run(h, "older-fit", "发布会议", minutes=50)
    await saved_run(h, "newer-weaker", "项目事项", minutes=40)
    await saved_run(h, "irrelevant", "海边散步", minutes=32)
    await saved_run(h, "failed-keywords", "项目预算 发布会议", minutes=4, status="failed")
    await saved_run(h, "running-keywords", "项目预算 发布会议", minutes=2, status="running")
    recent = await saved_run(h, "recent-match", "项目预算 发布会议", minutes=7)
    no_match = await saved_run(h, "recent-plain", "记得取快递", minutes=3)
    async with h.app.state.session_factory() as db:
        result = await operation_intake.message_history(
            db, SimpleNamespace(user_id=h.user_a), "项目预算 发布会议", None)
    assert [item["source_run_id"] for item in result] == [recent, no_match]
    assert not {stronger,middling,oldest} & {item['source_run_id'] for item in result}


async def test_pending_scope_and_explicit_skip_are_owned_and_idempotent(harness):
    """Pick the global or exact-matter candidate and close only the first explicitly skipped reply."""
    import json

    h = harness
    older = await saved_run(h, "global-only", "取文件", question="去哪取？", minutes=6)
    scoped = await saved_run(h, "matter-specific", "开会", question="几点开始？", minutes=2, matter_id="matter-a")
    latest = await saved_run(h, "newest-other", "开会", question="几点开会？", minutes=1, matter_id="matter-b")
    await saved_run(h, "other-account", "问对方", question="几点？", minutes=0, user_id=h.user_b)
    async with h.app.state.session_factory() as db:
        assert (await operation_intake.find_pending_reply(db, h.user_a, None))["source_run_id"] == latest
        assert (await operation_intake.find_pending_reply(db, h.user_a, "matter-a"))["source_run_id"] == scoped
        assert await operation_intake.find_pending_reply(db, h.user_a, "matter-c") is None

    headers = auth(h.token_a)
    h.fake.final_text = '{"decision":"answer","answer":"按日程开始时间计算"}'
    request = {"text": "相对提醒是什么意思？", "idempotency_key": "new-topic-skip-1",
               "ignore_pending_clarification": True}
    for _ in range(2):
        result = await h.client.post("/api/v1/matters/intake", headers=headers, json=request)
        assert result.status_code == 200
        assert result.json()["parent_run_id"] is None
    calls = [call for call in h.fake.calls if call["path"] == "/api/v1/app/runs"]
    assert len(calls) == 1
    context = json.loads(json.loads(calls[0]["body"])["user_request"])
    assert "pending_reply" not in context and "reply_to_run_id" not in context
    rows = (await h.client.get("/api/v1/matters/intake", headers=headers)).json()
    states = {row["local_run_id"]: row["reply_state"] for row in rows}
    assert states[latest] == "cancelled"
    assert states[scoped] == states[older] == "awaiting_reply"


async def test_reply_migration_preserves_old_runs(tmp_path):
    """Upgrade an older SQLite run table and keep the original execution data."""
    import sqlite3

    from scripts.migrate_sqlite import init, upgrade

    path = tmp_path / 'old-runs.sqlite3'
    database = f'sqlite+aiosqlite:///{path}'
    await init(database)
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE nexus_runs DROP COLUMN reply_state')
        db.execute('ALTER TABLE nexus_runs DROP COLUMN reply_expires_at')
        db.execute("DELETE FROM schema_migrations WHERE version='0031_intake_replies'")
        db.execute("""INSERT INTO nexus_runs (local_run_id,user_id,idempotency_key,status,
            last_event_sequence,request_text,created_at,updated_at,completed_at)
            VALUES ('existing-run','old-user','old-request','succeeded',0,'原来的问题',
                    CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
    await upgrade(database)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version FROM schema_migrations WHERE version='0031_intake_replies'").fetchone()
        assert db.execute("""SELECT status, request_text, reply_state, reply_expires_at
            FROM nexus_runs WHERE local_run_id='existing-run'""").fetchone() == ('succeeded', '原来的问题', None, None)


async def test_capture_acknowledges_before_worker_and_reuses_key(harness):
    """Store and deduplicate the submission before any remote work."""
    from sqlalchemy import func, select

    h = harness
    headers = auth(h.token_a)
    url = "/api/v1/matters/intake"
    payload = {"text": "问候记录", "idempotency_key": "browser-capture-1", "entry_mode": "async_capture"}
    for _ in range(2):
        response = await h.client.post(url, headers=headers, json=payload)
        assert response.status_code == 202
        assert response.json()["stage"] == "queued"
        assert response.json()["status"] == "processing"
        assert response.json()["request_id"] == payload["idempotency_key"]
        assert response.json()["record_id"] == response.json()["local_run_id"]
    async with h.app.state.session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(NexusRun).where(
            NexusRun.idempotency_key == 'matter-intake:browser-capture-1')) == 1
    assert h.fake.run_seq == 0


async def test_schedule_definitions_are_ready_in_initial_chat(harness):
    """Make two common operations directly callable while retaining indexed long-tail tools."""
    from assistant_api.services.api_operations import OperationCatalog
    from assistant_api.services.agent_responses import supplied_definitions, definition_matches

    h = harness
    catalog = OperationCatalog(h.app)
    context = operation_intake.model_context(
        {"text": "明天开会", "now": "2035-05-10T00:00:00+00:00", "timezone": "Asia/Shanghai",
         "history": [], "receipts": [], "step": 0, "trigger_source": "chat"}, catalog)
    definitions, schemas, card_schema = supplied_definitions(context, [])
    assert card_schema is None
    assert set(definitions) == {"resolve_operation_definitions", "list_schedules", "create_schedule"}
    assert all(definition_matches(catalog.operations[oid], definitions, schemas)
               for oid in ("list_schedules", "create_schedule"))


async def test_restored_reply_can_be_classified_as_an_independent_topic(harness):
    """A composer-selected parent does not turn an unrelated question into a reply."""
    import json

    h = harness
    parent = await saved_run(h, "restore-then-switch", "明天想开会", question="想几点开会？")
    h.fake.final_text = json.dumps({"decision": "answer", "answer": "相对提醒按日程时间计算。",
                                    "pending_reply_disposition": "new_topic"}, ensure_ascii=False)
    headers = auth(h.token_a)
    url = "/api/v1/matters/intake"
    response = await h.client.post(url, headers=headers, json={
        "text": "相对提醒是什么意思？", "idempotency_key": "restored-new-topic",
        "continuation_run_id": parent,
    })
    assert response.status_code == 200
    assert response.json()["parent_run_id"] is None
    assert (await h.client.get(f"{url}/{parent}", headers=headers)).json()["reply_state"] == "cancelled"
    launch = next(call for call in h.fake.calls if call["path"].endswith("/agent-workflows"))
    assert "pending_reply_disposition" in json.loads(launch["body"])["final_output_schema"]["properties"]


async def test_reply_and_capture_migrations_roll_back_together(tmp_path, monkeypatch):
    """A failed 0032 index must leave both new column groups and their markers unapplied."""
    import sqlite3

    import pytest
    from sqlalchemy.exc import OperationalError

    from scripts import migrate_sqlite

    path = tmp_path / "rollback-intake.db"
    url = f"sqlite+aiosqlite:///{path}"
    await migrate_sqlite.init(url)
    columns = ("reply_state", "reply_expires_at", "intake_stage",
               "capture_lease_expires_at", "capture_dispatch_started_at")
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX ix_nexus_runs_intake_queue")
        for column in columns:
            db.execute(f"ALTER TABLE nexus_runs DROP COLUMN {column}")
        db.executemany("DELETE FROM schema_migrations WHERE version = ?", [
            (migrate_sqlite.INTAKE_REPLY_VERSION,), (migrate_sqlite.CAPTURE_VERSION,)])
    monkeypatch.setattr(migrate_sqlite, "INDEX_MIGRATIONS", (
        (migrate_sqlite.CAPTURE_VERSION, "bad_index", "CREATE INDEX bad_index ON missing_table(missing_column)"),
    ))
    with pytest.raises(OperationalError):
        await migrate_sqlite.upgrade(url)
    with sqlite3.connect(path) as db:
        assert set(columns).isdisjoint(row[1] for row in db.execute("PRAGMA table_info(nexus_runs)"))
        assert not db.execute("SELECT 1 FROM schema_migrations WHERE version IN (?, ?)", (
            migrate_sqlite.INTAKE_REPLY_VERSION, migrate_sqlite.CAPTURE_VERSION)).fetchone()


async def test_model_history_excludes_filler_and_can_expand_owned_long_message(harness):
    """Unrelated prices must not match “多少”; a long trip has one excerpt and an owned original."""
    import json
    from assistant_api.services.api_operations import OperationCatalog

    h = harness
    trip = "春节海边之旅：2月3日 从南站出发。\n" + "上午自由安排。"*180 + "2月6日 从东部机场返程。"
    trip_id = await saved_run(h, "trip-long", trip, minutes=45)
    price_id = await saved_run(h, "price", "请问现在酒店大概多少钱？", minutes=40)
    prior = await saved_run(h, "neutral-prior", "暂时这样", minutes=38)
    latest = await saved_run(h, "latest-neutral", "做过笔记了", minutes=36)
    async with h.app.state.session_factory() as db:
        user = SimpleNamespace(user_id=h.user_a)
        filler_history = await operation_intake.message_history(db, user, "请问现在上下文大概有多少字？", None)
        assert [entry["source_run_id"] for entry in filler_history] == [prior, latest]
        from assistant_api.models.conversation_memory import ConversationMemoryAccount, ConversationMemoryEvent
        db.add(ConversationMemoryAccount(user_id=h.user_a,next_sequence=5))
        for sequence, identity in enumerate([trip_id,price_id,prior,latest], start=1):
            db.add(ConversationMemoryEvent(user_id=h.user_a, local_run_id=identity, memory_event_sequence=sequence,
                completed_at=datetime.now(UTC), outcome='answer',state='pending' if identity==trip_id else 'processed'))
        await db.flush()
        history = await operation_intake.message_history(db, user, "春节海边之旅", None)
    assert [entry["source_run_id"] for entry in history] == [trip_id, prior, latest]
    entry = history[0]
    assert not {"message", "answer"} & entry.keys()
    excerpt = entry["messages"][0]["text"]
    assert entry["message_is_excerpt"] and len(excerpt) < 300 and excerpt.startswith(trip[:150])
    assert all(term in excerpt for term in ("春节海边", "2月3日", "南站", "2月6日", "东部机场"))
    assert entry["messages"][1] == {"origin": "assistant", "text": "已处理"}
    op = OperationCatalog(h.app).operations[entry["read_full_message_with"]]
    url = op.path.replace("{source_run_id}", trip_id)
    assert (await h.client.get(url, headers=auth(h.token_a))).json()["message"] == trip
    assert (await h.client.get(url, headers=auth(h.token_b))).status_code == 404

    from assistant_api.services.api_operations import OperationCall, execute_call

    task_id = await saved_run(h, "read-trip", json.dumps({"history": history}))
    for source_id, expected_status in ((trip_id, 200), (price_id, 404)):
        receipt = await execute_call(h.app, "", op, OperationCall(operation_id=op.operation_id,
                                     path_parameters={"source_run_id": source_id}), "unit-read",
                                     execution_user_id=h.user_a, execution_run_id=task_id)
        assert receipt["http_status"] == expected_status
        if expected_status == 200:
            assert receipt["data"]["message"] == trip

    foreign = await saved_run(h, "foreign-trip", "另一账号的安排", user_id=h.user_b)
    summary_task = await saved_run(h, "read-trip-summary", json.dumps({
        "p0": [{"source_run_id": trip_id}, {"source_run_id": foreign}]}))
    for source_id, status in ((trip_id, 200), (price_id, 404), (foreign, 404)):
        receipt = await execute_call(h.app, "", op, OperationCall(operation_id=op.operation_id,
            path_parameters={"source_run_id": source_id}), "summary-read",
            execution_user_id=h.user_a, execution_run_id=summary_task)
        assert receipt["http_status"] == status


async def test_model_budget_keeps_relative_change_parent_receipts_and_definitions(harness, monkeypatch):
    """A full window evicts whole lower-priority turns without touching protected instructions."""
    import json
    from assistant_api.services import intake_history
    from assistant_api.services.api_operations import OperationCatalog

    h = harness
    receipt = {"receipt_id": "create-step", "operation_id": "create_schedule", "status": "succeeded",
               "business_receipts": [{"receipt_id": "create-step", "record_id": "sch-101",
                                      "label": "日程已保存", "title": "开会", "at": "10:00"}],
               "data": {"schedule_id": "sch-101", "title": "开会", "starts_at": "10:00"}}
    old = await saved_run(h, "lower-priority", "两小时的园艺课", minutes=65)
    meeting = await saved_run(h, "meeting", "明天十点开会", receipts=[receipt])
    async with h.app.state.session_factory() as db:
        ranks = []
        history = await operation_intake.message_history(db, SimpleNamespace(user_id=h.user_a),
                                                        "往后推两小时", None, source_priority=ranks)
    assert ranks == [meeting, old]
    flow = {"text": "往后推两小时", "now": "2035-05-10T00:00:00+00:00", "timezone": "Asia/Shanghai",
            "history": history, "receipts": [], "step": 0, "history_source_priority": ranks}
    ctx = operation_intake.model_context(flow, OperationCatalog(h.app))
    ctx.update(caller_processed=True, api_flow=flow)
    ctx["caller_workflow"] = operation_intake.workflow_configuration(ctx)
    monkeypatch.setattr(intake_history, "TASK_INPUT_CHARACTER_BUDGET", 1)
    sent = json.loads(matter_plan.prepare_input(ctx))
    assert [e["source_run_id"] for e in sent["history"]] == [old, meeting]
    assert sent["history"][-1]["messages"] == [{"origin": "user", "text": "明天十点开会"},
                                               {"origin": "assistant", "text": "已处理"}]
    assert sent["history"][-1]["references"] == [receipt]
    assert sent["current_message"]["text"] == flow["text"] and "text" not in sent
    for key in ("operation_index", "api_operations", "components", "decision_schema"):
        assert sent[key] == ctx[key]
    assert list(sent)[0] == "operation_index" and list(sent)[-1] == "current_message"
    rules = ctx["caller_workflow"]["application_protocol_instructions"]
    assert "先按回执的实际编号读取原记录及当前版本" in rules


def test_history_keeps_receipt_numbers_without_copying_old_tool_definitions_or_private_content():
    """A recalled turn can identify every execution without repeating old definitions or memory text."""
    for operation in ('resolve_operation_definitions', 'mutate_business_memory', 'read_submitted_markdown_section'):
        receipt = {'operation_id': operation, 'step': 0, 'receipt_id': 'saved-call', 'status': 'succeeded'}
        row = SimpleNamespace(local_run_id='prior', context_json={'text': '收到', 'api_flow': {
            'receipts': [{**receipt, 'data': {'text': '不再提供的旧内容'}}]}})
        assert operation_intake.history_entry(row, {'answer': '好的'})['references'] == [receipt]


async def test_latest_and_explicit_full_turn_survive_budget(harness, monkeypatch):
    """Keep both whole messages and entity references even outside the recency cutoff."""
    from assistant_api.services import intake_history
    h = harness
    first = "原始日程" * 120
    last = "新增待办" * 120
    receipt = {"receipt_id": "r-1", "operation_id": "update_todo", "status": "succeeded",
               "data": {"todo_id": "t-1", "matter_id": "m-1", "schedule_id": "s-1"}}
    parent = await saved_run(h, "parent-long", first, minutes=90, receipts=[receipt])
    previous = await saved_run(h, "newest-long", last, minutes=65, receipts=[receipt])
    await saved_run(h, "other-owner", last, minutes=5, user_id=h.user_b)
    async with h.app.state.session_factory() as db:
        ranks = []
        history = await operation_intake.message_history(db, SimpleNamespace(user_id=h.user_a),
                                                        "再看看", parent, source_priority=ranks)
    monkeypatch.setattr(intake_history, "TASK_INPUT_CHARACTER_BUDGET", 1)
    sent = intake_history.model_task_payload({"history": history,"reply_to_run_id": parent,
                                               "api_flow": {"history_source_priority": ranks}})
    assert [(e["source_run_id"], e["messages"][0]["text"]) for e in sent["history"]] == [(parent, first), (previous, last)]
    assert all(e["references"] == [receipt] and e["messages"][1]["text"] == "已处理" for e in sent["history"])


async def test_previous_excerpt_snapshots_remain_readable_but_do_not_enter_new_turns(harness):
    """An old saved snapshot survives; new Agents use the catalog and account-specific history."""
    import json
    h = harness
    prior = await saved_run(h, "retained-snapshot", "旅游安排")
    async with h.app.state.session_factory.begin() as db:
        run = await db.get(NexusRun, prior)
        run.context_json = {**run.context_json, 'p0':[{'source_run_id':'old', 'user_excerpt':'旧版摘录'}]}
    h.fake.final_text = '{"decision":"answer","answer":"收到","cards":[]}'
    for key, token in (("new-window",h.token_a),("other-account",h.token_b)):
        response = await h.client.post('/api/v1/matters/intake',headers=auth(token),
            json={"text":"早上好","idempotency_key":key})
        assert response.status_code == 200
        async with h.app.state.session_factory() as db:
            run = await db.get(NexusRun, response.json()['local_run_id'])
            sent = json.loads(run.request_text)
            assert 'p0' not in sent and '旧版摘录' not in run.request_text
            assert [e['source_run_id'] for e in sent['history']] == ([prior] if token==h.token_a else [])
            assert (await db.get(NexusRun,prior)).context_json['p0'][0]['user_excerpt']=='旧版摘录'


async def test_bound_matter_and_legacy_neighbors_exclude_other_scopes(harness):
    """A bound task sees the two latest visible turns for that matter, even across older snapshots."""
    h = harness
    keys = [await saved_run(h,f"rank-{i}","园艺课",minutes=8+i,matter_id="garden") for i in range(9)]
    await saved_run(h,"unrelated-flower","园艺课",matter_id="office",minutes=3)
    async with h.app.state.session_factory() as db:
        selected = await operation_intake.message_history(db,SimpleNamespace(user_id=h.user_a),
                                                          "园艺课",None,matter_id="garden")
        assert [turn['source_run_id'] for turn in selected] == [keys[1],keys[0]]
