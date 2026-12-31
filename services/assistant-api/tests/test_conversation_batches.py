"""Exercise account ordering and recoverable memory batches on a private SQLite database."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from assistant_api.models import Base, NexusRun, User
from assistant_api.models.conversation_memory import (
    ConversationMemoryAccount,
    ConversationMemoryEvent,
    ConversationMemoryBatch,
)
from assistant_api.services import conversation_batches as batches
from assistant_api.services.memory_repository import MemoryStore

NOW = datetime(2026, 12, 2, 8, tzinfo=UTC)


class MockAnalyzer:
    """Represent distinct remote creation, paid execution and read-only result lookup."""

    limits = None

    def reservation_for(self, payload):
        """Use a fixed price in worker tests that exercise reservation ownership and recovery."""
        return 20_000, 100_000

    def __init__(self):
        """Start independent counters for remote execution and recovery."""
        self.calls = 0
        self.reads = 0
        self.fail = None
        self.responses = {}
        self.payload = None
        self.proposed = None

    async def prepare(self, user_id, request_key, payload):
        """Create an unbilled mock objective with a stable identifier."""
        return "remote:" + request_key

    async def execute(self, user_id, model_execution_id, request_key, payload):
        """Record one paid attempt and make its completed result recoverable."""
        self.calls += 1
        self.payload = payload
        output = {
            "topic_updates": [],
            "candidates": [],
            "outcomes": {
                turn["source_run_id"]: "no_memory" for turn in payload["turns"]
            },
        }
        if self.proposed:
            output.update(self.proposed)
        self.responses[model_execution_id] = {
            "output": output,
            "tokens": 23,
            "cost_micros": 12,
        }
        if self.fail:
            raise batches.AnalysisFailure(self.fail)
        return self.responses[model_execution_id]

    async def recover(self, user_id, model_execution_id, request_key):
        """Read only a result produced by an earlier submitted attempt."""
        self.reads += 1
        return self.responses.get(model_execution_id)


@pytest.fixture
async def environment(tmp_path):
    """Create an isolated SQLite file and independent encryption key per test."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/history.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as db:
        db.add(
            User(
                user_id="owner",
                email="unit@example.test",
                display_name="测试",
                password_verifier="unused",
            )
        )
    key = tmp_path / "private.key"
    key.write_bytes(base64.urlsafe_b64encode(bytes(32)))
    analyzer = MockAnalyzer()
    analyzer.limits = batches.BatchPolicy()
    state = SimpleNamespace(
        session_factory=factory,
        memory_store=MemoryStore(factory, key),
        conversation_memory_executor=analyzer,
    )
    factory.configure(info={"memory_store": state.memory_store})
    yield SimpleNamespace(state=state)
    await engine.dispose()


async def complete(app, index, *, image=False, outcome="answer", text=None):
    """Save an authorized post-launch turn, optionally with the exact words needed for a revision."""
    async with app.state.session_factory.begin() as db:
        row = NexusRun(
            local_run_id=f"run-{index}",
            user_id="owner",
            idempotency_key=f"key-{index}",
            purpose="matter_plan",
            status="succeeded",
            trigger="chat",
            request_text="private wrapper",
            created_at=NOW,
            completed_at=NOW,
            context_json={
                "caller_processed": True,
                "text": "" if image else text or f"测试原话 {index}",
                "api_flow": {
                    "trigger_source": "chat",
                    "analysis_authorization_version": 0,
                    "attachments": [{"kind": "image", "attachment_id": "fixture"}]
                    if image
                    else [],
                },
            },
            result_json={
                "final_text": json.dumps(
                    {"decision": outcome, "answer": "已保存", "cards": []}
                )
            },
        )
        db.add(row)
        await db.flush()
        await batches.register_completed_turn(db, row)
        await batches.register_completed_turn(db, row)
    return row.local_run_id


