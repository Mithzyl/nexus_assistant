"""Collect only Assistant operational JSON, persist windows and optionally store bounded Nexus summaries."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
import json
import logging
import math
from pathlib import Path
import re
import signal
import sqlite3
from threading import Event
from typing import Callable
from urllib.parse import urlsplit

import httpx

from assistant_api.core.observability import HTTP_METHODS, SAFE_CODES
from assistant_api.operations_monitor import (
    BUSINESS_COUNTS, MAX_ISSUE_TIMES, QUEUES, STATUSES, business_issue_alerts,
)

EVENTS = {'http_request','operations_snapshot','background_tick_failure','monitor_process_exit'}
CATEGORIES = {'interface_failure','interface_ok','queue_failure','queue_stalled','database_failure','monitor_failure'}
ALERT_CODES = {
    'ready_wait_exceeded','execution_timeout','outcome_unknown','action_required','due_without_execution','record_change_unprocessed',
    'heartbeat_missing','heartbeat_stale','heartbeat_clock_skew','required_migration_missing','disk_space_low',
    'database_open_failed','database_busy','database_locked','database_invalid','database_corrupt','database_schema_query_failed',
    'database_read_failed','database_file_unavailable','database_url_invalid','database_backend_unsupported',
}
COMPONENTS = {'worker','scheduler','agent_observer',*QUEUES}
MAX_LINE = 65536
ROUTE = re.compile(r'(?:/health|/openapi\.json|/(?:api/v1|internal)/[A-Za-z0-9_./{}-]{1,140}|unmatched)')
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
SPOOL_FILE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl')
SUMMARY_UNSAFE = re.compile(r'(?i)https?://|\b(?:bearer\s+|sk-|np_|pas_)\S+|[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}')
SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (file TEXT PRIMARY KEY,inode INTEGER NOT NULL,offset INTEGER NOT NULL,dropping INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL NOT NULL,event TEXT NOT NULL,payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_operations_event_ts ON events(ts);
CREATE TABLE IF NOT EXISTS windows (start INTEGER PRIMARY KEY,end INTEGER NOT NULL,aggregate TEXT NOT NULL,
  last_event_id INTEGER NOT NULL,ai_state TEXT NOT NULL DEFAULT 'not_requested',ai_summary TEXT,ai_error TEXT);
CREATE TABLE IF NOT EXISTS alert_state (key TEXT PRIMARY KEY,opened REAL NOT NULL);
CREATE TABLE IF NOT EXISTS alert_history (ts REAL NOT NULL,key TEXT NOT NULL,transition TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collector_state (key TEXT PRIMARY KEY,value REAL NOT NULL);
"""


def _encode(record):
    """Serialize trusted structured content without column-dependent formatting."""
    return json.dumps(record,ensure_ascii=False,separators=(',',':'),allow_nan=False)


def _dict(value):
    """Treat malformed object fields as absent instead of passing arbitrary input through."""
    return value if isinstance(value,dict) else {}


def _number(value):
    """Accept bounded finite numbers; never coerce identifiers or user strings."""
    if type(value) is int:
        return value if 0<=value<=10**15 else None
    return value if type(value) is float and math.isfinite(value) and 0<=value<=10**15 else None


def _counts(value, keys):
    """Copy only the named numeric fields."""
    return {key:n for key in sorted(keys) if (n:=_number(_dict(value).get(key))) is not None}


def _issue_counts(raw):
    """Accept only anonymous counts. An invalid histogram cannot prove there were zero new issues."""
    fields = ("failed", "unknown")
    counts = {scope: _counts(_dict(raw).get(scope), fields) for scope in ("cumulative", "actionable")}
    for key in fields:
        total = counts["cumulative"].get(key)
        active = counts["actionable"].get(key)
        if type(total) is not int or type(active) is not int or active > total:
            return None
    recent = raw.get("recent")
    counts["recent"] = None
    if not isinstance(recent, list) or len(recent) > MAX_ISSUE_TIMES:
        return counts
    seen = set()
    for bucket in recent:
        if (not isinstance(bucket, list) or len(bucket) != 5
                or any(type(n) is not int or _number(n) is None for n in bucket)
                or bucket[0] in seen or bucket[3] > bucket[1] or bucket[4] > bucket[2]):
            return counts
        seen.add(bucket[0])
    for index, kind in enumerate(fields, start=1):
        if (sum(row[index] for row in recent) > counts["cumulative"][kind]
                or sum(row[index+2] for row in recent) > counts["actionable"][kind]):
            return counts
    counts["recent"] = recent
    return counts


