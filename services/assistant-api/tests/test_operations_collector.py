"""Verify persisted aggregation, distinct alert transitions and summary replay safety."""
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

import httpx
import pytest

from assistant_api.operations_collector import (
    SCHEMA, NexusSummarizer, close_windows, evaluate_alerts, ingest, summarize_next,
)


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose is needed to resolve the release files")
def test_summary_release_is_opt_in_and_forces_the_dedicated_proxy(tmp_path):
    """Resolve the actual Compose merge without a daemon, real credentials or a developer .env file."""
    root = Path(__file__).resolve().parents[1]
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env.update({
        "ASSISTANT_UID": "1000", "ASSISTANT_GID": "1000", "ASSISTANT_RELEASE_IMAGE": "assistant:test",
        "ASSISTANT_SUMMARY_KEY_FILE": str(tmp_path / "summary.key"),
        "ASSISTANT_SUMMARY_NEXUS_URL": "https://old-address.invalid",
    })
    for name in ("CONFIG", "MEMORY_KEY", "DATA", "SPOOL", "OPERATIONS"):
        env[f"ASSISTANT_RELEASE_{name}"] = str(tmp_path / name.lower())
    compose = ["docker", "compose", "--env-file", os.devnull, "-p", "summary-check", "-f", "compose.release.yaml"]
    if subprocess.run(["docker", "compose", "version"], env=env, capture_output=True).returncode:
        pytest.skip("Docker Compose plugin is unavailable")

    def config(*overlay):
        """Read the effective project, including inherited commands, mounts and networks."""
        output = subprocess.check_output([*compose, *overlay, "config", "--format", "json"], cwd=root, env=env)
        return json.loads(output)

    release = config()["services"]
    assert "operations_summary_proxy" not in release
    assert "--ai-key-file" not in release["collector"]["command"]
    combined = config("-f", "compose.summary.yaml")
    services = combined["services"]
    assert services["backend"] == release["backend"]
    collector, proxy = services["collector"], services["operations_summary_proxy"]
    command = collector["command"]
    assert command[command.index("--nexus-url") + 1] == "http://nexus:8000"
    assert command[command.index("--reasoning-effort") + 1] == "low"
    assert "--model=auto" in command and "--provider=" in command and "--max-output-tokens=2400" in command
    assert set(collector["networks"]) == {"operations_summary"} and not collector.get("extra_hosts")
    assert combined["networks"]["operations_summary"]["internal"]
    assert set(proxy["networks"]) == {"operations_summary", "nexus_application"}
    assert "nexus" in proxy["networks"]["operations_summary"]["aliases"]
    network = combined["networks"]["nexus_application"]
    assert network["external"] and network["name"] == "nexuspilot_application"
    assert not proxy.get("ports") and proxy["read_only"] and proxy["healthcheck"]["test"]
    assert "operations_summary_proxy" in collector["depends_on"]
    key_path = command[command.index("--ai-key-file") + 1]
    key_mounts = [(name, mount["target"], mount["read_only"]) for name, service in services.items()
                  for mount in service.get("volumes", []) if mount["source"] == env["ASSISTANT_SUMMARY_KEY_FILE"]]
    assert key_mounts == [("collector", key_path, True)]
    assert len(proxy["volumes"]) == 1
    mount = proxy["volumes"][0]
    assert mount["read_only"] and mount["target"] in proxy["entrypoint"]
    assert Path(mount["source"]) == root / "operations-nexus-proxy.conf"
    assert Path(mount["source"]).is_file()
    env["ASSISTANT_SUMMARY_NEXUS_NETWORK"] = "isolated-nexus"
    assert config("-f", "compose.summary.yaml")["networks"]["nexus_application"]["name"] == "isolated-nexus"