@pytest.mark.parametrize("duplicate", [False, True])
async def test_previous_trip_is_revised_in_place_or_duplicate_is_rolled_back(environment, duplicate):
    """Run two mock batches and verify both the model input and the committed source/version pairs."""
    from assistant_api.models.conversation_topics import ConversationTopic, TopicSourceRun
    app = environment
    analyzer = app.state.conversation_memory_executor
    first = await complete(app, 1, text="海陵岛行程，取车已定，第二晚住佛山")
    clock = NOW + timedelta(minutes=4)
    analyzer.proposed = {
        "outcomes": {first: "processed"},
        "topic_updates": [{
            "action": "create", "topic_title": "元旦海陵岛行程", "topic_scope": "自驾和酒店",
            "aliases": ["海陵岛之旅"], "source_run_ids": [first],
            "facts": [{"action": "add", "text": text, "source_run_id": first}
                      for text in ("取车已定", "第二晚住佛山")],
        }],
    }
    assert await batches.schedule(app, now=clock) == 1
    assert await batches.process_one(app, "first", clock=lambda: clock)
    async with app.state.session_factory() as db:
        identity = await db.scalar(select(ConversationTopic.topic_id))
    second = await complete(app, 2, text="第二晚改住中山")
    clock += timedelta(minutes=4)
    proposal = {
        "action": "update", "topic_id": identity, "expected_version": 1, "source_run_ids": [second],
        "facts": [{"action": "replace", "previous_text": "第二晚住佛山",
                   "text": "第二晚住中山", "source_run_id": second}],
    }
    if duplicate:
        proposal = {"action": "create", "topic_title": "第二晚住宿",
                    "topic_scope": "自驾和酒店", "source_run_ids": [second]}
    analyzer.proposed = {"outcomes": {second: "processed"}, "topic_updates": [proposal]}
    assert await batches.schedule(app, now=clock) == 1
    applied = await batches.process_one(app, "second", clock=lambda: clock)
    assert applied is not duplicate
    context, = analyzer.payload["topics"]
    assert analyzer.payload["previous_turn"]["topic_id"] == identity == context["topic_id"]
    assert context["summary_version"] == 1 and context["topic_title"] == "元旦海陵岛行程"
    assert context["topic_scope"] == "自驾和酒店" and context["aliases"] == ["海陵岛之旅"]
    assert [fact["text"] for fact in context["summary_facts"]] == ["取车已定", "第二晚住佛山"]
    async with app.state.session_factory() as db:
        topic, = list(await db.scalars(select(ConversationTopic)))
        assert topic.topic_id == identity and topic.summary_version == (1 if duplicate else 2)
        assert topic.summary_facts[0] == {"text": "取车已定", "source_run_id": first}
        assert topic.summary_facts[1] == {"text": "第二晚住佛山" if duplicate else "第二晚住中山",
                                          "source_run_id": first if duplicate else second}
        assert (await db.get(ConversationMemoryAccount, "owner")).memory_processed_through_sequence == topic.summary_version
        assert bool(await db.get(TopicSourceRun, (identity, second))) == (not duplicate)
        if duplicate:
            retry = await db.scalar(select(ConversationMemoryBatch).where(ConversationMemoryBatch.first_sequence == 2))
            assert retry.state == "retry_wait" and retry.error_code == "format"


async def test_pending_quote_is_reserved_and_rejection_survives_dispatch_retry(environment, monkeypatch):
    """An unpaid objective must be rebuilt after rejection, with no stale quotation or new candidate."""
    from assistant_api.models import MemoryEntry, MemoryOperation
    from assistant_api.services.memory_repository import process_pending

    app = environment
    analyzer = app.state.conversation_memory_executor
    store = app.state.memory_store
    facts = "海陵岛酒店三晚1,500元，周五取车。"
    quote = "我坐火车喜欢靠窗"
    first = await complete(app, 1, text=facts + quote)
    clock = NOW + timedelta(minutes=4)
    command = {"action": "propose", "text": "火车选靠窗座位", "key": "deferred",
               "_source": {"local_run_id": first, "source_quote": quote, "proposed_by": "ai"}}
    async with app.state.session_factory.begin() as db:
        db.add(MemoryOperation(user_id="owner", local_run_id=first, key=command["key"], status="ready",
                               request_body=store.encrypt("owner", command)))
    assert await batches.schedule(app, now=clock) == 1
    lease = await batches.claim(app, "background", clock)
    assert await batches.reserve(app, lease, clock) == "prepared"
    async with app.state.session_factory.begin() as db:
        frozen = await db.get(ConversationMemoryBatch, lease.batch_id)
        prepared = store.decrypt("owner", frozen.input_envelope)
        assert facts in prepared["turns"][0]["user_message"] and "靠窗" not in str(prepared)
        assert prepared["related_memories"] == []
        batches.release_lease(frozen)
    assert await process_pending(app) == 1
    prepare = analyzer.prepare

    async def reject_during_preparation(owner, key, payload):
        """Reject between remote preparation and the final local check before actual dispatch."""
        candidate, = payload["related_memories"]
        assert candidate["status"] == "candidate" and candidate["source_run_ids"] == [first]
        await store.mutate_application_memory(owner, {"key": "decline", "action": "forget",
            "entry_id": candidate["entry_id"], "expected_version": candidate["version"]})
        return await prepare(owner, key, payload)

    monkeypatch.setattr(analyzer, "prepare", reject_during_preparation)
    assert not await batches.process_one(app, "before", clock=lambda: clock)
    assert analyzer.calls == 0
    monkeypatch.setattr(analyzer, "prepare", prepare)
    # Even a stale proposal supplied by the mock after refusal must not recreate a candidate.
    analyzer.proposed = {"outcomes": {first: "processed"}, "candidates": [
        {"source_run_id": first, "source_quote": "火车喜欢靠窗", "text": "长途出行选窗边"}]}
    clock += timedelta(minutes=2)
    assert await batches.process_one(app, "retry", clock=lambda: clock)
    assert analyzer.calls == 1 and "靠窗" not in str(analyzer.payload)
    assert facts in analyzer.payload["turns"][0]["user_message"]
    async with app.state.session_factory() as db:
        assert list(await db.scalars(select(MemoryEntry.status))) == ["forgotten"]
        assert (await db.get(ConversationMemoryAccount, "owner")).memory_processed_through_sequence == 1
    await complete(app, 2, text="继续看酒店")
    analyzer.proposed = None
    assert await batches.schedule(app, now=clock) == 1
    assert await batches.process_one(app, "next", clock=lambda: clock)
    assert facts in analyzer.payload["previous_turn"]["user_message"] and "靠窗" not in str(analyzer.payload)