def normalize_event(raw):
    """Rebuild the stored event using an explicit field list; never forward arbitrary strings."""
    if not isinstance(raw,dict) or raw.get('schema_version')!=1 or raw.get('service')!='assistant':
        return None
    event = raw.get('event')
    if not isinstance(event,str) or event not in EVENTS:
        return None
    try:
        stamp=datetime.fromisoformat(raw['timestamp'])
        if stamp.tzinfo is None or not 2020<=stamp.year<=2100:
            return None
    except (TypeError,ValueError,KeyError):
        return None
    clean={'event':event,'timestamp':stamp.astimezone(UTC).isoformat()}
    category=raw.get('category')
    if isinstance(category,str) and category in CATEGORIES:
        clean['category']=category
    if event=='http_request':
        route, method, identity, code = (raw.get(name) for name in ('route','method','request_id','error_code'))
        clean.update(_counts(raw,('status_code','duration_ms')))
        clean['route']=route if isinstance(route,str) and ROUTE.fullmatch(route) else 'unmatched'
        clean['method']=method if isinstance(method,str) and method in HTTP_METHODS else 'OTHER'
        if isinstance(identity,str) and UUID.fullmatch(identity):
            clean['request_id']=identity
        if isinstance(code,str) and code in SAFE_CODES|{'response_interrupted','other_application_error'}:
            clean['error_code']=code
    elif event=='operations_snapshot':
        clean['database']=_counts(raw.get('database'),('disk_free_bytes','size_bytes'))
        database=_dict(raw.get('database'))
        if database.get('status') in ('readable','unavailable'):
            clean['database']['status']=database['status']
        if type(database.get('required_migration_applied')) is bool:
            clean['database']['required_migration_applied']=database['required_migration_applied']
        clean['business_counts']=None if raw.get('business_counts') is None else _counts(raw['business_counts'],BUSINESS_COUNTS)
        clean['dispatch']=_counts(raw.get('dispatch'),('due_without_execution_count','oldest_due_age_seconds',
            'unprocessed_change_count','oldest_unprocessed_change_age_seconds'))
        clean['queues']=None if raw.get('queues') is None else {}
        for name,value in _dict(raw.get('queues')).items():
            if name not in QUEUES or not isinstance(value,dict):
                continue
            q=_counts(value,('oldest_ready_age_seconds','stalled_in_progress_count','failed_last_24h','scheduled_retry_count'))
            q['counts']=_counts(value.get('counts'),(*STATUSES,'other'))
            clean['queues'][name]=q
        clean['heartbeats']={}
        for name,value in _dict(raw.get('heartbeats')).items():
            if name in ('worker','scheduler') and _dict(value).get('status') in ('online','stale','missing','clock_skew'):
                clean['heartbeats'][name]={'status':value['status'],**_counts(value,('age_seconds',))}
        clean['alerts']=[]
        issues = _issue_counts(raw.get("business_issues")) if clean["queues"] is not None else None
        if issues is not None:
            clean["business_issues"] = issues
            clean["alerts"].extend(business_issue_alerts(issues))
        for alert in raw['alerts'][:32] if isinstance(raw.get('alerts'),list) else ():
            a=_dict(alert)
            if issues is not None and a.get("category") == "queue_failure":
                continue
            if a.get('category') not in ('queue_failure','queue_stalled','database_failure') or a.get('code') not in tuple(ALERT_CODES):
                continue
            clean['alerts'].append({k:a[k] for k in ('category','code','queue','component') if k in a and isinstance(a[k],str)
                                    and (k not in ('queue','component') or a[k] in COMPONENTS)})
    elif raw.get('component') in tuple(COMPONENTS):
        clean['component']=raw['component']
    return stamp.timestamp(),clean


def ingest(db, spool: Path, *, limit=2500):
    """Checkpoint per file in the same transaction as captured records; ignore an unfinished last line."""
    remaining=limit
    accepted=0
    for source in sorted(spool.iterdir()):
        if remaining<=0:
            break
        if not SPOOL_FILE.fullmatch(source.name) or source.is_symlink() or not source.is_file():
            continue
        try:
            with source.open('rb') as file, db:
                inode=source.stat().st_ino
                saved=db.execute('SELECT inode,offset,dropping FROM cursors WHERE file=?',(source.name,)).fetchone()
                offset,dropping=saved[1:] if saved and saved[0]==inode and saved[1]<=source.stat().st_size else (0,0)
                file.seek(offset)
                while remaining:
                    line=file.readline(MAX_LINE+1)
                    if not line:
                        break
                    if len(line)>MAX_LINE:
                        dropping=int(not line.endswith(b'\n'))
                    elif not line.endswith(b'\n'):
                        break
                    elif dropping:
                        dropping=0
                    else:
                        try:
                            value=normalize_event(json.loads(line))
                        except (ValueError,RecursionError,TypeError):
                            value=None
                        if value:
                            stamp,item=value
                            db.execute('INSERT INTO events(ts,event,payload) VALUES (?,?,?)',(stamp,item['event'],_encode(item)))
                            accepted+=1
                    offset=file.tell()
                    remaining-=1
                db.execute('INSERT OR REPLACE INTO cursors VALUES (?,?,?,?)',(source.name,inode,offset,dropping))
        except FileNotFoundError:
            continue
    return accepted