@pytest.mark.parametrize(("provider", "model", "expected"), [
    (None, "auto", "auto"),
    ("openai", "auto", "auto"),
    ("", "default", "default"),
    ("openai", "gpt-6.1-terra", "openai/gpt-6.1-terra"),
])
def test_summary_routes_one_sanitized_window_and_persists_text(tmp_path, monkeypatch, provider, model, expected):
    """Require one Nexus-managed chat per window, even after reopening the local database."""
    owner = "11111111-1111-4111-8111-111111111111"
    key = tmp_path / "test.key"
    key.write_text(f"np_{owner}." + "x" * 36)
    sent = []
    aggregate = {"snapshot_count": 4, "http_status_counts": {"200": 7}, "incident_counts": {}}

    def answer(request):
        """Forbid generic Run creation, tools, client-supplied identities and workspace history."""
        sent.append(request.url.path)
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer " + key.read_text()
        payload = json.loads(request.content)
        assert "x-application-id" not in request.headers
        assert set(payload) == {"model", "messages", "stream", "max_completion_tokens"}
        assert payload["model"] == expected and payload["stream"] is False
        assert payload["max_completion_tokens"] == 700
        instruction, message = payload["messages"]
        assert instruction["role"] == "system" and "不猜原因" in instruction["content"]
        assert message["role"] == "user" and json.loads(message["content"]) == aggregate
        assert owner not in request.content.decode()
        return httpx.Response(200, json={"object": "chat.completion", "model": expected, "choices": [{
            "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "共 7 次请求，均成功。"},
        }]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(answer), **kwargs))
    summarize = NexusSummarizer("http://nexus", key, owner, provider, model)
    db = sqlite3.connect(tmp_path / "operations.sqlite3")
    db.executescript(SCHEMA)
    db.execute("INSERT INTO windows(start,end,aggregate,last_event_id) VALUES (900,1800,?,1)", (json.dumps(aggregate),))
    summarize_next(db, summarize, 1805, seconds=900)
    db.close()
    db = sqlite3.connect(tmp_path / "operations.sqlite3")
    summarize_next(db, summarize, 1810, seconds=900)
    assert db.execute("SELECT ai_state,ai_summary,ai_error FROM windows").fetchone() == ("saved", "共 7 次请求，均成功。", None)
    db.close()
    assert sent == ["/v1/chat/completions"]


@pytest.mark.parametrize(("outcome", "state", "error"), [
    ("timed_out", "unknown", "upstream_transport_unknown"),
    ("timeout", "failed", "upstream_timeout"),
    ("provider_unavailable", "failed", "upstream_model_unavailable"),
    ("permission_denied", "failed", "upstream_auth_failed"),
    ("invalid_json", "failed", "invalid_summary"),
    ("wrong_shape", "failed", "invalid_summary"),
    ("length", "failed", "invalid_summary"),
    ("content_filter", "failed", "invalid_summary"),
    ("tool_calls", "failed", "invalid_summary"),
    ("unsafe", "failed", "invalid_summary"),
])
def test_summary_never_replays_or_keeps_partial_text(tmp_path, monkeypatch, outcome, state, error):
    """Reject uncertain, incomplete or unsafe replies without falling back to an unmanaged Run."""
    key = tmp_path / "test.key"
    key.write_text("np_11111111-1111-4111-8111-111111111111." + "x" * 36)
    paths = []

    def respond(request):
        """Return Nexus's public error format or an unusable chat completion."""
        paths.append(request.url.path)
        assert json.loads(request.content)["max_completion_tokens"] == 2400
        if outcome == "timed_out":
            raise httpx.ReadTimeout("fixture", request=request)
        codes = {"timeout": 504, "provider_unavailable": 503, "permission_denied": 403}
        if outcome in codes:
            return httpx.Response(codes[outcome], json={"error": {"type": outcome, "message": "PRIVATE_FIXTURE"}})
        if outcome == "invalid_json":
            return httpx.Response(200, content=b"not-json")
        if outcome == "wrong_shape":
            return httpx.Response(200, json={"choices": [None]})
        message = {"role": "assistant", "content": "PRIVATE_FIXTURE"}
        if outcome == "tool_calls":
            message["tool_calls"] = [{"type": "function"}]
        if outcome == "unsafe":
            message["content"] = "https://private.example.test"
        reason = outcome if outcome in ("length", "content_filter") else "stop"
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": reason}]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    summarize = NexusSummarizer("http://nexus", key, max_output_tokens=2400)
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.execute("INSERT INTO windows(start,end,aggregate,last_event_id) VALUES (900,1800,'{}',1)")
    summarize_next(db, summarize, 1805, seconds=900)
    summarize_next(db, summarize, 1810, seconds=900)
    assert db.execute("SELECT ai_state,ai_error,ai_summary FROM windows").fetchone() == (state, error, None)
    db.close()
    assert paths == ["/v1/chat/completions"]