async def test_unique_completion_order_cursor_and_image(environment):
    """Check concurrent per-account ordering, duplicate registration and local image completion."""
    app = environment
    await asyncio.gather(*(complete(app, i) for i in range(4)))
    await complete(app, 5, image=True)
    await complete(app, 6, outcome="invalid")
    async with app.state.session_factory.begin() as db:
        events = list(
            await db.scalars(
                select(ConversationMemoryEvent).order_by(
                    ConversationMemoryEvent.memory_event_sequence
                )
            )
        )
        assert [x.memory_event_sequence for x in events] == [1, 2, 3, 4, 5]
        assert events[-1].state == "no_memory"
        events[0].state = "processed"
        events[1].state = "retry_wait"
        events[2].state = "processed"
        events[3].state = "unassigned"
        await batches.advance_cursor(db, "owner")
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 1
    async with app.state.session_factory.begin() as db:
        (await db.get(ConversationMemoryEvent, ("owner", 2))).state = "excluded"
        await batches.advance_cursor(db, "owner")
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 5


async def test_trigger_freeze_and_recover_saved_model_result(environment, monkeypatch):
    """Check both trigger thresholds and reuse a saved remote result after a local fault."""
    app = environment
    clock = lambda: NOW + timedelta(minutes=3)
    for i in range(4):
        await complete(app, i)
    analyzer = app.state.conversation_memory_executor
    monkeypatch.setattr(app.state, "conversation_memory_executor", None)
    assert not await batches.schedule(app, now=NOW + timedelta(minutes=5))
    monkeypatch.setattr(app.state, "conversation_memory_executor", analyzer)
    assert not await batches.schedule(app, now=NOW + timedelta(seconds=179))
    assert await batches.schedule(app, now=NOW + timedelta(minutes=3))
    await complete(app, 5)
    original = batches.apply_output

    async def fail_commit(*args, **kwargs):
        """Raise before applying the saved output."""
        raise RuntimeError("simulated database commit failure")

    monkeypatch.setattr(batches, "apply_output", fail_commit)
    with pytest.raises(RuntimeError, match="simulated"):
        await batches.process_one(app, "first", clock=clock)
    monkeypatch.setattr(batches, "apply_output", original)
    await batches.process_one(
        app, "restarted", clock=lambda: NOW + timedelta(minutes=5)
    )
    assert app.state.conversation_memory_executor.calls == 1
    async with app.state.session_factory() as db:
        states = list(
            await db.scalars(
                select(ConversationMemoryEvent.state).order_by(
                    ConversationMemoryEvent.memory_event_sequence
                )
            )
        )
        assert states == ["no_memory"] * 4 + ["pending"]


@pytest.mark.parametrize(
    "failure,expected",
    [("auth", "paused_auth"), ("budget", "paused_budget"), ("unknown", "recovering"),
     ("input_limit", "excluded"), ("configuration", "paused_configuration")],
)
async def test_dispatch_failure_does_not_repeat_paid_call(
    environment, failure, expected
):
    """Ensure an unresolved or paused batch survives repeated scheduler ticks."""
    app = environment
    for i in range(5):
        await complete(app, i)
    assert await batches.schedule(app, now=NOW)
    app.state.conversation_memory_executor.fail = failure
    await batches.process_one(app, "one", clock=lambda: NOW)
    async with app.state.session_factory() as db:
        assert (await db.scalar(select(ConversationMemoryBatch))).state == expected
        if failure == "input_limit":
            from assistant_api.models.conversation_memory import ConversationMemoryDailyUsage
            usage = await db.scalar(select(ConversationMemoryDailyUsage))
            assert (usage.calls, usage.tokens, usage.cost_micros) == (0, 0, 0)
    assert not await batches.schedule(app, now=NOW)
    await batches.process_one(app, "two", clock=lambda: NOW + timedelta(minutes=3))
    assert app.state.conversation_memory_executor.calls == 1