def _window_issues(latest, closing, start, end):
    """Use a single grouped read, excluding runs first reported on or after the end boundary."""
    if latest is None:
        return None
    # Never add multiple polls: one run may be 'unknown' in one and 'failed' in the next.
    sample = closing if closing is not None and closing["recent"] is not None else latest
    counts = {scope: sample[scope].copy() for scope in ("cumulative", "actionable")}
    counts["new"] = None
    if sample["recent"] is None or (closing is not None and closing["recent"] is None):
        return counts
    counts["new"] = {"failed": 0, "unknown": 0}
    for stamp, failed, unknown, pending_failed, pending_unknown in sample["recent"]:
        if stamp >= end:
            counts["cumulative"]["failed"] -= failed
            counts["cumulative"]["unknown"] -= unknown
            counts["actionable"]["failed"] -= pending_failed
            counts["actionable"]["unknown"] -= pending_unknown
        elif stamp >= start:
            counts["new"]["failed"] += failed
            counts["new"]["unknown"] += unknown
    return counts


def aggregate(events, *, duration, end, closing_snapshot=None):
    """Distinguish HTTP failures, changes in alerts, and business runs across repeated snapshots."""
    statuses, routes, incidents = Counter(), Counter(), Counter()
    requests = {"total": 0, "failed": 0, "unclassified": 0}
    latest_issues = None
    previous_alerts = set()
    current_alerts = set()
    observed_alerts = set()
    database_alert_samples = 0
    database_samples = 0
    durations=defaultdict(list)
    latest={}
    snapshots=0
    for event in events:
        if event['event']=='http_request':
            code=event.get('status_code')
            requests["total"] += 1
            if code is not None:
                statuses[str(code)]+=1
                routes[event['route']]+=1
                if 'duration_ms' in event:
                    durations[event['route']].append(event['duration_ms'])
            if event.get('category')=='interface_failure' or (code is not None and code >= 400):
                requests["failed"] += 1
                incidents['interface_failure:'+str(code)]+=1
            elif code is None or event.get("category") != "interface_ok":
                requests["unclassified"] += 1
        elif event['event']=='operations_snapshot':
            snapshots+=1
            latest={key:event.get(key) for key in ('queues','database','heartbeats','business_counts','dispatch')}
            # A transient read failure does not erase an earlier grouped sample. A
            # valid closing read is still required to settle the last minute.
            if event.get("business_issues") is not None:
                latest_issues = event["business_issues"]
            signals = _alert_signals(event)
            incidents.update(signals - previous_alerts)
            current_alerts = _confirmed_alerts(event, previous_alerts, current_alerts)
            observed_alerts.update(current_alerts)
            previous_alerts = signals
            if _dict(event.get("database")).get("status") in ("readable", "unavailable"):
                database_samples += 1
                if (event["database"]["status"] == "unavailable"
                        or event["database"].get("required_migration_applied") is False
                        or any(s.startswith("database_failure:") for s in signals)):
                    database_alert_samples += 1
        else:
            incidents[event.get('category',event['event'])]+=1
    # A post-boundary poll updates the assessment, never the number of requests or samples
    # in the reporting interval. Preserve the last in-window observation for diagnosis.
    closing_issues = None
    if closing_snapshot is not None:
        closing_issues = closing_snapshot.get("business_issues")
        current_alerts = _confirmed_alerts(closing_snapshot, previous_alerts, current_alerts)
    issues = _window_issues(latest_issues, closing_issues, end-duration, end)
    if issues is not None and closing_issues is not None and issues["new"] is not None:
        # Late sampling can see the next window's first failures. Limit only the
        # saved report to its own runs; the live alert evaluator sees all of them.
        current_alerts = {key for key in current_alerts if not key.startswith("queue_failure:")}
        current_alerts.update(_alert_signals({"alerts": business_issue_alerts(issues)}))
    recovered = {key for key in observed_alerts - current_alerts
                 if key.startswith(("queue_stalled:", "database_failure:"))}
    return {'window_end_utc':datetime.fromtimestamp(end,UTC).isoformat(),'window_seconds':duration,
            'business_issues':issues,
            'http_requests':requests, 'database_alert_samples':database_alert_samples if database_samples else None,
            'database_samples':database_samples, 'current_alerts':sorted(current_alerts),
            'recovered_alerts':sorted(recovered), 'current_health':_health_facts(closing_snapshot or latest),
            'http_status_counts':dict(statuses),'route_summary':[
                {'route':route,'requests':count,'p95_ms':round(sorted(durations[route])[math.ceil(.95*len(durations[route]))-1],2)
                 if durations[route] else None} for route,count in routes.most_common(16)],
            'snapshot_count':snapshots,'latest_snapshot':latest,'incident_counts':dict(incidents)}


