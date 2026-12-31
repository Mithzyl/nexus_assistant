"""Verify persisted aggregation, distinct alert transitions and summary replay safety."""
from datetime import UTC, datetime
import json
import sqlite3

import httpx
import pytest

from assistant_api.operations_collector import (
    SCHEMA, NexusSummarizer, close_windows, evaluate_alerts, ingest, summarize_next,
)


def test_collect_sanitize_alert_recover_and_save_summary(tmp_path):
    """Reopen the log reader without duplicate rows or paid summary attempts."""
    spool=tmp_path/'2026-11-19.jsonl'
    db=sqlite3.connect(tmp_path/'operations.sqlite3')
    db.executescript(SCHEMA)
    t=1795065600

    def write(event,offset,**extra):
        """Append shaped fixture data without handing raw fields to aggregation."""
        obj={'service':'assistant','schema_version':1,'event':event,'timestamp':datetime.fromtimestamp(t+offset,UTC).isoformat(),
             'body':'PRIVATE_FIXTURE',**extra}
        with spool.open('a') as f:
            f.write(json.dumps(obj)+'\n')

    for offset in range(3):
        write('http_request',offset,category='interface_failure',route='/api/v1/todos',method='POST',status_code=500,duration_ms=10,
              request_id='a2ea30b3-a1a7-4ee4-ab93-ce07d94517eb',authorization='PRIVATE_FIXTURE')
    for offset in (4,5):
        write('operations_snapshot',offset,database={'status':'readable'},queues={},
              alerts=[{'category':'queue_stalled','code':'ready_wait_exceeded','queue':'follow_up'}])
    assert ingest(db,tmp_path)==5
    assert ingest(db,tmp_path)==0
    evaluate_alerts(db,t+5,started=t)
    write('operations_snapshot',6,database={'status':'unavailable'},queues=None,
          alerts=[{'category':'database_failure','code':'database_read_failed'}])
    assert ingest(db,tmp_path)==1
    evaluate_alerts(db,t+6,started=t)
    assert {row[0].split(':')[0] for row in db.execute('SELECT key FROM alert_state')}=={
        'interface_failure','database_failure','queue_stalled'}
    close_windows(db,t+20,15)
    calls=[]

    def model(payload,window):
        """Verify the exact sanitized inputs that the production Nexus sender receives."""
        calls.append(window)
        assert set(key.split(':')[0] for key in payload['incident_counts'])=={
            'interface_failure','database_failure','queue_stalled'}
        assert 'request_id' not in str(payload) and 'PRIVATE_FIXTURE' not in str(payload)
        assert payload['latest_snapshot']['queues'] is None
        return '接口返回三次 500；检测到队列等待过久，随后数据库不可读。'

    summarize_next(db,model,t+20,seconds=15)
    summarize_next(db,model,t+20,seconds=15)
    assert len(calls)==1
    assert db.execute('SELECT ai_state,ai_summary FROM windows').fetchone()==('saved',
        '接口返回三次 500；检测到队列等待过久，随后数据库不可读。')
    write('http_request',7,category='interface_ok',route='/api/v1/todos',method='GET',status_code=200,duration_ms=2)
    assert ingest(db,tmp_path)==1
    close_windows(db,t+21,15)
    summarize_next(db,model,t+21,seconds=15)
    state,payload=db.execute('SELECT ai_state,aggregate FROM windows').fetchone()
    assert state=='saved_stale' and json.loads(payload)['http_status_counts']=={'500':3,'200':1}
    assert len(calls)==1
    assert db.execute("SELECT COUNT(*) FROM events WHERE payload LIKE '%PRIVATE_FIXTURE%'").fetchone()[0]==0
    write('operations_snapshot',301,database={'status':'readable'},queues={},alerts=[])
    ingest(db,tmp_path)
    evaluate_alerts(db,t+303,started=t)
    assert db.execute("SELECT count(*) FROM alert_history WHERE transition='recovered'").fetchone()[0]==3
    db.close()