async def test_expired_lease_and_max_attempts(environment):
    """Fence a replaced worker and stop repeated malformed output after the specified limit."""
    app = environment
    for i in range(5):
        await complete(app, i)
    await batches.schedule(app, now=NOW)
    first = await batches.claim(app, "one", NOW)
    later = NOW + timedelta(minutes=3)
    second = await batches.claim(app, "two", later)
    assert second.generation == first.generation + 1
    async with app.state.session_factory.begin() as db:
        with pytest.raises(batches.LeaseLost):
            await batches.fenced_batch(db, first, later)
    analyzer = app.state.conversation_memory_executor
    analyzer.fail = "format"
    for i in range(3):
        await batches.process_one(
            app, "resumed", clock=lambda: later + timedelta(minutes=(i + 1) * 5)
        )
    async with app.state.session_factory() as db:
        assert set(await db.scalars(select(ConversationMemoryEvent.state))) == {
            "excluded"
        }
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 5


async def test_partial_local_apply_rolls_back_topic_candidate_source_and_cursor(
    environment, monkeypatch
):
    """Force failure after the topic, preference and source writes; reuse saved output after restart."""
    from assistant_api.models.memory import MemoryCandidateEvidence, MemoryEntry
    from assistant_api.models.conversation_topics import (
        ConversationTopic,
        TopicSourceRun,
    )
    from assistant_api.services import memory_candidates

    app = environment
    for i in range(5):
        await complete(app, i)
    await batches.schedule(app, now=NOW)
    analyzer = app.state.conversation_memory_executor
    analyzer.proposed = {
        "topic_updates": [
            {
                "action": "create",
                "topic_title": "本周旅行安排",
                "topic_scope": "测试旅行",
                "source_run_ids": ["run-0"],
                "facts": [
                    {"action": "add", "text": "测试原话 0", "source_run_id": "run-0"}
                ],
            }
        ],
        "candidates": [
            {
                "source_run_id": "run-0",
                "source_quote": "测试原话 0",
                "text": "测试原话 0",
            }
        ],
        "outcomes": {
            f"run-{i}": "processed" if i == 0 else "no_memory" for i in range(5)
        },
    }
    original = memory_candidates.apply_extracted_candidates

    async def fail_after_writes(db, *args, **kwargs):
        """Inject a write fault only after verifying the actual pending changes."""
        await original(db, *args, **kwargs)
        await db.flush()
        for model in (
            ConversationTopic,
            TopicSourceRun,
            MemoryEntry,
            MemoryCandidateEvidence,
        ):
            assert await db.scalar(select(func.count()).select_from(model)) == 1
        raise RuntimeError("disk failure after source and preference")

    monkeypatch.setattr(
        memory_candidates, "apply_extracted_candidates", fail_after_writes
    )
    with pytest.raises(RuntimeError, match="disk failure"):
        await batches.process_one(app, "worker-one", clock=lambda: NOW)
    async with app.state.session_factory() as db:
        for model in (
            ConversationTopic,
            TopicSourceRun,
            MemoryEntry,
            MemoryCandidateEvidence,
        ):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 0
        assert (await db.scalar(select(ConversationMemoryBatch))).state == "saved"
    monkeypatch.setattr(memory_candidates, "apply_extracted_candidates", original)
    assert await batches.process_one(
        app, "worker-two", clock=lambda: NOW + timedelta(minutes=3)
    )
    assert analyzer.calls == 1
    async with app.state.session_factory() as db:
        for model in (
            ConversationTopic,
            TopicSourceRun,
            MemoryEntry,
            MemoryCandidateEvidence,
        ):
            assert await db.scalar(select(func.count()).select_from(model)) == 1
        assert (await db.scalar(select(MemoryEntry))).status == "candidate"
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 5
        assert (
            await db.get(ConversationMemoryEvent, ("owner", 1))
        ).state == "processed"