@pytest.mark.parametrize(("kind", "expected"), [
    ("rate_limited", "upstream_rate_limited"),
    ("provider_not_configured", "upstream_model_unavailable"),
    ("unrecognized", "upstream_http_failure"),
])
def test_summary_classifies_nexus_503_without_replaying_or_storing_raw_errors(kind, expected):
    """Keep safe error categories on a pool failure without resubmitting a failed window."""
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.execute("INSERT INTO windows(start,end,aggregate,last_event_id) VALUES (900,1800,'{}',1)")
    calls = []
    def reject(payload, window):
        """Simulate the stable public error returned by Nexus for provider or pool failures."""
        calls.append(window)
        httpx.Response(503, request=httpx.Request("POST", "http://nexus/v1/chat/completions"),
                       json={"error": {"type": kind, "message": "PRIVATE_FIXTURE"}}).raise_for_status()

    summarize_next(db, reject, 1805, seconds=900)
    summarize_next(db, reject, 1810, seconds=900)
    assert db.execute("SELECT ai_state,ai_error,ai_summary FROM windows").fetchone() == ("failed", expected, None)
    db.close()
    assert calls == [900]


@pytest.mark.parametrize(("empty", "expected_count"), [(True, 2), (False, 1)])
def test_stateless_empty_content_is_distinct_from_redacted_502(tmp_path, monkeypatch, empty, expected_count):
    """Legacy stateless summaries can retry a blank completion but cannot infer why Nexus returned 502."""
    key = tmp_path / "test.key"
    key.write_text("np_11111111-1111-4111-8111-111111111111." + "x" * 36)
    requests = []

    def complete(request):
        """Send a second usable completion only if the client retries a confirmed blank."""
        requests.append(request.url.path)
        if not empty:
            return httpx.Response(502, json={"error": {"type": "provider_error", "message": "provider error"}})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": " " if len(requests) == 1 else "报告已生成。",
        }}]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(complete), **kwargs))
    summarize = NexusSummarizer("http://nexus", key)
    if empty:
        assert summarize({}, 900) == "报告已生成。"
    else:
        with pytest.raises(httpx.HTTPStatusError):
            summarize({}, 900)
    assert requests == ["/v1/chat/completions"] * expected_count