def _alert_signals(snapshot):
    """Identify conditions by type, code and affected queue or component, never by user."""
    return {':'.join((a['category'], a['code'], a.get('queue', a.get('component', '')))).rstrip(':')
            for a in snapshot.get('alerts', [])}


def _confirmed_alerts(snapshot, previous_signals, active):
    """Apply the same two-poll stall rule to saved alerts and summaries, even during database outages."""
    signals = _alert_signals(snapshot)
    confirmed = {key for key in signals
                 if not key.startswith("queue_stalled:") or key in previous_signals or key in active}
    if snapshot.get("queues") is None:
        confirmed.update(key for key in active if key.startswith("queue_"))
    return confirmed


def _health_facts(snapshot):
    """Separate operational state at assessment from the last sample inside the window."""
    queues = snapshot.get("queues")
    return {
        "database": snapshot.get("database"),
        "heartbeats": snapshot.get("heartbeats"),
        "stall_counts": None if queues is None else {
            name: queue["stalled_in_progress_count"]
            for name, queue in queues.items() if queue.get("stalled_in_progress_count")
        },
    }


def close_windows(db, now, seconds):
    """Include late events in aggregates and mark saved prose stale without another model call."""
    cutoff=math.floor((now-3)/seconds)*seconds
    windows=db.execute("""
        WITH batches AS (
            SELECT CAST(ts/? AS INTEGER)*? AS start, MAX(id) AS last_event_id
            FROM events WHERE ts<? GROUP BY start
        )
        SELECT batches.start,batches.last_event_id FROM batches
        LEFT JOIN windows USING(start)
        WHERE batches.last_event_id>COALESCE(windows.last_event_id,0)
        ORDER BY batches.start LIMIT 32
    """,(seconds,seconds,cutoff)).fetchall()
    with db:
        for start,last_event_id in windows:
            end = start + seconds
            closing = db.execute("""SELECT payload FROM events WHERE event='operations_snapshot'
                AND ts>=? AND ts<? ORDER BY ts,id LIMIT 1""",(end,end+90)).fetchone()
            closing_snapshot = json.loads(closing[0]) if closing else None
            items=(json.loads(row[0]) for row in db.execute('SELECT payload FROM events WHERE ts>=? AND ts<? ORDER BY ts,id',(start,start+seconds)))
            summary=aggregate(items,duration=seconds,end=end,closing_snapshot=closing_snapshot)
            if summary["business_issues"] is not None and not _dict(closing_snapshot).get("business_issues"):
                # Give the normal one-minute sampler a chance to cover the last seconds.
                if not closing_snapshot and now < end + min(90, seconds):
                    continue
                summary["business_issues"]["new"] = None
                summary["business_issues"]["actionable"] = None
                if not closing_snapshot:
                    summary["current_alerts"] = None
                    summary["recovered_alerts"] = None
                    summary["current_health"] = _health_facts({})
            db.execute("""
                INSERT INTO windows(start,end,aggregate,last_event_id) VALUES (?,?,?,?)
                ON CONFLICT(start) DO UPDATE SET aggregate=excluded.aggregate,last_event_id=excluded.last_event_id,
                    ai_state=CASE WHEN windows.ai_state='saved' THEN 'saved_stale' ELSE windows.ai_state END
            """,(start,start+seconds,_encode(summary),last_event_id))