def issue_sample(at, *, open_count=0, recent=()):
    """Build sanitized snapshot input with 22 failures and three closed unknown runs in history."""
    return {
        "timestamp": datetime.fromtimestamp(at, UTC).isoformat(), "schema_version": 1, "service": "assistant",
        "event": "operations_snapshot", "database": {"status": "readable", "required_migration_applied": True},
        "queues": {name: {"counts": {"unknown": 3 + open_count}} for name in
                   ("follow_up", "assistant_agent", "agent_response")},
        "heartbeats": {name: {"status": "online"} for name in ("worker", "scheduler")},
        "alerts": [{"category": "queue_failure", "code": "outcome_unknown"}] if open_count else [],
        "business_issues": {
            "cumulative": {"failed": 22, "unknown": 3 + open_count},
            "actionable": {"failed": 0, "unknown": open_count},
            "recent": list(recent), "local_run_id": "MUST_NOT_LEAVE_SQL",
        },
    }


def test_distinct_issues_keep_history_and_count_last_minute_once(tmp_path):
    """A closing sample covers the gap before the boundary, without leaking the following window."""
    start = 1798552800
    end = start + 900
    store = sqlite3.connect(":memory:")
    store.executescript(SCHEMA)
    spool = tmp_path / "2026-12-29.jsonl"
    samples = [issue_sample(start + 12 + i * 60, open_count=1, recent=[[start, 0, 1, 0, 1]]) for i in range(15)]
    spool.write_text("".join(json.dumps(row)+"\n" for row in samples))
    assert ingest(store, tmp_path) == 15
    evaluate_alerts(store, end - 2, started=start)
    close_windows(store, end + 5, 900)
    assert not store.execute("SELECT 1 FROM windows").fetchone()
    with spool.open("a") as stream:
        stream.write(json.dumps(issue_sample(end+12, open_count=2, recent=[
            [start-1, 1, 0, 0, 0], [start, 0, 1, 0, 1], [end-1, 0, 1, 0, 1], [end, 1, 0, 0, 0]]))+"\n")
    assert ingest(store, tmp_path) == 1
    close_windows(store, end + 15, 900)
    raw = store.execute("SELECT aggregate FROM windows").fetchone()[0]
    assert "MUST_NOT_LEAVE_SQL" not in raw
    report = json.loads(raw)
    assert report["snapshot_count"] == 15
    assert report["business_issues"]["new"] == {"failed": 0, "unknown": 2}
    assert report["business_issues"]["actionable"] == {"failed": 0, "unknown": 2}
    assert report["incident_counts"] == {"queue_failure:outcome_unknown": 1}
    assert store.execute("SELECT COUNT(*) FROM alert_history").fetchone()[0] == 1
    store.close()


def test_summary_distinguishes_historical_counts_from_current_health(monkeypatch, tmp_path):
    """Only send verified facts, without raw per-queue totals, and persist a readable report."""
    from assistant_api.operations_collector import aggregate, normalize_event
    start = 1798552800
    samples = [normalize_event(issue_sample(start + 12 + i * 60))[1] for i in range(15)]
    requests = [{"event": "http_request", "category": "interface_ok", "status_code": 200,
                 "route": "/health"}] * 254
    report = aggregate(requests + samples, duration=900, end=start + 900)
    assert report["business_issues"] == {"cumulative": {"failed": 22, "unknown": 3},
                                          "new": {"failed": 0, "unknown": 0},
                                          "actionable": {"failed": 0, "unknown": 0}}
    assert report["http_requests"] == {"total": 254, "failed": 0, "unclassified": 0}
    assert report["database_alert_samples"] == 0
    key = tmp_path / "test.key"
    key.write_text("np_11111111-1111-4111-8111-111111111111." + "x"*36)

    def reply(request):
        """Inspect the model input while substituting a network-free recommendation."""
        if request.url.path == "/api/v1/runs":
            return httpx.Response(201, json={"run_id": "22222222-2222-4222-8222-222222222222"})
        assert request.url.path == "/api/v1/responses"
        facts = json.loads(json.loads(request.content)["input"])
        assert "queues" not in str(facts) and "recent" not in str(facts)
        assert facts["business_issues"] == report["business_issues"]
        assert facts["http_requests"]["failed"] == 0 and facts["database_alert_samples"] == 0
        return httpx.Response(200, json={"status":"completed", "output_text":"历史问题无需重复处理。"})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    text = NexusSummarizer("http://nexus", key, "11111111-1111-4111-8111-111111111111",
                           "fixture", "summary-test")(report, start)
    assert all(part in text for part in ("254", "失败 0", "累计", "22", "3", "新增 0", "需处理 0", "历史问题无需重复处理"))