async def test_processed_turn_without_any_proposal_retries_before_cursor_moves(environment):
    """A first itinerary marked processed but carrying no facts is an invalid paid result, not a skip."""
    from assistant_api.models.conversation_topics import ConversationTopic
    from assistant_api.models.conversation_memory import ConversationMemoryDailyUsage
    app = environment
    run_id = await complete(app, 1, text="酒店三晚报价1,500元，第一天九点取车。")
    clock = NOW + timedelta(minutes=4)
    analyzer = app.state.conversation_memory_executor
    analyzer.proposed = {"outcomes": {run_id: "processed"}}
    assert await batches.schedule(app, now=clock) == 1
    assert not await batches.process_one(app, "empty", clock=lambda: clock)
    async with app.state.session_factory() as db:
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert (batch.state, batch.error_code) == ("retry_wait", "format")
        assert (await db.get(ConversationMemoryAccount, "owner")).memory_processed_through_sequence == 0
        assert (await db.get(ConversationMemoryDailyUsage, ("owner", NOW.date()))).tokens == 23
    assert not await batches.process_one(app, "early", clock=lambda: clock)
    analyzer.proposed["topic_updates"] = [{
        "action": "create", "topic_title": "自驾安排", "topic_scope": "住宿和取车",
        "source_run_ids": [run_id], "facts": [
            {"action": "add", "text": phrase, "source_run_id": run_id}
            for phrase in ("酒店三晚报价1,500元", "第一天九点取车")],
    }]
    assert await batches.process_one(app, "corrected", clock=lambda: clock + timedelta(minutes=1))
    async with app.state.session_factory() as db:
        topic = await db.scalar(select(ConversationTopic))
        assert "1,500" in topic.topic_summary and "取车" in topic.topic_summary
        assert (await db.get(ConversationMemoryAccount, "owner")).memory_processed_through_sequence == 1
        assert (await db.get(ConversationMemoryDailyUsage, ("owner", NOW.date()))).tokens == 46
        assert analyzer.calls == 2


async def test_short_analysis_fits_default_budget_and_reconciles_usage(environment):
    """The actual admission path must reserve a small batch under a one-million-token route window."""
    from assistant_api.core.config import Settings
    from assistant_api.services.conversation_analysis import configured_analyzer
    from assistant_api.models.conversation_memory import ConversationMemoryDailyUsage
    app = environment
    settings = Settings(
        _env_file=None, environment="test", conversation_analysis_enabled=True,
        conversation_analysis_use_platform_default=True, conversation_analysis_application_id="separate-archive",
        conversation_analysis_application_token="isolated-test-analysis-request",
        conversation_analysis_callback_token="isolated-test-analysis-callback",
        conversation_analysis_model_window_tokens=1048576,
        conversation_analysis_input_micros_per_million=300000,
        conversation_analysis_output_micros_per_million=1200000,
    )
    analyzer = configured_analyzer(settings)
    app.state.conversation_memory_executor = analyzer
    try:
        run_id = await complete(app, 1, text="一条很短的提问")
        clock = NOW + timedelta(minutes=4)
        assert await batches.schedule(app, now=clock) == 1
        lease = await batches.claim(app, "test", clock)
        assert await batches.reserve(app, lease, clock) == "prepared"
        async with app.state.session_factory() as db:
            batch = await db.get(ConversationMemoryBatch, lease.batch_id)
            usage = await db.get(ConversationMemoryDailyUsage, ("owner", NOW.date()))
            assert 2048 < batch.reserved_tokens == usage.tokens < settings.conversation_analysis_daily_tokens
            assert batch.reserved_cost_micros == usage.cost_micros
            assert usage.cost_micros == ((usage.tokens-2048)*300000 + 2048*1200000 + 999999)//1000000
        measured = {"tokens": 2152, "cost_micros": 704, "output": {
            "outcomes": {run_id: "no_memory"}, "topic_updates": [], "candidates": []}}
        await batches.record_output(app, lease, measured, clock)
        await batches.apply_output(app, lease, clock)
        async with app.state.session_factory() as db:
            usage = await db.get(ConversationMemoryDailyUsage, ("owner", NOW.date()))
            assert (usage.calls, usage.tokens, usage.cost_micros) == (1, 2152, 704)
    finally:
        await analyzer.client.aclose()


async def test_reclaimed_unsubmitted_batch_rechecks_cost_without_double_charging(environment):
    """A replacement worker must reprice an unpaid objective, with no charge on a refused reservation."""
    from assistant_api.models.conversation_memory import ConversationMemoryDailyUsage

    app = environment
    await complete(app, 1)
    clock = NOW + timedelta(minutes=4)
    assert await batches.schedule(app, now=clock) == 1
    original = await batches.claim(app, "original", clock)
    assert await batches.reserve(app, original, clock) == "prepared"
    analyzer = app.state.conversation_memory_executor
    analyzer.limits = batches.BatchPolicy(daily_cost_micros=99_999)
    later = clock + timedelta(minutes=3)
    replacement = await batches.claim(app, "replacement", later)
    assert await batches.reserve(app, replacement, later) == "paused_budget"
    async with app.state.session_factory() as db:
        usage = await db.get(ConversationMemoryDailyUsage, ("owner", clock.date()))
        batch = await db.get(ConversationMemoryBatch, original.batch_id)
        assert (usage.calls, usage.tokens, usage.cost_micros) == (0, 0, 0)
        assert batch.budget_date is None and batch.attempts == 0 and not batch.request_key
        assert not batch.input_envelope
    assert analyzer.calls == 0