def evaluate_alerts(db, now, *, started):
    """Persist opening and recovery transitions, deduplicated within this deployment."""
    current=set()
    recent=db.execute("SELECT payload FROM events WHERE event='http_request' AND ts>? AND ts<=?",(now-300,now))
    errors=Counter()
    for payload, in recent:
        event=json.loads(payload)
        code=event.get('status_code')
        if code is not None and 500<=code<=599:
            errors[event['route']]+=1
    current.update('interface_failure:http_5xx:'+route for route,count in errors.items() if count>=3)
    recent=db.execute("SELECT ts,payload FROM events WHERE event='operations_snapshot' AND ts<=? ORDER BY ts DESC,id DESC LIMIT 2",(now,)).fetchall()
    active={row[0] for row in db.execute('SELECT key FROM alert_state')}
    if now-(recent[0][0] if recent else started)>=180:
        current.add('monitor_failure:snapshot_missing')
        current.update(key for key in active if key.startswith(('queue_','database_')))
    elif recent:
        previous = _alert_signals(json.loads(recent[1][1])) if len(recent) > 1 else set()
        current.update(_confirmed_alerts(json.loads(recent[0][1]), previous, active))
    with db:
        for key in sorted(current-active):
            db.execute('INSERT INTO alert_state VALUES (?,?)',(key,now))
            db.execute("INSERT INTO alert_history VALUES (?,?, 'opened')",(now,key))
        for key in sorted(active-current):
            db.execute('DELETE FROM alert_state WHERE key=?',(key,))
            db.execute("INSERT INTO alert_history VALUES (?,?, 'recovered')",(now,key))



def _summary_text(text):
    """Save bounded prose as untrusted commentary, never a tool output or credential."""
    if (not isinstance(text,str) or not 1<=len(text.strip())<=2500 or SUMMARY_UNSAFE.search(text)
            or any(ord(ch)<32 and ch not in '\n\t' for ch in text)):
        raise ValueError('invalid_model_summary')
    return text.strip()


def _summary_facts(summary):
    """Send explicit window metrics, excluding overlapping raw queue counts and timestamp buckets."""
    if "http_requests" not in summary:
        return summary  # A previously saved window may use the older aggregate format.
    facts = {key: summary[key] for key in (
        "window_end_utc", "window_seconds", "http_requests", "http_status_counts",
        "snapshot_count", "database_samples", "database_alert_samples", "business_issues",
        "current_alerts",
    )}
    facts.update(summary.get("current_health") or _health_facts(summary["latest_snapshot"]))
    facts["recovered_alerts"] = summary.get("recovered_alerts")
    facts["other_events"] = {key: count for key, count in summary["incident_counts"].items()
                             if not key.startswith(("queue_", "interface_failure:", "database_failure:"))}
    return facts


def _summary_report(facts, analysis):
    """Keep verified numbers separate from the model's assessment and never turn missing data into zero."""
    if "http_requests" not in facts:
        return analysis
    http = facts["http_requests"]
    lines = [f"接口请求 {http['total']} 次，失败 {http['failed']} 次"
             + (f"，结果不明 {http['unclassified']} 次" if http["unclassified"] else "") + "。"]
    if facts["database_alert_samples"] is None:
        lines.append("缺少数据库采样。")
    elif facts["database_alert_samples"]:
        lines.append(f"数据库有 {facts['database_alert_samples']} 份异常采样。")
    elif facts["database_samples"] == facts["snapshot_count"]:
        lines.append("本期数据库采样正常。")
    else:
        lines.append("数据库采样不全。")
    if all(_dict(_dict(facts["heartbeats"]).get(name)).get("status") == "online"
           for name in ("scheduler", "worker")):
        lines.append("调度器和工作进程在线。")
    issues = facts["business_issues"]
    if issues is None:
        lines.append("缺少按运行去重的业务统计。")
    else:
        total, new, active = issues["cumulative"], issues["new"], issues["actionable"]
        lines.append(f"业务异常累计 {sum(total.values())} 次（失败 {total['failed']} 次，结果未知 {total['unknown']} 次），")
        for label, count in (("本期新增", new), ("当前需处理", active)):
            if count is None:
                lines.append(f"{label}无法确定")
            else:
                lines.append(f"{label} {sum(count.values())} 次")
                if any(count.values()):
                    lines.append(f"（失败 {count['failed']} 次，结果未知 {count['unknown']} 次）")
            lines.append("，" if label == "本期新增" else "。")
    recovered = facts["recovered_alerts"] or ()
    if any(key.startswith("database_failure:") for key in recovered):
        lines.append("本期数据库告警在汇总时已恢复。" if not any(
            key.startswith("database_failure:") for key in (facts["current_alerts"] or ())
        ) else "本期部分数据库告警已解除。")
    delays = [key for key in recovered if key.startswith("queue_stalled:")]
    if delays:
        if delays == ["queue_stalled:record_change_unprocessed:follow_up"]:
            lines.append("本期跟进队列曾积压，汇总时已恢复。")
        else:
            lines.append(f"本期有 {len(delays)} 项后台任务告警在汇总时已恢复。")
    return _summary_text("".join(lines) + "\n" + analysis)


class EmptySummary(ValueError):
    """Only a confirmed absence of usable text with no other output permits one new model request."""