def test_incomplete_telemetry_never_invents_success_or_confuses_samples_with_errors():
    """An unreadable database, interrupted 200 or legacy queue count is not evidence of health."""
    from assistant_api.operations_collector import aggregate
    broken = {"event":"operations_snapshot", "database":{"status":"unavailable"}, "queues":None,
              "alerts":[{"category":"database_failure", "code":"database_read_failed"}]}
    sample = {"event":"http_request", "route":"/health", "status_code":200, "category":"interface_failure"}
    report = aggregate([sample, broken, broken], duration=900, end=1800)
    assert report["http_requests"]["failed"] == 1
    assert report["business_issues"] is None
    assert report["database_alert_samples"] == 2
    assert report["incident_counts"]["database_failure:database_read_failed"] == 1
    assert aggregate([], duration=900, end=1800)["database_alert_samples"] is None


def test_outcome_transition_between_polls_and_missing_boundary_observation(tmp_path):
    """A run with a revised outcome is counted once. A stopped monitor cannot imply no new work."""
    from assistant_api.operations_collector import aggregate, normalize_event
    start = 1798552800
    first = issue_sample(start+5, open_count=1, recent=[[start+3, 0, 1, 0, 1]])
    last = issue_sample(start+60, recent=[[start+30, 1, 0, 0, 0]])
    last["business_issues"]["cumulative"]["failed"] += 1
    samples = [normalize_event(event)[1] for event in (first, last)]
    observed = aggregate(samples, duration=900, end=start+900)
    assert observed["business_issues"]["new"] == {"failed": 1, "unknown": 0}
    assert observed["business_issues"]["actionable"] == {"failed": 0, "unknown": 0}
    store = sqlite3.connect(":memory:")
    store.executescript(SCHEMA)
    (tmp_path/"2026-12-29.jsonl").write_text(json.dumps(last)+"\n")
    ingest(store, tmp_path)
    close_windows(store, start+991, 900)
    saved = json.loads(store.execute("SELECT aggregate FROM windows").fetchone()[0])
    assert saved["business_issues"]["new"] is None
    assert saved["business_issues"]["cumulative"]["failed"] == 23
    store.close()


def test_invalid_issue_buckets_do_not_fabricate_zeros_or_retain_identifiers():
    """Malformed input and invalid counters must not become trusted operational metrics."""
    from assistant_api.operations_collector import normalize_event
    for buckets in (None, [[1, -1, 3, 0, 0]], [[1, 0, 4, 0, 0]], [[1, 0, 1, 0, "SECRET"]]):
        sample = issue_sample(1798552800)
        sample["business_issues"]["recent"] = buckets
        event = normalize_event(sample)[1]
        assert event["business_issues"]["recent"] is None
        assert "SECRET" not in json.dumps(event)
    sample["business_issues"]["actionable"]["unknown"] = 4
    assert "business_issues" not in normalize_event(sample)[1]