async def test_daily_budget_and_dedicated_authorization(environment):
    """No credits or an inactive account prevents a call even when pending count stays at five."""
    app = environment
    for i in range(5):
        await complete(app, i)
    analyzer = app.state.conversation_memory_executor
    analyzer.limits = batches.BatchPolicy(daily_tokens=0)
    assert await batches.schedule(app, now=NOW) == 1
    assert not await batches.process_one(app, "worker", clock=lambda: NOW)
    assert not await batches.schedule(app, now=NOW)
    assert not await batches.process_one(
        app, "worker", clock=lambda: NOW + timedelta(hours=1)
    )
    async with app.state.session_factory.begin() as db:
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert (batch.state, batch.attempts) == ("paused_budget", 0)
        user = await db.get(User, "owner")
        user.status = "disabled"
    assert not await batches.process_one(
        app, "worker", clock=lambda: NOW + timedelta(days=2)
    )
    assert analyzer.calls == 0


async def test_migration_keeps_legacy_history_and_does_not_register_old_rows(tmp_path):
    """Upgrade a pre-ledger SQLite file twice, preserving existing user/run data and old response projection."""
    import importlib.util
    from pathlib import Path
    from sqlalchemy import inspect, text
    from assistant_api.services.operation_intake import response_for

    module_spec = importlib.util.spec_from_file_location(
        "isolated_memory_migration",
        Path(__file__).resolve().parents[1] / "scripts" / "migrate_sqlite.py",
    )
    migration = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(migration)
    url = f"sqlite+aiosqlite:///{tmp_path}/preledger.db"
    engine = create_async_engine(url)
    legacy_tables = [
        t
        for t in Base.metadata.sorted_tables
        if not t.name.startswith(
            ("conversation_", "topic_", "assistant_memory_candidate_evidence")
        )
    ]
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=legacy_tables)
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as db:
        db.add(
            User(
                user_id="former",
                email="former@example.test",
                display_name="旧账号",
                password_verifier="fixture",
            )
        )
        db.add(
            NexusRun(
                local_run_id="old-run",
                request_text="legacy wrapping",
                user_id="former",
                purpose="matter_plan",
                trigger="chat",
                status="succeeded",
                idempotency_key="old-key",
                completed_at=NOW,
                context_json={
                    "text": "当时几点出发",
                    "unified_intake_result": {
                        "outcome": "answer",
                        "answer": "当时约定九点出发",
                    },
                },
            )
        )
    await migration.upgrade(url)
    await migration.upgrade(url)
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
        assert set(Base.metadata.tables).issubset(tables)
        assert (
            await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM schema_migrations WHERE version='0039_conversation_memory'"
                )
            )
        ) == 1
    async with factory() as db:
        old = await db.get(NexusRun, "old-run")
        assert old.context_json["text"] == "当时几点出发"
        assert response_for(old)["answer"] == "当时约定九点出发"
        assert (await db.get(User, "former")).display_name == "旧账号"
        assert (
            await db.scalar(select(func.count()).select_from(ConversationMemoryEvent))
            == 0
        )
    await engine.dispose()


async def test_interrupted_result_reads_and_account_reactivation_never_redispatch(
    environment, monkeypatch
):
    """Account suspension pauses recovery without revoking the independent new-conversation preference."""
    from assistant_api.models.conversation_memory import (
        ConversationMemoryDailyUsage as Usage,
    )

    app = environment
    for i in range(5):
        await complete(app, i)
    await batches.schedule(app, now=NOW)
    analyzer = app.state.conversation_memory_executor
    execute = analyzer.execute
    recover = analyzer.recover

    async def suspend_after_remote_completion(*args):
        """Suspend account access after remote execution but before the paid response is stored."""
        response = await execute(*args)
        async with app.state.session_factory.begin() as db:
            (await db.get(User, "owner")).status = "disabled"
        return response

    monkeypatch.setattr(analyzer, "execute", suspend_after_remote_completion)
    assert not await batches.process_one(app, "old", clock=lambda: NOW)
    async with app.state.session_factory() as db:
        batch = await db.scalar(select(ConversationMemoryBatch))
        identity = batch.model_execution_id
        assert identity and batch.state == "submitted" and batch.output_envelope is None
    assert not await batches.process_one(
        app, "suspended", clock=lambda: NOW + timedelta(minutes=2)
    )
    async with app.state.session_factory.begin() as db:
        (await db.get(User, "owner")).status = "active"
    errors = ["unknown", "temporary", "auth"]

    async def failed_read(*args):
        """Raise only while reading the first saved remote run."""
        assert args[1] == identity
        raise batches.AnalysisFailure(errors.pop(0))

    monkeypatch.setattr(analyzer, "recover", failed_read)
    for i in range(3):
        assert not await batches.process_one(
            app, "recovery", clock=lambda: NOW + timedelta(minutes=(i + 1) * 3)
        )
        async with app.state.session_factory() as db:
            batch = await db.scalar(select(ConversationMemoryBatch))
            assert batch.model_execution_id == identity and batch.recovery_only
            assert batch.state == ("paused_auth" if i == 2 else "recovering")
            usage = await db.get(Usage, ("owner", NOW.date()))
            assert (usage.calls, usage.tokens) == (1, batch.reserved_tokens) == (1, 20_000)
    async with app.state.session_factory.begin() as db:
        assert not await batches.resume_authorized_batch(
            db, "other", batch.batch_id, NOW
        )
        assert await batches.resume_authorized_batch(db, "owner", batch.batch_id, NOW)
    monkeypatch.setattr(analyzer, "recover", recover)
    assert await batches.process_one(
        app, "repaired", clock=lambda: NOW + timedelta(minutes=13)
    )
    async with app.state.session_factory() as db:
        usage = await db.get(Usage, ("owner", NOW.date()))
        assert (usage.calls, usage.tokens, usage.cost_micros) == (1, 23, 12)
    assert analyzer.calls == 1