@pytest.mark.parametrize(("responses", "state", "error"), [
    (["ok"], "saved", None),
    (["no_output", "ok"], "saved", None),
    (["whitespace", "ok"], "saved", None),
    (["empty", "no_output"], "failed", "upstream_empty_summary"),
    (["no_output", "timed_out"], "unknown", "upstream_transport_unknown"),
    (["no_output", "generic"], "failed", "upstream_http_failure"),
    (["different_parse_failure"], "failed", "upstream_http_failure"),
    (["generic"], "failed", "upstream_http_failure"),
    (["wrong_code"], "failed", "upstream_http_failure"),
    (["wrong_status"], "failed", "upstream_model_unavailable"),
    (["session_error"], "failed", "upstream_http_failure"),
    (["turn_error"], "failed", "upstream_http_failure"),
    (["timed_out"], "unknown", "upstream_transport_unknown"),
    (["missing"], "failed", "invalid_summary"),
    (["bad_shape"], "failed", "invalid_summary"),
    (["length"], "failed", "invalid_summary"),
    (["blocked"], "failed", "invalid_summary"),
    (["tools"], "failed", "invalid_summary"),
    (["unsafe"], "failed", "invalid_summary"),
    (["owner_mismatch"], "failed", "invalid_summary"),
    (["replayed"], "failed", "invalid_summary"),
])
def test_low_effort_window_only_retries_explicit_empty_output(tmp_path, monkeypatch, responses, state, error):
    """Verify low-effort, anchored auto requests, exact empty evidence, and durable replay prevention."""
    owner = "11111111-1111-4111-8111-111111111111"
    session = "22222222-2222-4222-8222-222222222222"
    key = tmp_path / "test.key"
    key.write_text(f"np_{owner}." + "x" * 36)
    attempts, turns, sessions = [], [], []
    aggregate = {"snapshot_count": 15, "http_status_counts": {"200": 83}}
    empty_error = {"type": "response_parse_error", "message": "Chat response contains no text or tool output."}

    def respond(request):
        """Distinguish failures before dispatch from explicit model errors after a saved turn."""
        path = request.url.path
        assert request.headers["authorization"] == "Bearer " + key.read_text()
        if path == "/api/v1/auth/me":
            assert request.method == "GET"
            return httpx.Response(200, json={"user_id": owner, "authentication_method": "personal_api_key",
                                             "scopes": ["execute"]})
        assert request.method == "POST"
        payload = json.loads(request.content)
        if path == "/api/v1/sessions":
            sessions.append(payload["idempotency_key"])
            assert payload["user_id"] == owner and "snapshot_count" not in str(payload)
            if responses[0] == "session_error":
                return httpx.Response(502, json={"error": empty_error})
            return httpx.Response(201, json={"user_id": "other" if responses[0] == "owner_mismatch" else owner,
                                             "session_id": session, "status": "active"})
        if path == f"/api/v1/sessions/{session}/turns":
            assert payload["user_id"] == owner and "snapshot_count" not in str(payload)
            assert payload["run_type"] == "operations_summary"
            if responses[0] == "turn_error":
                return httpx.Response(502, json={"error": empty_error})
            turns.append(payload["idempotency_key"])
            number = len(turns)
            run_id = f"33333333-3333-4333-8333-{number:012}"
            return httpx.Response(200 if responses[0] == "replayed" else 201, json={
                "run": {"run_id": run_id, "user_id": owner, "session_id": session, "status": "pending",
                        "run_type": payload["run_type"]},
                "message": {"message_id": f"44444444-4444-4444-8444-{number:012}", "session_id": session,
                            "role": "user", "run_id": run_id, "content_text": payload["content_text"]},
            })
        assert path == "/api/v1/responses"
        assert payload["model"] == "auto" and "provider" not in payload and not payload.get("tools")
        assert payload["reasoning"] == {"enabled": True, "effort": "low"}
        assert payload["max_output_tokens"] == 2400 and payload["append_input_to_context"] is True
        assert payload["run_id"] == f"33333333-3333-4333-8333-{len(turns):012}"
        assert payload["current_user_message_id"] == f"44444444-4444-4444-8444-{len(turns):012}"
        assert payload["run_id"] in payload["idempotency_key"]  # Global across Nexus accounts.
        assert json.loads(payload["input"]) == aggregate and owner not in request.content.decode()
        outcome = responses[len(attempts)]
        attempts.append(payload["idempotency_key"])
        if outcome == "timed_out":
            raise httpx.ReadTimeout("fixture", request=request)
        if outcome in {"no_output", "different_parse_failure", "generic", "wrong_code", "wrong_status"}:
            kind = dict(empty_error)
            if outcome == "different_parse_failure":
                kind["message"] = "Chat response has no terminal finish reason."
            if outcome == "generic":
                kind = {"type": "provider_error", "message": "provider error"}
            if outcome == "wrong_code":
                kind["type"] = "invalid_request"
            if outcome == "wrong_status":
                return httpx.Response(503, json={"error": dict(kind, type="provider_unavailable")})
            return httpx.Response(502, json={"error": kind})
        body = {"status": "completed", "finish_reason": "stop", "tool_calls": [], "output_text": ""}
        if outcome == "ok":
            body["output_text"] = "已采集 15 次。"
        if outcome == "whitespace":
            body["output_text"] = "　\n"
        if outcome == "missing":
            del body["output_text"]
        if outcome == "bad_shape":
            body["output_text"] = {}
        if outcome == "length":
            body["finish_reason"] = "length"
        if outcome == "blocked":
            body["finish_reason"] = "content_filter"
        if outcome == "tools":
            body["tool_calls"] = [{"name": "PRIVATE_FIXTURE"}]
        if outcome == "unsafe":
            body["output_text"] = "https://private.example.test"
        return httpx.Response(200, json=body)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    summarize = NexusSummarizer("http://nexus", key, max_output_tokens=2400, reasoning_effort="low")
    database = tmp_path / "operations.sqlite3"
    db = sqlite3.connect(database)
    db.executescript(SCHEMA)
    db.execute("INSERT INTO windows(start,end,aggregate,last_event_id) VALUES (900,1800,?,1)", (json.dumps(aggregate),))
    summarize_next(db, summarize, 1805, seconds=900)
    db.close()
    db = sqlite3.connect(database)
    summarize_next(db, summarize, 1810, seconds=900)
    assert db.execute("SELECT ai_state,ai_error,ai_summary FROM windows").fetchone() == (
        state, error, "已采集 15 次。" if state == "saved" else None)
    db.close()
    expected = 0 if responses[0] in {"session_error", "turn_error", "owner_mismatch", "replayed"} else len(responses)
    assert len(sessions) == 1
    assert len(attempts) == len(set(attempts)) == expected
    assert len(turns) == len(set(turns)) == (1 if responses[0] == "replayed" else expected)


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
        messages = json.loads(request.content)["messages"]
        facts = json.loads(messages[-1]["content"])
        assert "queues" not in str(facts) and "recent" not in str(facts)
        assert facts["business_issues"] == report["business_issues"]
        assert facts["http_requests"]["failed"] == 0 and facts["database_alert_samples"] == 0
        return httpx.Response(200, json={"choices": [{"finish_reason":"stop","message":{
            "role":"assistant","content":"历史问题无需重复处理。"}}]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    text = NexusSummarizer("http://nexus", key)(report, start)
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