@pytest.mark.parametrize("closing_state", ["recovered", "ongoing", "unreadable", "first_signal"])
def test_summary_checks_actual_alerts_at_closing_poll(tmp_path, closing_state):
    """Keep in-window incidents, but don't tell operators to investigate an already drained queue."""
    from assistant_api.operations_collector import _summary_facts
    start = 1798558200
    end = start + 900
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    key = "queue_stalled:record_change_unprocessed:follow_up"
    signal = {"category": "queue_stalled", "code": "record_change_unprocessed", "queue": "follow_up"}
    samples = [issue_sample(t) for t in (end - 82, end - 22, end + 38)]
    if closing_state != "first_signal":
        for row in samples[:2]:
            row["alerts"] = [signal]
            row["dispatch"] = {"unprocessed_change_count": 99}
    if closing_state in ("ongoing", "first_signal"):
        samples[-1]["alerts"] = [signal]
    elif closing_state == "unreadable":
        samples[-1].update(queues=None, database={"status":"unavailable"}, heartbeats=None,
                           alerts=[{"category":"database_failure", "code":"database_read_failed"}])
    (tmp_path/"2026-12-29.jsonl").write_text("".join(json.dumps(row)+"\n" for row in samples))
    ingest(db, tmp_path)
    evaluate_alerts(db, end-1, started=start)
    close_windows(db, end+95, 900)
    evaluate_alerts(db, end+95, started=start)
    saved = json.loads(db.execute("SELECT aggregate FROM windows WHERE start=?", (start,)).fetchone()[0])
    current = {r[0] for r in db.execute("SELECT key FROM alert_state")}
    facts = _summary_facts(saved)
    assert facts["snapshot_count"] == 2
    assert set(facts["current_alerts"]) == current
    assert (key in current) == (closing_state in ("ongoing", "unreadable"))
    assert (key in facts["recovered_alerts"]) == (closing_state == "recovered")
    assert key not in facts["other_events"]
    if closing_state != "first_signal":
        assert saved["incident_counts"][key] == 1
        assert saved["latest_snapshot"]["dispatch"]["unprocessed_change_count"] == 99
    if closing_state == "unreadable":
        assert facts["database"]["status"] == "unavailable"
        assert facts["business_issues"]["actionable"] is None
    db.close()


def test_confirmed_stall_after_a_missing_sample_is_not_recovered():
    """A missing database read must not resolve an alarm that the next valid sample still reports."""
    from assistant_api.operations_collector import aggregate, normalize_event, _summary_facts, _summary_report
    start = 1798558200
    key = "queue_stalled:ready_wait_exceeded:commute_check"
    delayed = {"category": "queue_stalled", "code": "ready_wait_exceeded", "queue": "commute_check"}
    events = [issue_sample(start + n) for n in (720, 780, 840, 905)]
    for sample in events:
        sample["alerts"] = [delayed]
    events[2].update(queues=None, database={"status":"unavailable"}, heartbeats=None,
                     alerts=[{"category":"database_failure", "code":"database_read_failed"}])
    snapshots = [normalize_event(row)[1] for row in events]
    summary = aggregate(snapshots[:3], end=start+900, duration=900, closing_snapshot=snapshots[3])
    assert summary["current_alerts"] == [key]
    assert summary["recovered_alerts"] == ["database_failure:database_read_failed"]
    facts = _summary_facts(summary)
    assert facts["business_issues"]["new"] == {"failed":0, "unknown":0}
    text = _summary_report(facts, "请核查通勤检查任务。")
    assert "数据库" in text and "已恢复" in text and "积压" not in text


def test_only_new_runs_after_window_end_do_not_trigger_previous_report():
    """A newly open run in the next period belongs in live alerts, not the previous report."""
    from assistant_api.operations_collector import aggregate, normalize_event
    end = 1798559100
    last = normalize_event(issue_sample(end - 30))[1]
    later = normalize_event(issue_sample(end + 30, open_count=1, recent=[[end,0,1,0,1]]))[1]
    summary = aggregate([last], end=end, duration=900, closing_snapshot=later)
    assert summary["business_issues"]["actionable"] == {"failed":0, "unknown":0}
    assert summary["current_alerts"] == []
    assert later["alerts"] == [{"category": "queue_failure", "code": "outcome_unknown"}]