async def test_model_format_failure_is_charged_and_retries_stop(environment):
    """Bound retries of a paid malformed reply, with no reservation refunds or cursor gap."""
    from assistant_api.models.conversation_memory import (
        ConversationMemoryDailyUsage as Usage,
    )

    app = environment
    for i in range(5):
        await complete(app, i)
    await batches.schedule(app, now=NOW)
    analyzer = app.state.conversation_memory_executor
    # The provider measured 23 tokens, and the completed body fails local schema checking.
    analyzer.proposed = {"topic_updates": "invalid-model-array"}
    for i in range(3):
        assert not await batches.process_one(
            app, "worker", clock=lambda: NOW + timedelta(minutes=i * 3)
        )
    assert not await batches.schedule(app, now=NOW + timedelta(days=2))
    assert not await batches.process_one(
        app, "worker", clock=lambda: NOW + timedelta(days=2)
    )
    async with app.state.session_factory() as db:
        usage = await db.get(Usage, ("owner", NOW.date()))
        assert (usage.calls, usage.tokens, usage.cost_micros) == (3, 69, 36)
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert batch.state == "excluded"
        assert (
            await db.get(ConversationMemoryAccount, "owner")
        ).memory_processed_through_sequence == 5


async def test_retry_102_stops_at_101_then_skips_103_and_104_on_restart(environment):
    """Freeze only 102 and finalise 103/104 independently while its known failure backs off."""
    app = environment
    async with app.state.session_factory.begin() as db:
        db.add(
            ConversationMemoryAccount(
                user_id="owner",
                analysis_authorized=True,
                next_sequence=101,
                memory_processed_through_sequence=100,
                last_completed_at=NOW,
            )
        )
    await complete(app, 101, image=True)
    await complete(app, 102)
    assert await batches.schedule(app, now=NOW + timedelta(minutes=3))
    await complete(app, 103, image=True)
    await complete(app, 104, image=True)
    analyzer = app.state.conversation_memory_executor
    analyzer.fail = "format"
    for i in range(3):
        instant = NOW + timedelta(minutes=(3 + i * 4))
        assert not await batches.process_one(
            app, f"restarted-worker-{i}", clock=lambda: instant
        )
        async with app.state.session_factory() as db:
            account = await db.get(ConversationMemoryAccount, "owner")
            assert account.memory_processed_through_sequence == (104 if i == 2 else 101)
            assert (await db.get(ConversationMemoryEvent, ("owner", 102))).state == (
                "excluded" if i == 2 else "retry_wait"
            )
            assert [
                (await db.get(ConversationMemoryEvent, ("owner", j))).state
                for j in (103, 104)
            ] == ["no_memory", "no_memory"]
        assert [t["source_run_id"] for t in analyzer.payload["turns"]] == ["run-102"]
    assert analyzer.calls == 3