def _completion_text(message, field):
    """Treat explicitly empty text differently from a missing field, malformed type or unsafe prose."""
    if field in message:
        text = message[field]
        if text is None or (isinstance(text, str) and not text.strip()):
            raise EmptySummary("upstream_empty_summary")
        return _summary_text(text)
    raise ValueError("invalid_nexus_response")


def _nexus_id(body, field):
    """Validate each server-issued identifier before using it in an endpoint or associating a turn."""
    identifier = body.get(field)
    if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
        raise ValueError("invalid_nexus_identity")
    return identifier


class NexusSummarizer:
    """Submit aggregate-only summaries using the dedicated personal key and a Nexus-owned run."""

    instruction = (
        "只分析本次最后一份运维数据，用中文给出一句简短判断或操作建议，不猜原因或用户数据。"
        "程序会另附准确数字，不复述数字、字段名、链接或标识。"
        "business_issues 按业务运行去重，cumulative 是含本期的历史累计，new 是本期新增，"
        "actionable 是当前需核查的部分，三者不能相加。历史累计不代表正在发生。"
        "http_requests.failed 和 database_alert_samples 为零表示采样未发现对应异常，"
        "未列出的状态码不代表未知。current_alerts 是汇总时仍在告警的项目，"
        "recovered_alerts 中的告警已解除，不再提示排查。other_events 是时段内其他事件。"
        "统计为 null 时说明缺少相应采样。确有异常时指出要核查的对象，不建议重发结果未知的操作。"
    )

    def __init__(self, url, key_file, owner=None, provider=None, model="auto", *, max_output_tokens=700,
                 reasoning_effort=None):
        """Keep existing stateless installations compatible. Explicit low effort uses anchored Responses."""
        parsed=urlsplit(url)
        if (parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ('','/')):
            raise ValueError('invalid_nexus_origin')
        if parsed.scheme=='http' and parsed.hostname not in ('127.0.0.1','::1','localhost','host.docker.internal','host-gateway','nexus'):
            raise ValueError('plaintext_nexus_origin')
        self.url=url.rstrip('/')
        self.key=key_file.read_text().strip()
        if not re.fullmatch(r'np_[0-9a-f-]{36}\.[A-Za-z0-9_-]{32,}',self.key):
            raise ValueError('invalid_nexus_execute_key')
        # Existing deployments may pass the old argument. Nexus derives the actual
        # owner solely from the key and rejects user_id on its standard endpoint.
        if owner is not None and not UUID.fullmatch(owner):
            raise ValueError("invalid_nexus_owner")
        use_pool = model in ("auto", "default")
        if not model or (not use_pool and not provider):
            raise ValueError("invalid_nexus_model_selection")
        self.provider = None if use_pool else provider
        self.model = model
        if reasoning_effort not in (None, "low"):
            raise ValueError("invalid_summary_reasoning")
        self.reasoning_effort = reasoning_effort
        if max_output_tokens < 1:
            raise ValueError("invalid_summary_output_budget")
        self.max_output_tokens = max_output_tokens

    def __call__(self, summary, window):
        """Retry inside the original claim only. Never replay a timeout, redacted error or rejected text."""
        facts = _summary_facts(summary)
        aggregate = _encode(facts)
        with httpx.Client(base_url=self.url, timeout=40, trust_env=False, follow_redirects=False,
                          headers={"Authorization": "Bearer " + self.key}) as client:
            session = self._operations_session(client, window) if self.reasoning_effort else None
            for attempt in (1, 2):
                try:
                    if session:
                        analysis = self._response(client, session, aggregate, window, attempt)
                    else:
                        analysis = self._chat(client, aggregate)
                    return _summary_report(facts, analysis)
                except EmptySummary:
                    if attempt == 2:
                        raise
                    logging.getLogger(__name__).warning("summary_empty_retry window=%s", window)

    def _chat(self, client, aggregate):
        """Keep the standard text API for installations without an explicit effort or session proxy."""
        payload = {
            "model": f"{self.provider}/{self.model}" if self.provider else self.model,
            "messages": [
                {"role": "system", "content": self.instruction},
                {"role": "user", "content": aggregate},
            ],
            "stream": False,
            "max_completion_tokens": self.max_output_tokens,
        }
        response = client.post("/v1/chat/completions", json=payload)
        response.raise_for_status()
        body = _dict(response.json())
        choices = body.get("choices")
        if body.get("error") or not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("invalid_nexus_response")
        choice = _dict(choices[0])
        message = _dict(choice.get("message"))
        if (choice.get("finish_reason") != "stop" or message.get("role") != "assistant"
                or message.get("tool_calls") or message.get("function_call") or message.get("refusal")):
            raise ValueError("invalid_nexus_response")
        return _completion_text(message, "content")

    def _operations_session(self, client, window):
        """Bind a UTC day's fixed prompts to the key owner. Never put aggregates in session messages."""
        identity = _dict(client.get("/api/v1/auth/me", timeout=5).raise_for_status().json())
        owner = _nexus_id(identity, "user_id")
        scopes = identity.get("scopes")
        if (identity.get("authentication_method") != "personal_api_key"
                or not isinstance(scopes, list) or "execute" not in scopes):
            raise ValueError("invalid_nexus_identity")
        day = datetime.fromtimestamp(window, UTC).date().isoformat()
        session = _dict(client.post("/api/v1/sessions", timeout=5, json={
            "user_id": owner, "title": f"Assistant 运维摘要 · {day} UTC",
            "idempotency_key": f"assistant-operations:{day}",
        }).raise_for_status().json())
        if session.get("user_id") != owner or session.get("status") != "active" or session.get("project_id"):
            raise ValueError("invalid_nexus_session")
        return owner, _nexus_id(session, "session_id")

    def _response(self, client, session, aggregate, window, attempt):
        """Anchor each invocation to its own turn so Nexus finalizes failures and successes alike."""
        owner, session_id = session
        key = f"assistant-operations:{window}:{attempt}"
        # Only this constant is stored as a conversation message. The current statistics go
        # in additional input so following windows never inherit earlier metrics or answers.
        prompt = "运维摘要"
        turn = client.post(f"/api/v1/sessions/{session_id}/turns", timeout=5, json={
            "user_id": owner, "content_text": prompt, "run_type": "operations_summary",
            "idempotency_key": key,
        }).raise_for_status()
        body = _dict(turn.json())
        run, message = _dict(body.get("run")), _dict(body.get("message"))
        run_id = _nexus_id(run, "run_id")
        # HTTP 200 is a replayed turn and must never authorize a new billable attempt.
        if (turn.status_code != 201 or run.get("user_id") != owner or run.get("status") != "pending"
                or run.get("run_type") != "operations_summary" or run.get("session_id") != session_id
                or message.get("run_id") != run_id or message.get("session_id") != session_id
                or message.get("role") != "user" or message.get("content_text") != prompt):
            raise ValueError("invalid_nexus_turn")
        payload = {
            "run_id": run_id, "current_user_message_id": _nexus_id(message, "message_id"),
            "model": self.model, "reasoning": {"enabled": True, "effort": self.reasoning_effort},
            "input": aggregate, "append_input_to_context": True, "instructions": self.instruction,
            "stream": False, "max_output_tokens": self.max_output_tokens, "timeout_seconds": 30,
            # Unlike a turn key, a model request key is unique across all Nexus accounts.
            "idempotency_key": f"assistant-operations:{run_id}",
        }
        if self.provider:
            payload["provider"] = self.provider
        response = client.post("/api/v1/responses", json=payload, timeout=34)
        if response.status_code == 502:
            # Other parse failures share the code. Only this exact Nexus diagnostic proves
            # the provider returned neither text nor a tool call. Fail closed on any change.
            try:
                error = _dict(_dict(response.json()).get("error"))
            except ValueError:
                error = {}
            if (error.get("type") == "response_parse_error"
                    and error.get("message") == "Chat response contains no text or tool output."):
                raise EmptySummary("upstream_empty_summary")
        response.raise_for_status()
        body = _dict(response.json())
        if (body.get("status") != "completed" or body.get("finish_reason") != "stop"
                or body.get("tool_calls") != [] or body.get("structured_output") is not None
                or body.get("refusal") or body.get("error")):
            raise ValueError("invalid_nexus_response")
        return _completion_text(body, "output_text")


def _summary_http_error(response: httpx.Response) -> str:
    """Classify pool and provider rejections without saving remote messages or credentials."""
    if response.status_code == 503:
        try:
            kind = _dict(_dict(response.json()).get("error")).get("type")
        except ValueError:
            return "upstream_http_failure"
        if kind == "rate_limited":
            return "upstream_rate_limited"
        if kind in ("provider_not_configured", "provider_unavailable"):
            return "upstream_model_unavailable"
    return {
        401: "upstream_auth_failed", 403: "upstream_auth_failed",
        429: "upstream_rate_limited", 504: "upstream_timeout",
    }.get(response.status_code, "upstream_http_failure")


def summarize_next(db, summarize: Callable, now, *, seconds):
    """Claim a window once, including its optional empty-output retry, and never replay it on restart."""
    row=db.execute("""SELECT start,aggregate FROM windows WHERE ai_state='not_requested'
                   AND end>? AND end<=? ORDER BY start DESC LIMIT 1""",(now-seconds*2,now)).fetchone()
    if not row:
        return
    window,payload=row
    with db:
        if db.execute("UPDATE windows SET ai_state='in_progress' WHERE start=? AND ai_state='not_requested'",
                      (window,)).rowcount!=1:
            return
    try:
        text=_summary_text(summarize(json.loads(payload),window))
    except httpx.HTTPStatusError as error:
        state='failed'
        text=None
        code=_summary_http_error(error.response)
    except httpx.HTTPError:
        state,text,code='unknown',None,'upstream_transport_unknown'
    except EmptySummary:
        state,text,code='failed',None,'upstream_empty_summary'
    except (ValueError,KeyError,TypeError):
        state,text,code='failed',None,'invalid_summary'
    else:
        state,code='saved',None
    with db:
        db.execute('UPDATE windows SET ai_state=?,ai_summary=?,ai_error=? WHERE start=?',
                   (state,text,code,window))