async def test_register_during_real_chat_and_capture_result_commit(
    environment, monkeypatch
):
    """Persist mock Nexus terminal bodies through the same code used by connected and disconnected chats."""
    from assistant_api.services import run_service

    app = environment

    class TestClock(datetime):
        """Supply the isolated result-save clock."""

        @classmethod
        def now(cls, tz=None):
            """Use the fixed terminal instant, respecting the caller's timezone."""
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(run_service, "datetime", TestClock)
    expected = ["answer", "needs_clarification", "draft", None, None, None]
    cases = [
        (
            "sync_chat",
            "chat",
            "completed",
            {"decision": "answer", "answer": "定好了。"},
            {},
        ),
        (
            "async_capture",
            "chat",
            "completed",
            {"decision": "ask_user", "question": "想几点出发？"},
            {},
        ),
        (
            "async_capture",
            "chat",
            "completed",
            {"decision": "answer", "answer": "请确认。"},
            {"attachment_draft": {"draft_id": "only-example"}},
        ),
        (
            "sync_chat",
            "follow_up",
            "completed",
            {"decision": "answer", "answer": "内部跟进。"},
            {},
        ),
        (
            "sync_chat",
            "chat",
            "running",
            {"decision": "answer", "answer": "未结束"},
            {},
        ),
        ("sync_chat", "chat", "failed", {"decision": "answer", "answer": "未保存"}, {}),
    ]
    for i, (mode, source, state, body, extra_flow) in enumerate(cases):

        async def result_reader(*_):
            """Return both persisted Nexus identifiers so the correct turn can be registered."""
            return SimpleNamespace(
                run_id=f"remote-{i}",
                workflow_execution_id=f"workflow-{i}",
                status=state,
                final_output={"final_text": json.dumps(body, ensure_ascii=False)},
                error=None,
            )

        remote = SimpleNamespace(get_workflow_result=result_reader)
        async with app.state.session_factory() as db:
            row = NexusRun(
                local_run_id=f"work-{i}",
                nexus_run_id=f"remote-{i}",
                workflow_execution_id=f"workflow-{i}",
                user_id="owner",
                idempotency_key=f"work-{i}",
                purpose="matter_plan",
                status="running",
                trigger="chat",
                request_text="fixture",
                created_at=NOW - timedelta(hours=1),
                context_json={
                    "caller_processed": True,
                    "text": "安排会议。",
                    "api_flow": {
                        "entry_mode": mode,
                        "trigger_source": source,
                        **extra_flow,
                    },
                },
            )
            db.add(row)
            await db.commit()
            for __ in range(2):
                await run_service._persist_result(
                    db,
                    remote,
                    external_user_id="owner",
                    workflow_id=f"workflow-{i}",
                    row=row,
                )
    async with app.state.session_factory() as db:
        outcomes = dict(
            (
                await db.execute(
                    select(
                        ConversationMemoryEvent.local_run_id,
                        ConversationMemoryEvent.outcome,
                    )
                )
            ).all()
        )
        assert [outcomes.get(f"work-{i}") for i in range(len(cases))] == expected
        assert (await db.get(ConversationMemoryAccount, "owner")).next_sequence == 4


async def test_scope_disabled_between_preparation_and_inference(
    environment, monkeypatch
):
    """Drop a prepared but unpaid objective when the user changes their memory setting."""
    from assistant_api.models.memory import MemoryScope
    from assistant_api.models.conversation_memory import (
        ConversationMemoryDailyUsage as Usage,
    )

    app = environment
    for i in range(5):
        await complete(app, i)
    await batches.schedule(app, now=NOW)
    analyzer = app.state.conversation_memory_executor
    original = analyzer.prepare

    async def disable_before_execution(*args):
        """Change preference consent during the no-charge remote preparation."""
        assert args[2]["extract_candidates"]
        async with app.state.session_factory.begin() as db:
            db.add(MemoryScope(user_id="owner", enabled=False, scope_revision=1))
        return await original(*args)

    monkeypatch.setattr(analyzer, "prepare", disable_before_execution)
    assert not await batches.process_one(app, "first", clock=lambda: NOW)
    assert analyzer.calls == 0
    async with app.state.session_factory() as db:
        usage = await db.get(Usage, ("owner", NOW.date()))
        assert (usage.calls, usage.tokens, usage.cost_micros) == (0, 0, 0)
    monkeypatch.setattr(analyzer, "prepare", original)
    assert await batches.process_one(
        app, "second", clock=lambda: NOW + timedelta(minutes=2)
    )
    assert analyzer.calls == 1 and not analyzer.payload["extract_candidates"]


async def test_oversize_batch_stops_before_network_and_refunds_reservations(
    environment, monkeypatch
):
    """A retained oversized turn is excluded after bounded attempts, with no model use."""
    from assistant_api.services.conversation_analysis import ConversationAnalyzer
    from assistant_api.models.conversation_memory import (
        ConversationMemoryDailyUsage as Usage,
    )

    app = environment
    for i in range(5):
        await complete(app, i)
    async with app.state.session_factory.begin() as db:
        row = await db.get(NexusRun, "run-0")
        row.context_json = {**row.context_json, "text": "完整原话" * 26000}
    await batches.schedule(app, now=NOW)
    analyzer = app.state.conversation_memory_executor
    # A real adapter with no client would fail if the size check allowed any outbound call.
    monkeypatch.setattr(analyzer, "prepare", ConversationAnalyzer(None).prepare)
    for i in range(3):
        assert not await batches.process_one(
            app, "worker", clock=lambda: NOW + timedelta(minutes=i * 3)
        )
    assert analyzer.calls == 0
    async with app.state.session_factory() as db:
        batch = await db.scalar(select(ConversationMemoryBatch))
        assert (batch.attempts, batch.state) == (3, "excluded")
        usage = await db.get(Usage, ("owner", NOW.date()))
        assert (usage.calls, usage.tokens, usage.cost_micros) == (0, 0, 0)