def run(args):
    """Collect in a separate store and apply the configured output limit to each summary."""
    args.spool.mkdir(parents=True,exist_ok=True)
    args.store.mkdir(parents=True,exist_ok=True)
    database=args.store/'operations.sqlite3'
    with closing(sqlite3.connect(database,timeout=5)) as db:
        db.executescript(SCHEMA)
        stop=Event()

        def finish(*_):
            """Stop between bounded collection cycles."""
            stop.set()

        signal.signal(signal.SIGTERM,finish)
        signal.signal(signal.SIGINT,finish)
        with db:
            db.execute("UPDATE windows SET ai_state='unknown',ai_error='collector_restarted' WHERE ai_state='in_progress'")
        key_file = args.ai_key_file
        summarizer = NexusSummarizer(
            args.nexus_url, key_file, args.ai_user_id, args.provider, args.model,
            max_output_tokens=args.max_output_tokens, reasoning_effort=args.reasoning_effort,
        ) if key_file else None
        with db:
            db.execute("INSERT OR IGNORE INTO collector_state VALUES ('started',?)",(datetime.now(UTC).timestamp(),))
        started=db.execute("SELECT value FROM collector_state WHERE key='started'").fetchone()[0]
        while not stop.is_set():
            now=datetime.now(UTC).timestamp()
            captured = ingest(db,args.spool)
            if captured<2500:
                close_windows(db,now,args.window_seconds)
            evaluate_alerts(db,now,started=started)
            if summarizer:
                summarize_next(db,summarizer,now,seconds=args.window_seconds)
            with db:
                db.execute('DELETE FROM events WHERE ts<?',(now-14*86400,))
                db.execute('DELETE FROM windows WHERE end<?',(now-30*86400,))
                db.execute('DELETE FROM alert_history WHERE ts<?',(now-30*86400,))
                db.execute("INSERT OR REPLACE INTO collector_state VALUES ('sampled_at',?)",(now,))
                for name, in db.execute('SELECT file FROM cursors').fetchall():
                    cutoff=datetime.fromtimestamp(now-14*86400,UTC).date().isoformat()
                    if SPOOL_FILE.fullmatch(name) and name[:10]<cutoff:
                        (args.spool/name).unlink(missing_ok=True)
                        db.execute('DELETE FROM cursors WHERE file=?',(name,))
            if args.once:
                break
            stop.wait(5)


def main():
    """Enable budgeted summaries only when a dedicated key file is supplied."""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spool',type=Path,required=True)
    parser.add_argument('--store',type=Path,required=True)
    parser.add_argument('--nexus-url',default='http://127.0.0.1:8000')
    parser.add_argument('--ai-key-file',type=Path)
    parser.add_argument('--ai-user-id', help='Legacy option. The dedicated Nexus key determines the owner.')
    parser.add_argument('--max-output-tokens', type=int, default=700, help='Output budget per summary')
    parser.add_argument('--reasoning-effort', choices=['low'], help='Use low-effort Responses on a dedicated operations account')
    parser.add_argument('--provider', help='Only required for a fixed model outside the Nexus pool')
    parser.add_argument('--model', default='auto', help='Use the Nexus pool (auto) or an explicit provider model')
    parser.add_argument('--window-seconds',type=int,default=900)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--healthcheck',action='store_true')
    args=parser.parse_args()
    if not 15<=args.window_seconds<=3600:
        parser.error('window-seconds must be between 15 and 3600')
    if args.healthcheck:
        # Health probes only read the separate collector store.
        try:
            with closing(sqlite3.connect((args.store/'operations.sqlite3').resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                row=db.execute("SELECT value FROM collector_state WHERE key='sampled_at'").fetchone()
            if row and datetime.now(UTC).timestamp()-row[0]<90:
                return
        except (sqlite3.Error,OSError):
            pass
        raise SystemExit(1)
    run(args)


if __name__=='__main__':
    main()
