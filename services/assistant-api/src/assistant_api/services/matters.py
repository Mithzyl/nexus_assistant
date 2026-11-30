"""Matter lifecycle, preview/confirm, today view and iOS sync support.

The confirmation boundary is enforced here, not in the web button: formal
schedules and reminders are only written inside `confirm_draft`, after the caller
proves the preview version and (when needed) acknowledges a conflict.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from assistant_api.commute.runtime import CommuteRuntime
from assistant_api.commute.timeutil import ensure_aware
from assistant_api.core.config import Settings
from assistant_api.core.errors import (
    AssistantError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
)
from assistant_api.models import (
    ContentSource,
    Matter,
    MatterChange,
    MatterDraft,
    MatterProgress,
    MatterTodo,
    NexusRun,
    Reminder,
    ScheduleRouteResult,
    ScheduleEvent,
    User,
    UserProfile,
)
from assistant_api.models.base import new_id
from assistant_api.nexus_client import NexusPilotClient
from assistant_api.schemas import matters as schemas
from assistant_api.services import ai_tasks, matter_plan, run_service, schedule_routes
from assistant_api.services import calendar_records, todo_records, reminder_records
from assistant_api.services.matter_conflicts import can_edit_schedule, evaluate_conflict


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def user_timezone(db: AsyncSession, user: User, default: str = "Asia/Shanghai") -> str:
    profile = await db.get(UserProfile, user.user_id)
    timezone = (profile.timezone if profile else None) or default
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError:
        return default
    return timezone


def _jsonable(value):
    """Convert datetimes inside a payload to ISO strings for the JSON column."""

    if isinstance(value, datetime):
        return ensure_aware(value).astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _parse_dt(value, timezone: str | None = None):
    """Return UTC; SQLite stores wall-clock values without an offset.

    Naive input is anchored in the supplied timezone (the user's timezone), so a
    web edit and a model extraction interpret an offset-less value the same way.
    """

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo(timezone or "UTC"))
        return ensure_aware(value).astimezone(UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo(timezone or "UTC"))
        return parsed.astimezone(UTC)
    return None


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return ensure_aware(value).astimezone(UTC)


OPTION_TRANSIENT_KEYS = ("selected_option", "previous_adjustment", "affected")
CHANGE_SNAPSHOT_VERSION = 2


def _option_baseline(body: dict) -> dict:
    """Return a copy without the effects of a previously selected option."""

    baseline = deepcopy(body)
    for key in OPTION_TRANSIENT_KEYS:
        baseline.pop(key, None)
    return baseline


async def _get_matter(db: AsyncSession, user: User, matter_id: str) -> Matter:
    matter = await db.scalar(
        select(Matter).where(
            Matter.matter_id == matter_id,
            Matter.user_id == user.user_id,
            Matter.deleted_at.is_(None),
        )
    )
    if matter is None:
        raise NotFoundError("matter_not_found", "事项不存在。")
    return matter


async def _get_draft(db: AsyncSession, user: User, draft_id: str) -> MatterDraft:
    """Load an editable preview only while every current target remains usable."""

    draft = await db.scalar(
        select(MatterDraft).where(
            MatterDraft.draft_id == draft_id,
            MatterDraft.user_id == user.user_id,
        )
    )
    if draft is None:
        raise NotFoundError("draft_not_found", "变更预览不存在。")
    target_matter_id = draft.matter_id or (draft.result_json or {}).get("matter_id")
    if target_matter_id:
        matter = await db.scalar(
            select(Matter).where(
                Matter.matter_id == target_matter_id,
                Matter.user_id == user.user_id,
                Matter.deleted_at.is_(None),
            )
        )
        if matter is None:
            raise NotFoundError("draft_not_found", "变更预览不存在。")
    target_schedule_id = draft.base_schedule_id or (draft.result_json or {}).get(
        "schedule_id"
    )
    if target_schedule_id:
        schedule = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == target_schedule_id,
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.deleted_at.is_(None),
            )
        )
        if schedule is None:
            raise NotFoundError("draft_not_found", "变更预览不存在。")
        if schedule.data_source_id:
            source = await db.scalar(
                select(ContentSource.source_id).where(
                    ContentSource.source_id == schedule.data_source_id,
                    ContentSource.user_id == user.user_id,
                    ContentSource.assistant_enabled.is_(True),
                )
            )
            if source is None:
                raise NotFoundError("draft_not_found", "变更预览不存在。")
    payload = draft.payload_json or {}
    if payload.get("requires_choice") and draft.candidates_json:
        if not await _visible_draft_candidates(db, user, draft):
            raise NotFoundError("draft_not_found", "变更预览不存在。")
    return draft


def _matter_fields(matter: Matter) -> dict:
    return {
        "title": matter.title,
        "goal": matter.goal,
        "status": matter.status,
        "next_step": matter.next_step,
    }


def _schedule_snapshot(schedule: ScheduleEvent | None) -> dict | None:
    if schedule is None:
        return None
    return {
        "schedule_id": schedule.schedule_id,
        "matter_id": schedule.matter_id,
        "title": schedule.title,
        "starts_at": _as_utc(schedule.starts_at).isoformat() if schedule.starts_at else None,
        "ends_at": _as_utc(schedule.ends_at).isoformat() if schedule.ends_at else None,
        "location": schedule.location,
        "status": schedule.status,
        "source_run_id": schedule.source_run_id,
        "latitude": schedule.latitude,
        "longitude": schedule.longitude,
        "coordinate_system": schedule.coordinate_system or "unknown",
        "location_city": schedule.location_city,
        "location_address": schedule.location_address,
        "location_source": schedule.location_source,
        "location_external_id": schedule.location_external_id,
        "source": schedule.source,
        "sync_status": schedule.sync_status,
        "source_external_id": schedule.source_external_id,
        "source_scope_key": schedule.source_scope_key,
        "source_updated_at": (
            _as_utc(schedule.source_updated_at).isoformat()
            if schedule.source_updated_at
            else None
        ),
        "source_version": schedule.source_version,
        "data_source_id": schedule.data_source_id,
        "deleted_at": _as_utc(schedule.deleted_at).isoformat() if schedule.deleted_at else None,
        "updated_at": _as_utc(schedule.updated_at).isoformat() if schedule.updated_at else None,
    }


def _todo_snapshot(todo: MatterTodo | None) -> dict | None:
    """Capture schedule dependencies and planning fields for atomic undo."""
    if todo is None:
        return None
    return {
        **_jsonable(todo_records.planning_snapshot(todo)),
        "todo_id": todo.todo_id,
        "matter_id": todo.matter_id,
        "title": todo.title,
        "status": todo.status,
        "position": todo.position,
        "due_at": _as_utc(todo.due_at).isoformat() if todo.due_at else None,
        "reminder_at": _as_utc(todo.reminder_at).isoformat() if todo.reminder_at else None,
        "completed_at": _as_utc(todo.completed_at).isoformat() if todo.completed_at else None,
        "deleted_at": _as_utc(todo.deleted_at).isoformat() if todo.deleted_at else None,
        "updated_at": _as_utc(todo.updated_at).isoformat() if todo.updated_at else None,
    }


def _reminder_snapshot(reminder: Reminder | None) -> dict | None:
    """Capture reminder state including explicit time dependencies for safe restoration."""
    if reminder is None:
        return None
    return {
        "reminder_id": reminder.reminder_id,
        "matter_id": reminder.matter_id,
        "todo_id": reminder.todo_id,
        "schedule_id": reminder.schedule_id,
        "schedule_offset_seconds": reminder.schedule_offset_seconds,
        "title": reminder.title,
        "note": reminder.note,
        "trigger_at": _as_utc(reminder.trigger_at).isoformat() if reminder.trigger_at else None,
        "status": reminder.status,
        "sync_status": reminder.sync_status,
        "source": reminder.source,
        "source_external_id": reminder.source_external_id,
        "source_scope_key": reminder.source_scope_key,
        "data_source_id": reminder.data_source_id,
        "source_updated_at": (
            _as_utc(reminder.source_updated_at).isoformat()
            if reminder.source_updated_at
            else None
        ),
        "source_version": reminder.source_version,
        "completed_at": _as_utc(reminder.completed_at).isoformat() if reminder.completed_at else None,
        "acknowledged_at": (
            _as_utc(reminder.acknowledged_at).isoformat()
            if reminder.acknowledged_at
            else None
        ),
        "cancelled_at": _as_utc(reminder.cancelled_at).isoformat() if reminder.cancelled_at else None,
        "deleted_at": _as_utc(reminder.deleted_at).isoformat() if reminder.deleted_at else None,
        "result_json": reminder.result_json,
        "updated_at": _as_utc(reminder.updated_at).isoformat() if reminder.updated_at else None,
    }


def _snap_dt(value: str | None) -> datetime | None:
    return _parse_dt(value) if value else None


def _schedule_matches(schedule: ScheduleEvent | None, snapshot: dict) -> bool:
    if schedule is None or snapshot is None:
        return False
    if snapshot.get("updated_at") and _as_utc(schedule.updated_at) != _snap_dt(
        snapshot["updated_at"]
    ):
        return False
    return (
        schedule.title == snapshot.get("title")
        and _as_utc(schedule.starts_at) == _snap_dt(snapshot.get("starts_at"))
        and _as_utc(schedule.ends_at) == _snap_dt(snapshot.get("ends_at"))
        and schedule.location == snapshot.get("location")
        and _as_utc(schedule.deleted_at) == _snap_dt(snapshot.get("deleted_at"))
    )


def _todo_matches(todo: MatterTodo | None, snapshot: dict) -> bool:
    """Check both legacy and current fields that were captured in this undo snapshot."""
    if todo is None or snapshot is None:
        return False
    if snapshot.get("updated_at") and _as_utc(todo.updated_at) != _snap_dt(
        snapshot["updated_at"]
    ):
        return False
    return (
        all(key not in snapshot or value == snapshot[key]
            for key, value in _jsonable(todo_records.planning_snapshot(todo)).items())
        and todo.title == snapshot.get("title")
        and todo.status == snapshot.get("status")
        and _as_utc(todo.due_at) == _snap_dt(snapshot.get("due_at"))
        and _as_utc(todo.reminder_at) == _snap_dt(snapshot.get("reminder_at"))
        and _as_utc(todo.completed_at) == _snap_dt(snapshot.get("completed_at"))
        and _as_utc(todo.deleted_at) == _snap_dt(snapshot.get("deleted_at"))
    )


def _reminder_matches(reminder: Reminder | None, snapshot: dict) -> bool:
    """Require the saved reminder fields and explicit schedule offset before reverting a change."""
    if reminder is None or snapshot is None:
        return False
    if snapshot.get("updated_at") and _as_utc(reminder.updated_at) != _snap_dt(
        snapshot["updated_at"]
    ):
        return False
    return (
        reminder.title == snapshot.get("title")
        and _as_utc(reminder.trigger_at) == _snap_dt(snapshot.get("trigger_at"))
        and reminder.status == snapshot.get("status")
        and reminder.schedule_id == snapshot.get("schedule_id")
        and reminder.schedule_offset_seconds == snapshot.get("schedule_offset_seconds")
        and _as_utc(reminder.completed_at) == _snap_dt(snapshot.get("completed_at"))
        and _as_utc(reminder.acknowledged_at) == _snap_dt(
            snapshot.get("acknowledged_at")
        )
        and _as_utc(reminder.cancelled_at) == _snap_dt(snapshot.get("cancelled_at"))
        and _as_utc(reminder.deleted_at) == _snap_dt(snapshot.get("deleted_at"))
    )


MATTER_SNAPSHOT_KEYS = frozenset({"title", "goal", "status", "next_step"})
SCHEDULE_SNAPSHOT_KEYS = frozenset(
    {
        "schedule_id",
        "matter_id",
        "title",
        "starts_at",
        "ends_at",
        "location",
        "status",
        "source_run_id",
        "source",
        "sync_status",
        "source_external_id",
        "source_scope_key",
        "source_updated_at",
        "source_version",
        "data_source_id",
        "latitude",
        "longitude",
        "coordinate_system",
        "location_city",
        "location_address",
        "location_source",
        "location_external_id",
        "deleted_at",
        "updated_at",
    }
)
TODO_SNAPSHOT_KEYS = frozenset(
    {
        "todo_id",
        "matter_id",
        "title",
        "status",
        "position",
        "due_at",
        "reminder_at",
        "completed_at",
        "deleted_at",
        "updated_at",
    }
)
REMINDER_SNAPSHOT_KEYS = frozenset(
    {
        "reminder_id",
        "matter_id",
        "todo_id",
        "schedule_id",
        "title",
        "note",
        "trigger_at",
        "status",
        "sync_status",
        "source",
        "source_external_id",
        "source_scope_key",
        "data_source_id",
        "source_updated_at",
        "source_version",
        "completed_at",
        "acknowledged_at",
        "cancelled_at",
        "deleted_at",
        "result_json",
        "updated_at",
    }
)


def _snapshot_complete(snapshot, keys: frozenset[str]) -> bool:
    return isinstance(snapshot, dict) and keys.issubset(snapshot)


def _change_snapshot_incomplete(before: dict, after: dict) -> bool:
    """Reject legacy changes that cannot prove a complete before/after restore."""

    if not _snapshot_complete(before.get("matter"), MATTER_SNAPSHOT_KEYS):
        return True
    if not _snapshot_complete(after.get("matter"), MATTER_SNAPSHOT_KEYS):
        return True
    if "matter_version" not in after:
        return True

    after_schedule = after.get("schedule")
    if after_schedule is not None:
        if "schedule" not in before or not _snapshot_complete(
            after_schedule, SCHEDULE_SNAPSHOT_KEYS
        ):
            return True
        before_schedule = before.get("schedule")
        if before_schedule is not None and not _snapshot_complete(
            before_schedule, SCHEDULE_SNAPSHOT_KEYS
        ):
            return True

    collection_specs = (
        (
            "adjacent_schedules",
            SCHEDULE_SNAPSHOT_KEYS,
            "schedule_id",
            None,
        ),
        (
            "cancelled_schedules",
            SCHEDULE_SNAPSHOT_KEYS,
            "schedule_id",
            None,
        ),
        ("todos", TODO_SNAPSHOT_KEYS, "todo_id", "completed_todo_ids"),
        ("reminders", REMINDER_SNAPSHOT_KEYS, "reminder_id", "reminder_ids"),
    )
    for collection, keys, id_key, legacy_ids in collection_specs:
        entries = after.get(collection)
        if entries is None:
            # Older rows may omit an unchanged collection. Callers reject the
            # separate legacy id lists below when the change actually touched it.
            continue
        if not isinstance(entries, list):
            return True
        if collection not in before or not isinstance(before.get(collection), list):
            return True
        before_by_id = {
            item.get(id_key): item
            for item in before.get(collection) or []
            if isinstance(item, dict) and item.get(id_key)
        }
        for item in entries:
            if not _snapshot_complete(item, keys):
                return True
            prior = before_by_id.get(item.get(id_key))
            if prior is not None and not _snapshot_complete(prior, keys):
                return True
        touched_ids = set(after.get(legacy_ids) or []) if legacy_ids else set()
        if touched_ids - {
            item.get(id_key)
            for item in entries
            if isinstance(item, dict)
        }:
            return True

    # Old snapshots recorded only these id lists. A non-empty list without its
    # matching after snapshot cannot prove what the complete previous state was.
    if after.get("completed_todo_ids") and not after.get("todos"):
        return True
    if after.get("reminder_ids") and not after.get("reminders"):
        return True
    return False


def _affected_matter_ids(after: dict) -> list[str]:
    return sorted(
        {
            item["matter_id"]
            for key in ("adjacent_schedules", "affected")
            for item in after.get(key) or []
            if isinstance(item, dict) and item.get("matter_id")
        }
    )


def _serialize_schedule(schedule: ScheduleEvent) -> dict:
    return {
        "schedule_id": schedule.schedule_id,
        "matter_id": schedule.matter_id,
        "title": schedule.title,
        "starts_at": schedule.starts_at,
        "ends_at": schedule.ends_at,
        "location": schedule.location,
        "latitude": schedule.latitude,
        "longitude": schedule.longitude,
        "coordinate_system": schedule.coordinate_system or "unknown",
        "location_city": schedule.location_city,
        "location_address": schedule.location_address,
        "location_source": schedule.location_source,
        "location_external_id": schedule.location_external_id,
        "status": schedule.status,
        "source": schedule.source,
        "sync_status": schedule.sync_status,
        "deleted_at": schedule.deleted_at,
    }


def _effective_reminder_status(
    reminder: Reminder, *, now: datetime | None = None
) -> str:
    """Project stored reminder fields onto the four app-facing states."""

    if reminder.deleted_at is not None or reminder.status == "cancelled":
        return "cancelled"
    if reminder.acknowledged_at is not None or reminder.status == "completed":
        return "acknowledged"
    current_time = now or datetime.now(UTC)
    if ensure_aware(reminder.trigger_at) <= current_time:
        return "due"
    return "scheduled"


def _serialize_reminder(reminder: Reminder) -> dict:
    """Expose reminder ownership and any explicit schedule-time offset alongside its current state."""
    return {
        "reminder_id": reminder.reminder_id,
        "matter_id": reminder.matter_id,
        "todo_id": reminder.todo_id,
        "schedule_id": reminder.schedule_id,
        "schedule_offset_seconds": reminder.schedule_offset_seconds,
        "title": reminder.title,
        "note": reminder.note,
        "trigger_at": reminder.trigger_at,
        "status": _effective_reminder_status(reminder),
        "sync_status": reminder.sync_status,
        "source": reminder.source,
        "completed_at": reminder.completed_at,
        "acknowledged_at": reminder.acknowledged_at,
        "cancelled_at": reminder.cancelled_at,
        "deleted_at": reminder.deleted_at,
    }


def _serialize_todo(todo: MatterTodo) -> dict:
    """Return the saved deadline and its definition, without exposing private memory provenance."""
    return {
        **todo_records.planning_snapshot(todo),
        "todo_id": todo.todo_id,
        "title": todo.title,
        "status": todo.status,
        "position": todo.position,
        "due_at": todo.due_at,
        "reminder_at": todo.reminder_at,
        "completed_at": todo.completed_at,
    }


async def _matter_actions(db, matters, todos):
    """Read owned calendar rows, reminders and progress cards once per page, preserving the saved next_step."""
    from assistant_api.models import DisplayCard
    owners = {matter.matter_id: matter.user_id for matter in matters}
    counts = {}
    timed = {}
    untimed = {}
    now = datetime.now(UTC)

    def consider(mid, at, kind, title):
        """Prefer the earliest future time; reminders win ties with the calendar entry."""
        if at is None or ensure_aware(at) < now:
            return
        candidate = (ensure_aware(at), {'reminder':0, 'todo':1, 'schedule':2}[kind], title, kind)
        if mid not in timed or candidate < timed[mid]:
            timed[mid] = candidate

    for todo in todos:
        if todo.status == 'open' and owners.get(todo.matter_id) == todo.user_id:
            untimed.setdefault(todo.matter_id, todo.title)
            consider(todo.matter_id, todo.due_at, 'todo', todo.title)
    for mid, owner, title, at in await db.execute(select(ScheduleEvent.matter_id, ScheduleEvent.user_id,
            ScheduleEvent.title, ScheduleEvent.starts_at).where(ScheduleEvent.matter_id.in_(owners),
            ScheduleEvent.status=='scheduled', ScheduleEvent.deleted_at.is_(None))):
        if owners[mid] == owner:
            counts[mid] = counts.get(mid, 0) + 1
            consider(mid, at, 'schedule', title)
    for mid, owner, title, at in await db.execute(select(Reminder.matter_id, Reminder.user_id,
            Reminder.title, Reminder.trigger_at).where(Reminder.matter_id.in_(owners), Reminder.status=='pending',
            Reminder.acknowledged_at.is_(None), Reminder.deleted_at.is_(None))):
        if owners[mid] == owner:
            consider(mid, at, 'reminder', title)
    actions = {}
    progress_summaries = {}
    for card in await db.scalars(select(DisplayCard).where(DisplayCard.progress_matter_id.in_(owners),
            DisplayCard.card_type=='long_task_progress')):
        if owners[card.progress_matter_id] != card.user_id:
            continue
        payload = (card.content_json or {}).get('payload') or {}
        summary_items = payload.get("latest_changes") or payload.get("completed_items")
        if summary_items:
            progress_summaries[card.progress_matter_id] = summary_items[0]
        for field, kind in [('next_decisions','decision'), ('watching_items','watching')]:
            if payload.get(field):
                actions[card.progress_matter_id] = {'kind':kind,'title':payload[field][0]}
                break
    for matter in matters:
        mid = matter.matter_id
        if matter.status not in {'active','waiting'}:
            actions.pop(mid, None)
        elif mid not in actions:
            if mid in timed:
                at, _, title, kind = timed[mid]
                actions[mid] = {'kind':kind, 'title':title, 'at':at}
            elif matter.next_step:
                actions[mid] = {'kind':'step','title':matter.next_step}
            elif mid in untimed:
                actions[mid] = {'kind':'todo','title':untimed[mid]}
    return counts, actions, progress_summaries


async def _serialize_matters(
    db: AsyncSession, matters: list[Matter]
) -> list[dict]:
    """Add decision and timing summaries without changing existing progress fields."""
    if not matters:
        return []
    ids = [matter.matter_id for matter in matters]
    todo_rows = (
        await db.scalars(
            select(MatterTodo).where(
                MatterTodo.matter_id.in_(ids),
                MatterTodo.deleted_at.is_(None),
            )
        )
    ).all()
    schedule_counts, actions, progress_summaries = await _matter_actions(db, matters, todo_rows)
    open_counts: dict[str, int] = {}
    for todo in todo_rows:
        if todo.status == "open":
            open_counts[todo.matter_id] = open_counts.get(todo.matter_id, 0) + 1
    progress_rows = (
        await db.scalars(
            select(MatterProgress)
            .where(MatterProgress.matter_id.in_(ids))
            .order_by(MatterProgress.created_at.desc())
        )
    ).all()
    latest: dict[str, str] = {}
    for progress in progress_rows:
        latest.setdefault(progress.matter_id, progress.text)
    return [
        {
            "matter_id": matter.matter_id,
            "title": matter.title,
            "goal": matter.goal,
            "status": matter.status,
            "version": matter.version,
            "next_step": matter.next_step,
            "last_progress_at": matter.last_progress_at,
            "latest_progress": latest.get(matter.matter_id),
            "upcoming_action": actions.get(matter.matter_id),
            "progress_summary": progress_summaries.get(matter.matter_id),
            "schedule_count": schedule_counts.get(matter.matter_id, 0),
            "open_todos": open_counts.get(matter.matter_id, 0),
            "created_at": matter.created_at,
            "updated_at": matter.updated_at,
        }
        for matter in matters
    ]


def _serialize_draft(
    draft: MatterDraft, *, candidates: list[dict] | None = None
) -> dict:
    """Publish the existing draft shape without internal encrypted attribution envelopes."""
    payload = deepcopy(draft.payload_json or {})
    if 'analysis' in payload:
        payload['analysis'].pop('memory_application_envelope', None)
        from assistant_api.services.memory_applications import public_request
        for key in ('creation_request', 'preference_request', 'direct_request'):
            if key in payload['analysis']:
                payload['analysis'][key] = public_request(payload['analysis'][key])
    return {
        "draft_id": draft.draft_id,
        "kind": draft.kind,
        "status": draft.status,
        "version": draft.version,
        "matter_id": draft.matter_id,
        "payload": payload,
        "conflicts": draft.conflict_json,
        "action_plan": payload.get("action_plan") or [],
        "communication_draft": payload.get("communication_draft"),
        "candidates": draft.candidates_json if candidates is None else candidates,
        "ai_run_id": draft.ai_run_id,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
    }


async def _visible_draft_candidates(
    db: AsyncSession, user: User, draft: MatterDraft
) -> list[dict] | None:
    """Remove deleted or unauthorized matter choices from a cached preview."""

    items = draft.candidates_json
    if not items:
        return None
    candidate_ids = {
        item.get("matter_id") for item in items if isinstance(item, dict)
    }
    visible_ids = set(
        (
            await db.scalars(
                select(Matter.matter_id).where(
                    Matter.user_id == user.user_id,
                    Matter.matter_id.in_(candidate_ids),
                    Matter.deleted_at.is_(None),
                    Matter.status.in_(("active", "waiting")),
                )
            )
        ).all()
    )
    return [
        item
        for item in items
        if isinstance(item, dict) and item.get("matter_id") in visible_ids
    ]


def _build_action_plan(payload: dict) -> list[dict]:
    """Summarize proposed effects without replacing the single-schedule field."""

    plan: list[dict] = []
    if payload.get("kind") == "create":
        plan.append({"kind": "create_matter", "title": payload.get("title")})
    elif payload.get("proposed_status"):
        plan.append(
            {
                "kind": "update_matter_status",
                "matter_id": payload.get("matter_id"),
                "status": payload["proposed_status"],
                "reason": payload.get("changes_note"),
            }
        )
    schedule = payload.get("schedule")
    if schedule:
        plan.append(
            {
                "kind": (
                    "update_schedule"
                    if schedule.get("schedule_id")
                    else "create_schedule"
                ),
                "schedule_id": schedule.get("schedule_id"),
                "title": schedule.get("title"),
                "starts_at": schedule.get("starts_at"),
                "location": schedule.get("location"),
            }
        )
    for item in payload.get("related_schedules") or []:
        plan.append(
            {
                "kind": "context_only",
                "role": item.get("kind"),
                "schedule_id": item.get("schedule_id"),
                "title": item.get("title"),
                "starts_at": item.get("starts_at"),
                "location": item.get("location"),
            }
        )
    for item in payload.get("affected") or []:
        plan.append(
            {
                "kind": "update_schedule",
                "role": "affected_schedule",
                "schedule_id": item.get("schedule_id"),
                "title": item.get("title"),
                "starts_at": item.get("after_starts_at"),
                "location": item.get("location"),
                "status": "pending_external_confirmation",
            }
        )
    for item in payload.get("todos") or []:
        plan.append(
            {
                "kind": "update_todo" if item.get("todo_id") else "create_todo",
                "todo_id": item.get("todo_id"),
                "title": item.get("title"),
                "due_at": item.get("due_at"),
                "reminder_at": item.get("reminder_at"),
            }
        )
    for todo_id in payload.get("complete_todo_ids") or []:
        plan.append({"kind": "complete_todo", "todo_id": todo_id})
    for item in payload.get("reminder_cancellations") or []:
        plan.append(
            {
                "kind": "cancel_reminder",
                "reminder_id": item.get("reminder_id"),
                "title": item.get("title"),
                "trigger_at": item.get("trigger_at"),
                "reason": item.get("reason"),
            }
        )
    for item in payload.get("schedule_cancellations") or []:
        plan.append(
            {
                "kind": "cancel_schedule",
                "schedule_id": item.get("schedule_id"),
                "title": item.get("title"),
                "starts_at": item.get("starts_at"),
                "selected": bool(item.get("selected")),
                "cancellable": bool(item.get("cancellable")),
                "reason": item.get("reason"),
            }
        )
    return plan


def _communication_draft(body: dict, option_id: str, timezone: str) -> dict | None:
    """Build copyable wording from the selected option, without sending anything."""

    if option_id == "C":
        return None
    zone = ZoneInfo(timezone)
    schedule = body.get("schedule") or {}
    title = schedule.get("title") or body.get("title") or "这项安排"
    starts_at = schedule.get("starts_at")
    location = schedule.get("location")
    if option_id == "B" and body.get("affected"):
        item = body["affected"][0]
        title = item.get("title") or title
        starts_at = item.get("after_starts_at")
        location = item.get("location")
    if not starts_at:
        return None
    local = _parse_dt(starts_at, timezone).astimezone(zone)
    when = local.strftime("%m月%d日 %H:%M")
    place = f"，地点在{location}" if location else ""
    reply = f"您好，关于「{title}」，建议调整到{when}{place}，麻烦确认这个时间是否方便。"
    return {
        "reply_text": reply,
        "option_id": option_id,
        "target_title": title,
        "target_starts_at": _parse_dt(starts_at, timezone),
        "external_change_required": option_id in {"A", "B"},
        "external_change_status": (
            "pending_external_confirmation"
            if option_id in {"A", "B"}
            else "not_sent"
        ),
    }


async def _conflict_for_payload(
    db: AsyncSession,
    runtime: CommuteRuntime,
    user: User,
    payload: dict,
    *,
    settings: Settings,
    timezone: str,
    exclude_schedule_id: str | None = None,
    adjusted: dict[str, tuple[datetime, datetime | None]] | None = None,
) -> dict | None:
    schedule = payload.get("schedule")
    if not schedule:
        return None
    start = _parse_dt(schedule["starts_at"], timezone)
    end = _parse_dt(schedule.get("ends_at"), timezone)
    return await evaluate_conflict(
        db,
        runtime,
        user=user,
        starts_at=start,
        ends_at=end,
        latitude=schedule.get("latitude"),
        longitude=schedule.get("longitude"),
        coordinate_system=schedule.get("coordinate_system"),
        location_city=schedule.get("location_city"),
        exclude_schedule_id=exclude_schedule_id,
        window_hours=settings.matter_conflict_window_hours,
        min_gap_seconds=settings.matter_conflict_min_gap_seconds,
        adjusted=adjusted,
        context_schedules=payload.get("related_schedules"),
    )


# ---------------------------------------------------------------------------
# matter read/write
# ---------------------------------------------------------------------------


async def list_matters(
    db: AsyncSession, user: User, *, group: str, limit: int, offset: int
) -> tuple[list[dict], str | None]:
    statement = select(Matter).where(
        Matter.user_id == user.user_id, Matter.deleted_at.is_(None)
    )
    if group != "all":
        statement = statement.where(Matter.status == group)
    statement = (
        statement.order_by(Matter.updated_at.desc())
        .limit(limit + 1)
        .offset(offset)
    )
    rows = list((await db.scalars(statement)).all())
    has_more = len(rows) > limit
    items = await _serialize_matters(db, rows[:limit])
    return items, str(offset + limit) if has_more else None


async def get_matter_detail(db: AsyncSession, user: User, matter_id: str) -> dict:
    """Read owned matter records and the unique active commute plan reference, when present."""
    matter = await _get_matter(db, user, matter_id)
    base = (await _serialize_matters(db, [matter]))[0]
    from assistant_api.models import CommutePlan
    plan_ids=list(await db.scalars(select(CommutePlan.plan_id).where(
        CommutePlan.user_id==user.user_id,CommutePlan.matter_id==matter.matter_id,CommutePlan.enabled.is_(True))))
    base['commute_plan_id']=plan_ids[0] if len(plan_ids)==1 else None
    schedules = list(
        (
            await db.scalars(
                select(ScheduleEvent)
                .where(
                    ScheduleEvent.matter_id == matter.matter_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
                .order_by(ScheduleEvent.starts_at)
            )
        ).all()
    )
    todos = list(
        (
            await db.scalars(
                select(MatterTodo)
                .where(
                    MatterTodo.matter_id == matter.matter_id,
                    MatterTodo.deleted_at.is_(None),
                )
                .order_by(MatterTodo.position, MatterTodo.created_at)
            )
        ).all()
    )
    progress = list(
        (
            await db.scalars(
                select(MatterProgress)
                .where(MatterProgress.matter_id == matter.matter_id)
                .order_by(MatterProgress.created_at.desc())
            )
        ).all()
    )
    reminders = list(
        (
            await db.scalars(
                select(Reminder).where(
                    Reminder.matter_id == matter.matter_id,
                    Reminder.deleted_at.is_(None),
                )
                .order_by(Reminder.trigger_at)
            )
        ).all()
    )
    base.update(
        {
            "schedules": [_serialize_schedule(row) for row in schedules],
            "todos": [_serialize_todo(row) for row in todos],
            "progress": [
                {
                    "progress_id": row.progress_id,
                    "text": row.text,
                    "kind": row.kind,
                    "created_at": row.created_at,
                }
                for row in progress
            ],
            "reminders": [_serialize_reminder(row) for row in reminders],
        }
    )
    return base


async def create_matter(
    db: AsyncSession, user: User, payload: schemas.MatterCreate
) -> dict:
    matter = Matter(
        user_id=user.user_id,
        title=payload.title.strip(),
        goal=(payload.goal or "").strip(),
        next_step=payload.next_step,
        status="active",
    )
    db.add(matter)
    await db.commit()
    await db.refresh(matter)
    return (await _serialize_matters(db, [matter]))[0]


async def update_matter(
    db: AsyncSession, user: User, matter_id: str, payload: schemas.MatterUpdate
) -> dict:
    matter = await _get_matter(db, user, matter_id)
    if matter.version != payload.expected_version:
        raise ConflictError("matter_changed", "事项已被其他操作修改，请刷新后再试。")
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_version"})
    for key in ("title", "goal", "status", "next_step"):
        value = changes.get(key)
        if value is None:
            continue
        if key == "title":
            matter.title = value.strip()
        elif key == "goal":
            matter.goal = value
        else:
            setattr(matter, key, value)
    matter.version += 1
    await db.commit()
    await db.refresh(matter)
    return (await _serialize_matters(db, [matter]))[0]


async def set_status(
    db: AsyncSession,
    user: User,
    matter_id: str,
    *,
    status: str,
    expected_version: int,
    cancel_reminders: bool = False,
    cancel_future_schedules: bool = True,
    complete_open_todos: bool = False,
) -> dict:
    """Archive or reopen an owned matter at its expected version in the same transaction as its child changes."""
    matter = await _get_matter(db, user, matter_id)
    now = datetime.now(UTC)
    updated = await db.execute(update(Matter).where(
        Matter.matter_id == matter_id, Matter.user_id == user.user_id, Matter.deleted_at.is_(None),
        Matter.version == expected_version,
    ).values(status=status, version=Matter.version + 1, archived_at=now if status == "archived" else None))
    if updated.rowcount != 1:
        raise ConflictError("matter_changed", "事项已被其他操作修改，请刷新后再试。")
    effect = {"cancelled_schedules": 0, "retained_schedules": 0, "readonly_schedules": 0}
    if status == "archived":
        from assistant_api.services import commute_lifecycle
        await commute_lifecycle.stop_plans(db, user, matter_id)
        if complete_open_todos:
            completed = await db.execute(update(MatterTodo).where(
                MatterTodo.user_id == user.user_id, MatterTodo.matter_id == matter_id,
                MatterTodo.status == "open", MatterTodo.deleted_at.is_(None),
            ).values(status="done", completed_at=now))
            effect["completed_todos"] = completed.rowcount
        future = list(await db.scalars(select(ScheduleEvent).where(
            ScheduleEvent.user_id == user.user_id,
            ScheduleEvent.matter_id == matter_id,
            ScheduleEvent.status == "scheduled",
            ScheduleEvent.deleted_at.is_(None),
            ScheduleEvent.starts_at > now,
        )))
        for schedule in future:
            if not can_edit_schedule(schedule.source, schedule.data_source_id):
                effect["readonly_schedules"] += 1
            elif not cancel_future_schedules:
                effect["retained_schedules"] += 1
            else:
                schedule.status = "cancelled"
                schedule.deleted_at = now
                schedule.sync_status = "local_only"
                effect["cancelled_schedules"] += 1
                await db.execute(delete(ScheduleRouteResult).where(
                    ScheduleRouteResult.user_id == user.user_id,
                    ScheduleRouteResult.schedule_id == schedule.schedule_id,
                ))
                await db.execute(update(Reminder).where(
                    Reminder.user_id == user.user_id,
                    Reminder.schedule_id == schedule.schedule_id,
                    or_(Reminder.todo_id.is_(None), Reminder.schedule_offset_seconds.is_not(None)),
                    Reminder.status == "pending",
                    Reminder.trigger_at > now,
                    Reminder.deleted_at.is_(None),
                ).values(status="cancelled", cancelled_at=now))
    if cancel_reminders:
        now = datetime.now(UTC)
        await db.execute(
            update(Reminder)
            .where(
                Reminder.matter_id == matter.matter_id,
                Reminder.status == "pending",
                Reminder.trigger_at > now,
                Reminder.deleted_at.is_(None),
            )
            .values(status="cancelled", cancelled_at=now)
        )
    await db.commit()
    await db.refresh(matter)
    result = (await _serialize_matters(db, [matter]))[0]
    if status == "archived":
        result["archive_effect"] = effect
    return result


async def delete_matter(db: AsyncSession, user: User, matter_id: str) -> dict:
    matter = await _get_matter(db, user, matter_id)
    now = datetime.now(UTC)
    from assistant_api.services import commute_lifecycle
    await commute_lifecycle.stop_plans(db, user, matter_id)
    matter.status = "deleted"
    matter.deleted_at = now
    matter.version += 1
    await db.execute(
        update(ScheduleEvent)
        .where(ScheduleEvent.matter_id == matter.matter_id)
        .values(status="cancelled", deleted_at=now)
    )
    await db.execute(
        update(Reminder)
        .where(Reminder.matter_id == matter.matter_id, Reminder.status == "pending")
        .values(status="cancelled", cancelled_at=now, deleted_at=now)
    )
    await db.execute(
        update(MatterTodo)
        .where(MatterTodo.matter_id == matter.matter_id)
        .values(deleted_at=now)
    )
    await db.execute(
        update(MatterDraft)
        .where(MatterDraft.matter_id == matter.matter_id, MatterDraft.status == "preview")
        .values(status="cancelled", cancelled_at=now)
    )
    await db.commit()
    return {"matter_id": matter.matter_id, "deleted_at": now}


async def complete_todo(
    db: AsyncSession,
    user: User,
    matter_id: str,
    todo_id: str,
    *,
    done: bool,
    cancel_reminders: bool = False,
) -> dict:
    await _get_matter(db, user, matter_id)
    todo = await db.scalar(
        select(MatterTodo).where(
            MatterTodo.todo_id == todo_id,
            MatterTodo.matter_id == matter_id,
            MatterTodo.user_id == user.user_id,
            MatterTodo.deleted_at.is_(None),
        )
    )
    if todo is None:
        raise NotFoundError("todo_not_found", "待办不存在。")
    todo.status = "done" if done else "open"
    todo.completed_at = datetime.now(UTC) if done else None
    if done and cancel_reminders:
        now = datetime.now(UTC)
        await db.execute(
            update(Reminder)
            .where(
                Reminder.user_id == user.user_id,
                Reminder.todo_id == todo.todo_id,
                Reminder.status == "pending",
                Reminder.trigger_at > now,
                Reminder.deleted_at.is_(None),
            )
            .values(status="cancelled", cancelled_at=now)
        )
    await db.commit()
    return _serialize_todo(todo)


def _normalise_title(value: str) -> set[str]:
    """Character bigrams: works for Chinese titles without a word segmenter."""

    text = "".join(
        char
        for char in value.lower()
        if char.isalnum() or "\u4e00" <= char <= "\u9fff"
    )
    if not text:
        return set()
    if len(text) <= 2:
        return {text}
    return {text[index : index + 2] for index in range(len(text) - 1)}


async def _match_active_matter(
    db: AsyncSession, user: User, title: str
) -> tuple[Matter | None, list[Matter]]:
    rows = list(
        (
            await db.scalars(
                select(Matter)
                .where(
                    Matter.user_id == user.user_id,
                    Matter.deleted_at.is_(None),
                    Matter.status.in_(("active", "waiting")),
                )
                .order_by(Matter.updated_at.desc())
                .limit(50)
            )
        ).all()
    )
    target_tokens = _normalise_title(title)
    if not target_tokens:
        return None, []
    scored = []
    for matter in rows:
        matter_tokens = _normalise_title(matter.title)
        if not matter_tokens:
            continue
        overlap = len(target_tokens & matter_tokens)
        score = overlap / max(1, len(target_tokens | matter_tokens))
        if score >= 0.6:
            scored.append((score, matter))
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) == 1:
        return scored[0][1], [scored[0][1]]
    if len(scored) > 1:
        return None, [matter for _, matter in scored]
    return None, []


def _schedule_text_score(schedule: ScheduleEvent, text: str) -> int:
    """Score local schedule titles and locations against the user's words."""

    normalized = re.sub(r"\s+", "", text).lower()
    title = re.sub(r"\s+", "", schedule.title or "").lower()
    location = re.sub(r"\s+", "", schedule.location or "").lower()
    if title and title in normalized:
        return 10
    if location and len(location) >= 2 and location in normalized:
        return 7
    score = 0
    for term, weight in ((title, 6), (location, 4)):
        if len(term) < 2:
            continue
        blocks = SequenceMatcher(None, term, normalized).get_matching_blocks()
        longest = max((block.size for block in blocks), default=0)
        if longest >= 2:
            score = max(score, weight + min(longest, 5))
    return score


async def _matching_schedules(
    db: AsyncSession,
    user: User,
    *,
    text: str,
    matter_id: str | None = None,
    limit: int = 8,
) -> list[ScheduleEvent]:
    """Find schedules locally so private calendar rows never enter the model prompt."""

    now = datetime.now(UTC)
    authorized_sources = set(
        (
            await db.scalars(
                select(ContentSource.source_id).where(
                    ContentSource.user_id == user.user_id,
                    ContentSource.assistant_enabled.is_(True),
                )
            )
        ).all()
    )
    active_matters = set(
        (
            await db.scalars(
                select(Matter.matter_id).where(
                    Matter.user_id == user.user_id,
                    Matter.deleted_at.is_(None),
                    Matter.status.in_(("active", "waiting")),
                )
            )
        ).all()
    )
    query = select(ScheduleEvent).where(
        ScheduleEvent.user_id == user.user_id,
        ScheduleEvent.deleted_at.is_(None),
        ScheduleEvent.status.notin_(("cancelled", "deleted")),
        ScheduleEvent.starts_at >= now - timedelta(days=1),
        ScheduleEvent.starts_at < now + timedelta(days=120),
    )
    if matter_id:
        query = query.where(ScheduleEvent.matter_id == matter_id)
    rows = (await db.scalars(query.order_by(ScheduleEvent.starts_at).limit(100))).all()
    matched = []
    for row in rows:
        if row.matter_id is not None and row.matter_id not in active_matters:
            continue
        if row.data_source_id is not None and row.data_source_id not in authorized_sources:
            continue
        if _schedule_text_score(row, text) > 0:
            matched.append(row)
    return matched[:limit]


async def _schedule_cancellation_items(
    db: AsyncSession, user: User, matter: Matter, *, now: datetime
) -> list[dict]:
    """List future records a stop-following preview may cancel, with edit rights."""

    rows = list(
        (
            await db.scalars(
                select(ScheduleEvent)
                .where(
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.matter_id == matter.matter_id,
                    ScheduleEvent.deleted_at.is_(None),
                    ScheduleEvent.status.notin_(("cancelled", "deleted")),
                    ScheduleEvent.starts_at > now,
                )
                .order_by(ScheduleEvent.starts_at)
            )
        ).all()
    )
    items = []
    for schedule in rows:
        cancellable = can_edit_schedule(schedule.source, schedule.data_source_id)
        items.append(
            {
                "schedule_id": schedule.schedule_id,
                "title": schedule.title,
                "starts_at": _as_utc(schedule.starts_at),
                "ends_at": _as_utc(schedule.ends_at),
                "location": schedule.location,
                "selected": cancellable,
                "cancellable": cancellable,
                "reason": (
                    None
                    if cancellable
                    else "该日程来自手机只读副本，应用内不能代为取消。"
                ),
                "base_updated_at": _as_utc(schedule.updated_at),
            }
        )
    return items


async def _extraction_context(
    db: AsyncSession,
    user: User,
    *,
    text: str,
    timezone: str,
    pinned: Matter | None,
) -> tuple[dict, dict[str, list[dict]]]:
    query = select(Matter).where(
        Matter.user_id == user.user_id,
        Matter.deleted_at.is_(None),
        Matter.status.in_(("active", "waiting")),
    )
    if pinned is not None:
        query = query.where(Matter.matter_id == pinned.matter_id)
    matters = list((await db.scalars(query.order_by(Matter.updated_at.desc()).limit(30))).all())
    todos: dict[str, list[dict]] = {}
    if matters:
        rows = (
            await db.scalars(
                select(MatterTodo).where(
                    MatterTodo.matter_id.in_([matter.matter_id for matter in matters]),
                    MatterTodo.deleted_at.is_(None),
                )
            )
        ).all()
        for todo in rows:
            todos.setdefault(todo.matter_id, []).append(
                {"todo_id": todo.todo_id, "title": todo.title, "status": todo.status}
            )
    context = {
        "text": text,
        "now": datetime.now(UTC).isoformat(),
        "timezone": timezone,
        "pinned_matter_id": pinned.matter_id if pinned else None,
        "matters": [
            {
                "matter_id": matter.matter_id,
                "title": matter.title,
                "status": matter.status,
                "next_step": matter.next_step,
            }
            for matter in matters
        ],
        "matter_ids": [matter.matter_id for matter in matters],
        "todos": todos,
        "todo_ids": [item["todo_id"] for rows in todos.values() for item in rows],
        "schedule_coverage_complete": False,
    }
    return context, todos


INTAKE_RESULT_KEY = "unified_intake_result"


async def _intake_draft(
    db: AsyncSession, user: User, local_run_id: str
) -> MatterDraft | None:
    return await db.scalar(
        select(MatterDraft).where(
            MatterDraft.user_id == user.user_id,
            MatterDraft.ai_run_id == local_run_id,
        )
    )


async def _visible_intake_draft(
    db: AsyncSession, user: User, local_run_id: str
) -> MatterDraft | None:
    """Return a prior draft only if its matter and source scope still authorize it."""

    draft = await _intake_draft(db, user, local_run_id)
    if draft is None:
        return None
    try:
        return await _get_draft(db, user, draft.draft_id)
    except NotFoundError:
        return None


def _intake_resolution(run: NexusRun) -> dict:
    return dict((run.context_json or {}).get(INTAKE_RESULT_KEY) or {})


def _store_intake_resolution(
    run: NexusRun,
    *,
    outcome: str,
    intent: str = "matter",
    answer: str | None = None,
    clarify: str | None = None,
    pending_context: dict | None = None,
    matter_id: str | None = None,
    draft_id: str | None = None,
    parent_run_id: str | None = None,
) -> None:
    """Persist one server-owned unified result without duplicating chat rows."""

    context = dict(run.context_json or {})
    context[INTAKE_RESULT_KEY] = {
        "outcome": outcome,
        "intent": intent,
        "answer": answer,
        "clarify": clarify,
        "pending_context": _jsonable(pending_context or {}),
        "matter_id": matter_id,
        "draft_id": draft_id,
        "parent_run_id": parent_run_id or context.get("parent_run_id"),
    }
    run.context_json = context


def _resolved_outcome(run: NexusRun, resolution: dict, draft: MatterDraft | None) -> str:
    if run.status in ("pending", "running"):
        return "processing"
    if run.status == "unknown":
        return "unknown"
    if run.status == "failed":
        return "failed"
    if run.status == "cancelled":
        return "cancelled"
    saved = resolution.get("outcome")
    if saved in {
        "answer",
        "draft",
        "needs_clarification",
        "unknown",
        "failed",
        "cancelled",
    }:
        return saved
    if draft is not None:
        return "draft"
    return "unknown"


async def get_intake_result(
    db: AsyncSession, user: User, local_run_id: str
) -> dict:
    run = await db.scalar(
        select(NexusRun).where(
            NexusRun.local_run_id == local_run_id,
            NexusRun.user_id == user.user_id,
            NexusRun.purpose == matter_plan.PURPOSE,
        )
    )
    if run is None:
        raise NotFoundError("intake_result_not_found", "统一输入结果不存在。")
    return (await _project_history(db, user, [run]))[0]


async def _project_history(db, user, runs):
    """Project owned runs, loading current attachment drafts and legacy preview relations together."""
    legacy_ids = [r.local_run_id for r in runs if not (
        (r.context_json or {}).get('api_flow') or 'api_operations' in (r.context_json or {}))]
    attachment_draft_ids = {
        draft['draft_id'] for run in runs
        if (draft := ((run.context_json or {}).get('api_flow') or {}).get('attachment_draft'))
    }
    drafts = list(await db.scalars(select(MatterDraft).where(
        MatterDraft.user_id == user.user_id, or_(MatterDraft.ai_run_id.in_(legacy_ids),
                                                MatterDraft.draft_id.in_(attachment_draft_ids))
    ))) if legacy_ids or attachment_draft_ids else []
    by_run = {d.ai_run_id: d for d in drafts}
    by_draft = {d.draft_id: d for d in drafts}
    matter_ids = {d.matter_id or (d.result_json or {}).get('matter_id') for d in drafts}
    matter_ids.update(c.get('matter_id') for d in drafts for c in d.candidates_json or [] if isinstance(c, dict))
    schedule_ids = {d.base_schedule_id or (d.result_json or {}).get('schedule_id') for d in drafts}

    async def owned_rows(model, key, ids):
        """Fetch only owned referenced rows; omit empty IN queries."""
        ids = ids - {None}
        if not ids:
            return {}
        rows = await db.scalars(select(model).where(model.user_id == user.user_id, key.in_(ids)))
        return {getattr(row, key.key): row for row in rows}

    matters = await owned_rows(Matter, Matter.matter_id, matter_ids)
    schedules = await owned_rows(ScheduleEvent, ScheduleEvent.schedule_id, schedule_ids)
    sources = await owned_rows(ContentSource, ContentSource.source_id, {r.data_source_id for r in schedules.values()})
    def related_draft(run):
        """Resolve the latest prepared attachment draft or the legacy linked preview."""
        draft = ((run.context_json or {}).get('api_flow') or {}).get('attachment_draft')
        return by_draft.get(draft['draft_id']) if draft else by_run.get(run.local_run_id)

    return [_project_intake_run(r, related_draft(r), matters, schedules, sources) for r in runs]


def _project_intake_run(run, historical, matters, schedules, sources):
    """Apply lifecycle and source visibility to prefetched rows without issuing SQL."""
    if (run.context_json or {}).get('api_flow') or 'api_operations' in (run.context_json or {}):
        from assistant_api.services.operation_intake import response_for
        current = response_for(run)
        if historical and current.get('draft'):
            current['draft'] = _serialize_draft(historical)
            current['draft_id'] = historical.draft_id
            current['confirm_status'] = (
                'confirmed' if historical.status == 'confirmed'
                else 'unconfirmed' if historical.status == 'preview' else 'unknown')
        return {**current, 'request_text': (run.context_json or {}).get('text', ''),
                'created_at': run.created_at, 'completed_at': run.completed_at}
    draft = historical
    resolution = _intake_resolution(run)
    confirm_status = ("confirmed" if historical.status == "confirmed" else "unconfirmed") if historical else "unknown"
    target_id = (historical.matter_id or (historical.result_json or {}).get("matter_id")) if historical else None
    target = matters.get(target_id)
    lifecycle = None
    title = None
    candidates = None
    if target_id:
        lifecycle = "deleted" if not target or target.deleted_at or target.status == "deleted" else "archived" if target.status == "archived" else "active"
        title = target.title if lifecycle in ("active", "archived") else None
        if not target or target.deleted_at:
            draft = None
    if historical:
        schedule_id = historical.base_schedule_id or (historical.result_json or {}).get("schedule_id")
        schedule = schedules.get(schedule_id)
        if schedule_id and (not schedule or schedule.deleted_at):
            draft = None
        if schedule and schedule.data_source_id:
            source = sources.get(schedule.data_source_id)
            if not source or not source.assistant_enabled:
                lifecycle, title, draft = "source_revoked", None, None
        if historical.candidates_json:
            candidates = [c for c in historical.candidates_json if isinstance(c, dict)
                          and (m := matters.get(c.get("matter_id"))) and not m.deleted_at and m.status in ("active", "waiting")]
            if (historical.payload_json or {}).get("requires_choice") and not candidates:
                draft = None
    outcome = _resolved_outcome(run, resolution, draft)
    inaccessible_draft = resolution.get("outcome") == "draft" and draft is None
    # Historical confirmation survives lifecycle changes; never serialize a
    # revoked/deleted draft's body merely to prove that it was confirmed.
    if historical:
        outcome = "draft"
    elif inaccessible_draft:
        outcome = "unknown"
    context = run.context_json or {}
    from assistant_api.services.intake_replies import reply_metadata

    return {
        **reply_metadata(run, {"outcome": outcome, "clarify": resolution.get("clarify")}),
        "local_run_id": run.local_run_id,
        "parent_run_id": context.get("parent_run_id"),
        "request_text": "历史操作" if lifecycle in ("deleted", "source_revoked") else context.get("text") or "",
        "confirm_status": confirm_status,
        "target_lifecycle": lifecycle,
        "target_title": title,
        "history_target_id": target_id if lifecycle in ("active", "archived") else None,
        "intent": resolution.get("intent") or "matter",
        "outcome": outcome,
        "status": run.status,
        "answer": resolution.get("answer") if outcome == "answer" else None,
        "clarify": (
            None
            if inaccessible_draft
            else resolution.get("clarify")
            if outcome == "needs_clarification"
            else None
        ),
        "pending_context": (
            {} if inaccessible_draft else resolution.get("pending_context") or {}
        ),
        "matter_id": (
            None
            if inaccessible_draft
            else resolution.get("matter_id") or (draft.matter_id if draft else None)
        ),
        "draft_id": draft.draft_id if draft else None,
        "draft": (
            _serialize_draft(
                draft,
                candidates=candidates,
            )
            if draft
            else None
        ),
        "created_at": run.created_at,
        "completed_at": run.completed_at,
    }


async def list_intake_results(
    db: AsyncSession, user: User, *, limit: int = 20
) -> list[dict]:
    runs = (
        await db.scalars(
            select(NexusRun)
            .where(
                NexusRun.user_id == user.user_id,
                NexusRun.purpose == matter_plan.PURPOSE,
                NexusRun.context_json["api_internal"].as_boolean().is_not(True),
            )
            .order_by(NexusRun.created_at.desc())
            .limit(limit)
        )
    ).all()
    return await _project_history(db, user, runs)


async def _continuation_context(
    db: AsyncSession, user: User, local_run_id: str
) -> dict:
    """Return only the structured prior operation needed for one follow-up."""

    parent = await db.scalar(
        select(NexusRun).where(
            NexusRun.local_run_id == local_run_id,
            NexusRun.user_id == user.user_id,
            NexusRun.purpose == matter_plan.PURPOSE,
        )
    )
    if parent is None:
        raise NotFoundError("intake_result_not_found", "原输入操作不存在。")
    draft = await _intake_draft(db, user, parent.local_run_id)
    resolution = _intake_resolution(parent)
    outcome = _resolved_outcome(parent, resolution, draft)
    if outcome in {"processing", "unknown", "failed", "cancelled"}:
        raise ConflictError(
            "continuation_not_ready",
            "原输入操作尚未得到可用结果，不能接续补充。",
        )
    if outcome == "answer":
        raise ConflictError(
            "continuation_external_context_required",
            "接续普通回答需要把上一轮问答发送给模型；当前仅完成本地保存，未获得这项外发授权。",
        )
    if draft is not None:
        if draft.status != "preview":
            raise ConflictError(
                "continuation_parent_changed",
                "原预览已确认或取消，请基于当前正式安排重新整理。",
            )
        if draft.matter_id:
            matter = await db.scalar(
                select(Matter).where(
                    Matter.matter_id == draft.matter_id,
                    Matter.user_id == user.user_id,
                    Matter.deleted_at.is_(None),
                )
            )
            if matter is None or matter.status == "archived":
                raise ConflictError(
                    "continuation_parent_changed",
                    "原预览关联的事项已删除或归档，不能继续使用旧预览。",
                )
        if draft.base_schedule_id:
            schedule = await db.scalar(
                select(ScheduleEvent).where(
                    ScheduleEvent.schedule_id == draft.base_schedule_id,
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
            )
            if schedule is None:
                raise ConflictError(
                    "continuation_parent_changed",
                    "原预览关联的日程已删除，不能再沿用旧预览。",
                )
            if schedule.data_source_id is not None:
                authorized = await db.scalar(
                    select(ContentSource.source_id).where(
                        ContentSource.source_id == schedule.data_source_id,
                        ContentSource.user_id == user.user_id,
                        ContentSource.assistant_enabled.is_(True),
                    )
                )
                if authorized is None:
                    raise ConflictError(
                        "continuation_parent_changed",
                        "原预览关联的资料来源已撤权，不能再沿用旧预览。",
                    )
    draft_payload = {}
    if draft is not None:
        source = draft.payload_json or {}
        draft_payload = {
            key: source.get(key)
            for key in (
                "draft_id",
                "kind",
                "matter_id",
                "requires_choice",
                "title",
                "goal",
                "changes_note",
                "next_step",
                "schedule",
                "todos",
                "complete_todo_ids",
                "candidates",
            )
            if source.get(key) is not None
        }
        draft_payload["draft_id"] = draft.draft_id
        if draft.candidates_json:
            draft_payload["candidates"] = draft.candidates_json
    return {
        "parent_run_id": parent.local_run_id,
        "outcome": outcome,
        "draft_version": draft.version if draft else None,
        "base_schedule_id": draft.base_schedule_id if draft else None,
        "matter_id": resolution.get("matter_id") or (draft.matter_id if draft else None),
        "missing_information": (
            resolution.get("pending_context") or {}
        ).get("missing_information", []),
        "pending_context": resolution.get("pending_context") or {},
        "draft": draft_payload,
    }


def _model_continuation_context(continuation: dict | None) -> dict | None:
    """Project only the current operation fields needed by the external model."""

    if continuation is None:
        return None
    draft = continuation.get("draft") or {}
    return {
        "outcome": continuation.get("outcome"),
        "missing_information": continuation.get("missing_information") or [],
        "matter_id": continuation.get("matter_id"),
        "draft": {
            key: draft.get(key)
            for key in ("kind", "title", "goal", "changes_note", "next_step")
            if draft.get(key) is not None
        },
    }


async def intake(
    db: AsyncSession,
    client: NexusPilotClient,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    runtime: CommuteRuntime,
    *,
    user: User,
    text: str,
    idempotency_key: str,
    matter_id: str | None = None,
    continuation_run_id: str | None = None,
    memory_disclosures: list[dict] | None = None,
) -> dict:
    pinned = await _get_matter(db, user, matter_id) if matter_id else None
    if pinned is not None and pinned.status in ("archived", "deleted"):
        raise ConflictError("matter_not_active", "该事项已归档，不能继续补充进展。")

    run_key = f"matter-intake:{idempotency_key}"
    existing_run = await db.scalar(
        select(NexusRun).where(
            NexusRun.user_id == user.user_id,
            NexusRun.idempotency_key == run_key,
        )
    )
    if existing_run is not None and existing_run.purpose not in (None, matter_plan.PURPOSE):
        raise ConflictError(
            "idempotency_key_reused", "该幂等键已用于其他类型的请求。"
        )

    context: dict | None = None
    run: NexusRun | None = None
    continuation: dict | None = None
    replayed = False
    if existing_run is not None and existing_run.context_json:
        stored = dict(existing_run.context_json)
        if stored.get("text") != text or stored.get("pinned_matter_id") != (
            pinned.matter_id if pinned else None
        ) or stored.get("parent_run_id") != continuation_run_id:
            raise ConflictError(
                "idempotency_key_reused", "该幂等键已用于另一句话或另一事项。"
            )
        if stored.get("memory_disclosures", []) != (memory_disclosures or []):
            raise ConflictError("idempotency_conflict", "不能更改同一请求的记忆授权。")
        context = stored
        continuation = stored.get("continuation_context")
        run = existing_run
        replayed = True

    if run is None:
        continuation = (
            await _continuation_context(db, user, continuation_run_id)
            if continuation_run_id
            else None
        )
        timezone = await user_timezone(db, user, settings.matter_default_timezone)
        context, _ = await _extraction_context(
            db, user, text=text, timezone=timezone, pinned=pinned
        )
        context["memory_disclosures"] = memory_disclosures or []
        if continuation is not None:
            context["parent_run_id"] = continuation["parent_run_id"]
            context["continuation_context"] = _model_continuation_context(
                continuation
            )
        run, replayed = await run_service.create_ai_task(
            db,
            user=user,
            purpose=matter_plan.PURPOSE,
            trigger="chat",
            idempotency_key=run_key,
            context=context,
            business_ref=(
                pinned.matter_id
                if pinned
                else continuation.get("matter_id")
                if continuation
                else None
            ),
        )
        if run.context_json is None:
            run.context_json = context
            await db.commit()

    existing = await db.scalar(
        select(MatterDraft).where(
            MatterDraft.user_id == user.user_id,
            MatterDraft.ai_run_id == run.local_run_id,
        )
    )
    if existing is not None:
        _store_intake_resolution(
            run,
            outcome="draft",
            matter_id=existing.matter_id,
            draft_id=existing.draft_id,
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        result = await get_intake_result(db, user, run.local_run_id)
        result["replayed"] = True
        return result

    if run.status not in run_service.TERMINAL_STATUSES:
        if replayed:
            run = await run_service.resume_ai_task(
                db, client, settings, session_factory, user=user, row=run
            )
        else:
            run = await run_service.launch_ai_task(
                db, client, settings, session_factory, user=user, row=run
            )
        if run.status not in run_service.TERMINAL_STATUSES:
            run, timed_out = await run_service.wait_terminal(
                db,
                client,
                user=user,
                row=run,
                timeout_seconds=settings.matter_ai_timeout_seconds,
            )
            if timed_out and run.status not in run_service.TERMINAL_STATUSES:
                error = AssistantError(
                    "matter_ai_timeout",
                    "事项整理超时。可用同一 idempotency_key 重试，或用 GET /matters/drafts 找回已生成的预览。",
                    504,
                )
                error.retryable = True
                raise error
    if run.status == "unknown":
        error = AssistantError(
            "matter_ai_unknown", "事项整理结果未知，请用同一幂等键重试。", 504
        )
        error.retryable = True
        raise error
    if run.status != "succeeded":
        raise AssistantError("matter_ai_failed", "事项整理失败，请稍后重试。", 502)

    assert context is not None
    try:
        parsed = matter_plan.SPEC.validate_result(
            run_service.answer_text(run), context
        )
    except ai_tasks.AiTaskResultRejected as exc:
        _store_intake_resolution(
            run,
            outcome="failed",
            clarify=None,
            pending_context={"error": f"整理结果未通过校验：{exc.reason}"},
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        raise InvalidRequestError(
            "matter_extraction_invalid", f"整理结果未通过校验：{exc.reason}"
        ) from None

    if pinned is None and len(context.get("matters", [])) > 1 and re.search(r"^(?:把)?(?:时间|它的时间|这个时间).*(?:推迟|提前|改)", text.strip()):
        names = [item['title'] for item in context['matters']]
        _store_intake_resolution(run, outcome="needs_clarification", clarify="请先选择要调整的事项：" + "、".join(names), pending_context={"matter_candidates":context['matters']})
        await db.commit()
        return await get_intake_result(db,user,run.local_run_id)
    if parsed.get("commute_update"):
        from assistant_api.services import commute_lifecycle
        draft = await commute_lifecycle.revision_draft(db, runtime, settings, user, run, parsed, text)
        _store_intake_resolution(run, outcome="draft", draft_id=draft.draft_id, matter_id=draft.matter_id)
        await db.commit()
        return await get_intake_result(db, user, run.local_run_id)
    if parsed.get("commute"):
        from assistant_api.services import commute_bundle
        draft = await commute_bundle.create_draft(db, runtime, settings, user, run, parsed, text)
        _store_intake_resolution(run, outcome="draft", draft_id=draft.draft_id)
        await db.commit()
        return await get_intake_result(db, user, run.local_run_id)

    if parsed.get("requires_clarification"):
        _store_intake_resolution(
            run,
            outcome="needs_clarification",
            clarify=parsed.get("clarify"),
            pending_context=parsed.get("pending_context"),
            matter_id=parsed.get("matter_id"),
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        result = await get_intake_result(db, user, run.local_run_id)
        result["replayed"] = replayed
        return result
    if parsed.get("intent") == "question":
        # One model run answers the question here; no draft and no second run.
        _store_intake_resolution(
            run,
            outcome="answer",
            intent="question",
            answer=parsed.get("answer"),
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        result = await get_intake_result(db, user, run.local_run_id)
        result["replayed"] = replayed
        return result
    if parsed.get("intent") == "unclear":
        _store_intake_resolution(
            run,
            outcome="needs_clarification",
            clarify=parsed.get("clarify")
            or "这句话还不足以形成事项，请补充目标、时间或要办的事。",
            pending_context=parsed.get("pending_context"),
            matter_id=continuation.get("matter_id") if continuation else None,
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        result = await get_intake_result(db, user, run.local_run_id)
        result["replayed"] = replayed
        return result

    timezone = context["timezone"]
    target: Matter | None = pinned
    candidates: list[dict] = []
    requires_choice = False
    if target is None and parsed["matter_id"]:
        target = await _get_matter(db, user, parsed["matter_id"])
    if target is None and parsed["candidate_matter_ids"]:
        matched = [
            await _get_matter(db, user, candidate)
            for candidate in parsed["candidate_matter_ids"][:5]
        ]
        candidates = await _serialize_matters(db, matched)
        requires_choice = True
        parsed["kind"] = "update"
    if target is None and parsed["kind"] == "create":
        matched, ambiguous = await _match_active_matter(db, user, parsed["title"] or "")
        if matched is not None:
            target = matched
            parsed["kind"] = "update"
        elif ambiguous:
            candidates = await _serialize_matters(db, ambiguous)
            requires_choice = True
            parsed["kind"] = "update"
    if target is None and continuation and continuation.get("matter_id"):
        target = await _get_matter(db, user, continuation["matter_id"])
        parsed["kind"] = "update"

    if target is None and (
        parsed.get("matter_action") == "archive" or parsed.get("cancel_reminders")
    ):
        clarify_text = "请先明确要暂停或停止提醒的事项。"
        _store_intake_resolution(
            run,
            outcome="needs_clarification",
            clarify=clarify_text,
            pending_context={
                "missing_information": [clarify_text],
                "pending": {
                    "title": parsed.get("title"),
                    "goal": parsed.get("goal"),
                },
            },
            parent_run_id=continuation_run_id,
        )
        await db.commit()
        result = await get_intake_result(db, user, run.local_run_id)
        result["replayed"] = replayed
        return result

    allowed_todos: set[str] = set()
    if target is not None:
        rows = (
            await db.scalars(
                select(MatterTodo).where(
                    MatterTodo.matter_id == target.matter_id,
                    MatterTodo.deleted_at.is_(None),
                )
            )
        ).all()
        allowed_todos = {row.todo_id for row in rows}
    parsed["complete_todo_ids"] = [
        todo_id for todo_id in parsed["complete_todo_ids"] if todo_id in allowed_todos
    ]

    now = datetime.now(UTC)
    reminder_cancellations = []
    reminder_todo_ids: set[str] | None = None
    cancellation_reason = "用户明确要求停止提醒"
    if target is not None and parsed.get("cancel_reminders"):
        if (
            parsed.get("matter_action") != "archive"
            and parsed.get("complete_todo_ids")
        ):
            reminder_todo_ids = set(parsed["complete_todo_ids"])
            cancellation_reason = "关联待办已完成"
    elif target is not None and parsed.get("complete_todo_ids"):
        reminder_todo_ids = set(parsed["complete_todo_ids"])
        cancellation_reason = "关联待办已完成"
    if target is not None and (
        parsed.get("cancel_reminders") or reminder_todo_ids is not None
    ):
        reminder_query = select(Reminder).where(
            Reminder.user_id == user.user_id,
            Reminder.matter_id == target.matter_id,
            Reminder.status == "pending",
            Reminder.trigger_at > now,
            Reminder.deleted_at.is_(None),
        )
        if reminder_todo_ids is not None:
            reminder_query = reminder_query.where(
                Reminder.todo_id.in_(reminder_todo_ids)
            )
        pending_reminders = (
            await db.scalars(reminder_query.order_by(Reminder.trigger_at))
        ).all()
        reminder_cancellations = [
            {
                "reminder_id": reminder.reminder_id,
                "title": reminder.title,
                "trigger_at": reminder.trigger_at,
                "base_updated_at": reminder.updated_at,
                "reason": cancellation_reason,
            }
            for reminder in pending_reminders
        ]

    schedule_cancellations = []
    if (
        target is not None
        and parsed.get("matter_action") == "archive"
        and parsed.get("cancel_reminders")
    ):
        schedule_cancellations = await _schedule_cancellation_items(
            db, user, target, now=now
        )

    related_schedules = list(parsed.get("related_schedules") or [])
    existing_matches = await _matching_schedules(db, user, text=text)
    proposed_schedule_id = (parsed.get("schedule") or {}).get("schedule_id")
    related_ids = {
        item.get("schedule_id")
        for item in related_schedules
        if item.get("schedule_id")
    }
    for schedule in existing_matches:
        if schedule.schedule_id == proposed_schedule_id or schedule.schedule_id in related_ids:
            continue
        related_schedules = [
            item
            for item in related_schedules
            if not (
                item.get("kind") == "unverified"
                and item.get("starts_at")
                and _parse_dt(item["starts_at"]) == _as_utc(schedule.starts_at)
                and _schedule_text_score(
                    schedule,
                    f"{item.get('title') or ''} {item.get('location') or ''}",
                )
                > 0
            )
        ]
        related_schedules.append(
            {
                "kind": "existing",
                "schedule_id": schedule.schedule_id,
                "matter_id": schedule.matter_id,
                "title": schedule.title,
                "starts_at": _as_utc(schedule.starts_at),
                "ends_at": _as_utc(schedule.ends_at),
                "location": schedule.location,
                "latitude": schedule.latitude,
                "longitude": schedule.longitude,
                "coordinate_system": schedule.coordinate_system,
                "location_city": schedule.location_city,
                "location_address": schedule.location_address,
                "location_source": schedule.location_source,
                "location_external_id": schedule.location_external_id,
            }
        )

    payload = {
        "kind": "update" if (target is not None or requires_choice) else "create",
        "matter_id": target.matter_id if target else None,
        "requires_choice": requires_choice,
        "title": parsed["title"] or (target.title if target else None),
        "goal": parsed["goal"] or (target.goal if target else ""),
        "changes_note": parsed["changes_note"],
        "next_step": parsed["next_step"] or (target.next_step if target else None),
        "schedule": parsed["schedule"],
        "related_schedules": related_schedules,
        "todos": parsed["todos"],
        "complete_todo_ids": parsed["complete_todo_ids"],
        "matter_action": parsed.get("matter_action") or "none",
        "proposed_status": (
            "archived" if parsed.get("matter_action") == "archive" else None
        ),
        "cancel_reminders": bool(parsed.get("cancel_reminders")),
        "reminder_cancellations": reminder_cancellations,
        "schedule_cancellations": schedule_cancellations,
        "source_text": text,
        "analysis": {
            "ai_run_id": run.local_run_id,
            "confidence": parsed["confidence"],
            "dropped_complete_todo_ids": parsed["dropped_complete_todo_ids"],
        },
    }

    if target is not None and payload.get("proposed_status") == "archived":
        from assistant_api.services import commute_lifecycle
        payload["commute_plan_cancellations"] = [{"plan_id":p.plan_id,"name":p.name,"revision":p.revision} for p in await commute_lifecycle.active_plans(db,user,target.matter_id)]

    base_schedule = None
    if target is not None and payload["schedule"] is not None:
        schedules = list(
            (
                await db.scalars(
                    select(ScheduleEvent).where(
                        ScheduleEvent.matter_id == target.matter_id,
                        ScheduleEvent.deleted_at.is_(None),
                    )
                )
            ).all()
        )
        future = [
            row
            for row in schedules
            if ensure_aware(row.starts_at) >= datetime.now(UTC) - timedelta(hours=1)
        ]
        if continuation and continuation.get("base_schedule_id"):
            base_schedule = next(
                (
                    row
                    for row in future
                    if row.schedule_id == continuation["base_schedule_id"]
                ),
                None,
            )
            if base_schedule is None:
                raise ConflictError(
                    "continuation_parent_changed",
                    "原预览关联的日程已变化，请重新整理。",
                )
        match_text = " ".join(
            part
            for part in (
                text,
                payload["schedule"].get("title"),
                payload["schedule"].get("location"),
            )
            if part
        )
        scored = [
            row for row in future if _schedule_text_score(row, match_text) > 0
        ]
        if base_schedule is not None:
            pass
        elif len(scored) == 1:
            base_schedule = scored[0]
        elif len(future) == 1:
            base_schedule = future[0]
        elif payload["kind"] == "update" and len(future) > 1:
            clarify_text = "目标事项有多条安排，请说明要修改哪一条。"
            _store_intake_resolution(
                run,
                outcome="needs_clarification",
                clarify=clarify_text,
                pending_context={
                    "missing_information": ["要修改的日程"],
                    "schedule_candidates": [
                        {
                            "schedule_id": row.schedule_id,
                            "title": row.title,
                            "starts_at": _as_utc(row.starts_at),
                            "ends_at": _as_utc(row.ends_at),
                            "location": row.location,
                        }
                        for row in future[:8]
                    ],
                },
                matter_id=target.matter_id,
                parent_run_id=continuation_run_id,
            )
            await db.commit()
            result = await get_intake_result(db, user, run.local_run_id)
            result["replayed"] = replayed
            return result
        if base_schedule is not None:
            payload["schedule"]["schedule_id"] = base_schedule.schedule_id
            payload["related_schedules"] = [
                item
                for item in payload["related_schedules"]
                if item.get("schedule_id") != base_schedule.schedule_id
            ]

    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        payload,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(payload["schedule"] or {}).get("schedule_id"),
    )
    payload = _jsonable(payload)
    payload["action_plan"] = _jsonable(_build_action_plan(payload))
    draft = MatterDraft(
        user_id=user.user_id,
        kind=payload["kind"],
        matter_id=target.matter_id if target else None,
        status="preview",
        version=1,
        payload_json=payload,
        conflict_json=_jsonable(conflict) if conflict else None,
        candidates_json=_jsonable(candidates) if candidates else None,
        base_matter_version=target.version if target else None,
        base_schedule_id=base_schedule.schedule_id if base_schedule else None,
        base_schedule_updated_at=base_schedule.updated_at if base_schedule else None,
        ai_run_id=run.local_run_id,
    )
    if continuation and continuation.get("draft"):
        parent_draft_id = (continuation.get("draft") or {}).get("draft_id")
        if parent_draft_id:
            cancelled_parent = await db.execute(
                update(MatterDraft)
                .where(
                    MatterDraft.draft_id == parent_draft_id,
                    MatterDraft.user_id == user.user_id,
                    MatterDraft.status == "preview",
                    MatterDraft.version == continuation.get("draft_version"),
                )
                .values(status="cancelled", cancelled_at=datetime.now(UTC))
            )
            if cancelled_parent.rowcount != 1:
                await db.rollback()
                raise ConflictError(
                    "continuation_parent_changed",
                    "原预览已被确认、取消或修改，请基于当前状态重新整理。",
                )
    db.add(draft)
    await db.commit()
    await db.refresh(draft)
    _store_intake_resolution(
        run,
        outcome="draft",
        matter_id=draft.matter_id,
        draft_id=draft.draft_id,
        parent_run_id=continuation_run_id,
    )
    await db.commit()
    result = await get_intake_result(db, user, run.local_run_id)
    result["replayed"] = replayed
    return result


async def list_drafts(
    db: AsyncSession,
    user: User,
    *,
    status: str | None = None,
    matter_id: str | None = None,
    limit: int = 20,
) -> list[dict]:
    deleted_matters = select(Matter.matter_id).where(
        Matter.user_id == user.user_id, Matter.deleted_at.is_not(None)
    )
    query = select(MatterDraft).where(
        MatterDraft.user_id == user.user_id,
        or_(
            MatterDraft.matter_id.is_(None),
            MatterDraft.matter_id.notin_(deleted_matters),
        ),
    )
    if status is not None:
        query = query.where(MatterDraft.status == status)
    if matter_id is not None:
        query = query.where(MatterDraft.matter_id == matter_id)
    rows = (
        await db.scalars(query.order_by(MatterDraft.updated_at.desc()).limit(limit))
    ).all()
    visible = []
    for row in rows:
        try:
            checked = await _get_draft(db, user, row.draft_id)
        except NotFoundError:
            continue
        visible.append(
            _serialize_draft(
                checked,
                candidates=await _visible_draft_candidates(db, user, checked),
            )
        )
    return visible


async def get_draft(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    draft_id: str,
) -> dict:
    draft = await _get_draft(db, user, draft_id)
    if draft.matter_id:
        owner = await db.scalar(
            select(Matter).where(
                Matter.matter_id == draft.matter_id,
                Matter.user_id == user.user_id,
            )
        )
        if owner is None or owner.deleted_at is not None:
            raise NotFoundError("draft_not_found", "变更预览不存在。")
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    payload = draft.payload_json or {}
    if draft.status == "preview" and payload.get("schedule"):
        adjusted = None
        adjustment = payload.get("previous_adjustment")
        if adjustment and payload.get("selected_option") == "B":
            target = await db.scalar(
                select(ScheduleEvent).where(
                    ScheduleEvent.schedule_id == adjustment.get("schedule_id"),
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
            )
            if target is not None:
                delta = timedelta(seconds=int(adjustment.get("shift_seconds") or 0))
                adjusted = {
                    target.schedule_id: (
                        ensure_aware(target.starts_at) + delta,
                        (ensure_aware(target.ends_at) + delta)
                        if target.ends_at
                        else None,
                    )
                }
        conflict = await _conflict_for_payload(
            db,
            runtime,
            user,
            payload,
            settings=settings,
            timezone=timezone,
            exclude_schedule_id=payload["schedule"].get("schedule_id"),
            adjusted=adjusted,
        )
        draft.conflict_json = _jsonable(conflict) if conflict else None
        await db.commit()
        await db.refresh(draft)
    return _serialize_draft(
        draft,
        candidates=await _visible_draft_candidates(db, user, draft),
    )


async def select_matter(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    draft_id: str,
    payload: schemas.DraftSelectMatterRequest,
) -> dict:
    draft = await _get_draft(db, user, draft_id)
    if draft.status != "preview":
        raise ConflictError("draft_not_editable", "该预览已确认或已取消。")
    if draft.version != payload.expected_version:
        raise ConflictError("preview_stale", "预览已更新，请刷新后再选。")
    candidate_ids = {
        candidate["matter_id"] for candidate in (draft.candidates_json or [])
    }
    if payload.matter_id not in candidate_ids:
        raise InvalidRequestError(
            "matter_choice_required", "请选择预览中列出的候选事项。"
        )
    matter = await _get_matter(db, user, payload.matter_id)
    if matter.status not in ("active", "waiting"):
        raise ConflictError("matter_not_active", "该事项当前不可接续。")
    source = (
        draft.option_base_json
        if draft.option_base_json is not None
        else draft.payload_json or {}
    )
    body = deepcopy(source)
    body["matter_id"] = matter.matter_id
    body["requires_choice"] = False
    body["kind"] = "update"
    # A previously chosen adjustment was computed for the old candidate; it
    # must not survive this re-binding.
    body.pop("selected_option", None)
    body.pop("previous_adjustment", None)
    body.pop("affected", None)
    draft.option_base_json = None
    draft.base_matter_version = matter.version
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    schedule = body.get("schedule")
    if schedule and not schedule.get("schedule_id"):
        rows = list(
            (
                await db.scalars(
                    select(ScheduleEvent).where(
                        ScheduleEvent.matter_id == matter.matter_id,
                        ScheduleEvent.user_id == user.user_id,
                        ScheduleEvent.deleted_at.is_(None),
                    )
                )
            ).all()
        )
        future = [
            row
            for row in rows
            if ensure_aware(row.starts_at) >= datetime.now(UTC) - timedelta(hours=1)
        ]
        if len(future) == 1:
            schedule["schedule_id"] = future[0].schedule_id
            draft.base_schedule_id = future[0].schedule_id
            draft.base_schedule_updated_at = future[0].updated_at
    draft.payload_json = _jsonable(body)
    draft.version += 1
    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        body,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(schedule or {}).get("schedule_id"),
    )
    draft.conflict_json = _jsonable(conflict) if conflict else None
    await db.commit()
    await db.refresh(draft)
    return _serialize_draft(draft)


async def apply_option(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    draft_id: str,
    payload: schemas.DraftOptionRequest,
) -> dict:
    draft = await _get_draft(db, user, draft_id)
    if draft.status != "preview":
        raise ConflictError("draft_not_editable", "该预览已确认或已取消。")
    if draft.version != payload.expected_version:
        raise ConflictError("preview_stale", "预览已更新，请刷新后再选。")
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    if draft.base_schedule_id:
        base_schedule = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == draft.base_schedule_id,
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.deleted_at.is_(None),
            )
        )
        if base_schedule is None or (
            draft.base_schedule_updated_at is not None
            and ensure_aware(base_schedule.updated_at)
            != ensure_aware(draft.base_schedule_updated_at)
        ):
            raise ConflictError(
                "schedule_changed", "关联日程已变化，请重新读取预览后再选。"
            )

    # Every selection is rebuilt from the same preview baseline. This prevents
    # B -> A from keeping B's neighbour shift, and makes A -> A idempotent.
    if draft.option_base_json is not None:
        base = _option_baseline(draft.option_base_json)
    else:
        base = _option_baseline(draft.payload_json or {})
        draft.option_base_json = _jsonable(base)
    body = deepcopy(base)

    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        base,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(base.get("schedule") or {}).get("schedule_id"),
    )
    options = {option["option_id"]: option for option in (conflict or {}).get("options", [])}
    option = options.get(payload.option_id)
    if option is None:
        raise InvalidRequestError(
            "option_not_available", "当前预览没有这个调整方案，请重新计算冲突。"
        )
    if option.get("executable") is False:
        raise InvalidRequestError(
            "option_not_executable",
            option.get("unavailable_reason") or "当前方案不能完整执行，请选择其他方案。",
        )

    adjusted: dict[str, tuple[datetime, datetime | None]] = {}
    if payload.option_id == "A":
        schedule = body.get("schedule")
        if not schedule:
            raise InvalidRequestError("option_not_applicable", "当前预览没有可调整的日程。")
        shift = timedelta(seconds=int(option.get("shift_seconds") or 0))
        start = _parse_dt(schedule["starts_at"], timezone)
        end = _parse_dt(schedule.get("ends_at"), timezone)
        schedule["starts_at"] = _jsonable(start + shift)
        schedule["ends_at"] = _jsonable(end + shift) if end else None
        body.pop("previous_adjustment", None)
        body["affected"] = []
    elif payload.option_id == "B":
        target_id = option.get("target_schedule_id")
        if not target_id:
            raise InvalidRequestError("option_not_applicable", "该方案没有可调整的相邻日程。")
        target = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == target_id,
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.deleted_at.is_(None),
            )
        )
        if target is None:
            raise NotFoundError("schedule_not_found", "需要调整的日程不存在。")
        if not can_edit_schedule(target.source, target.data_source_id):
            raise InvalidRequestError(
                "option_not_executable",
                "需要调整的相邻日程来自只读副本，不能在应用内修改。",
            )
        delta = timedelta(seconds=int(option.get("shift_seconds") or 0))
        target_matter = (
            await db.scalar(
                select(Matter).where(
                    Matter.matter_id == target.matter_id,
                    Matter.user_id == user.user_id,
                )
            )
            if target.matter_id
            else None
        )
        body["previous_adjustment"] = {
            "schedule_id": target.schedule_id,
            "matter_id": target.matter_id,
            "matter_title": target_matter.title if target_matter else None,
            "title": target.title,
            "before_starts_at": _jsonable(target.starts_at),
            "before_ends_at": _jsonable(target.ends_at) if target.ends_at else None,
            "after_starts_at": _jsonable(ensure_aware(target.starts_at) + delta),
            "after_ends_at": (
                _jsonable(ensure_aware(target.ends_at) + delta)
                if target.ends_at
                else None
            ),
            "shift_seconds": int(option.get("shift_seconds") or 0),
            "base_updated_at": _jsonable(target.updated_at),
        }
        body["affected"] = [
            {
                "type": "schedule",
                "matter_id": target.matter_id,
                "matter_title": target_matter.title if target_matter else None,
                "schedule_id": target.schedule_id,
                "title": target.title,
                "source": target.source,
                "before_starts_at": _jsonable(target.starts_at),
                "before_ends_at": _jsonable(target.ends_at) if target.ends_at else None,
                "after_starts_at": _jsonable(ensure_aware(target.starts_at) + delta),
                "after_ends_at": (
                    _jsonable(ensure_aware(target.ends_at) + delta)
                    if target.ends_at
                    else None
                ),
            }
        ]
        adjusted[target.schedule_id] = (
            ensure_aware(target.starts_at) + delta,
            (ensure_aware(target.ends_at) + delta) if target.ends_at else None,
        )
        todo_title = option.get("creates_todo")
        if todo_title:
            titles = {item.get("title") for item in body.get("todos") or []}
            if todo_title not in titles:
                body.setdefault("todos", []).append(
                    {"todo_id": None, "title": todo_title, "due_at": None,
                     "reminder_at": None, "status": "open"}
                )
    else:
        body.pop("previous_adjustment", None)
        body["affected"] = []

    body["selected_option"] = payload.option_id
    body["communication_draft"] = _communication_draft(
        body, payload.option_id, timezone
    )
    body["action_plan"] = _jsonable(_build_action_plan(body))
    draft.payload_json = _jsonable(body)
    draft.version += 1
    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        body,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(body.get("schedule") or {}).get("schedule_id"),
        adjusted=adjusted or None,
    )
    draft.conflict_json = _jsonable(conflict) if conflict else None
    await db.commit()
    await db.refresh(draft)
    return _serialize_draft(draft)


async def patch_draft(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    draft_id: str,
    payload: schemas.DraftPatchRequest,
    *, execution_run_id=None,
) -> dict:
    """Patch provided fields and explicit memory reapplication, retaining identities and private provenance."""
    draft = await _get_draft(db, user, draft_id)
    if draft.status != "preview":
        raise ConflictError("draft_not_editable", "该预览已确认或已取消。")
    if draft.version != payload.expected_version:
        raise ConflictError("preview_stale", "预览已更新，请刷新后再改。")
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    source = (
        draft.option_base_json
        if draft.option_base_json is not None
        else draft.payload_json or {}
    )
    merged = deepcopy(source)
    from assistant_api.services import memory_applications
    changes, source_applications = await memory_applications.prepare_patch(db, user, draft, payload, source,
        execution_run_id=execution_run_id)

    for key in ("title", "goal", "changes_note", "next_step"):
        if key in changes:
            if key == "title" and changes[key] is None:
                continue
            merged[key] = changes[key]

    if "schedule" in changes:
        if changes["schedule"] is None:
            merged["schedule"] = None
        else:
            old = merged.get("schedule") or {}
            schedule = dict(changes["schedule"])
            if not schedule.get("schedule_id") and old.get("schedule_id"):
                schedule["schedule_id"] = old["schedule_id"]
            if schedule.get("ends_at") is not None:
                if _parse_dt(schedule["ends_at"], timezone) <= _parse_dt(
                    schedule["starts_at"], timezone
                ):
                    raise InvalidRequestError(
                        "schedule_time_order", "日程结束时间必须晚于开始时间。"
                    )
            schedule["starts_at"] = _parse_dt(schedule["starts_at"], timezone)
            schedule["ends_at"] = _parse_dt(schedule.get("ends_at"), timezone)
            if "reminder_at" in schedule:
                schedule["reminder_at"] = _parse_dt(schedule.get("reminder_at"), timezone)
            old_location = old.get("location")
            new_location = schedule.get("location")
            if new_location != old_location and None in (
                schedule.get("latitude"),
                schedule.get("longitude"),
            ):
                schedule["latitude"] = None
                schedule["longitude"] = None
                schedule["coordinate_system"] = "unknown"
                schedule["location_city"] = None
                schedule["location_address"] = None
                schedule["location_source"] = None
                schedule["location_external_id"] = None
            elif None in (schedule.get("latitude"), schedule.get("longitude")):
                schedule["coordinate_system"] = "unknown"
                schedule["location_address"] = None
                schedule["location_source"] = None
                schedule["location_external_id"] = None
            merged["schedule"] = schedule

    if "todos" in changes and changes["todos"] is not None:
        matter_ids = {draft.payload_json.get("matter_id")} if draft.payload_json else set()
        allowed = set()
        if draft.matter_id:
            matter_ids.add(draft.matter_id)
        if any(matter_ids):
            rows = (
                await db.scalars(
                    select(MatterTodo.todo_id).where(
                            MatterTodo.matter_id.in_([m for m in matter_ids if m]),
                            MatterTodo.deleted_at.is_(None),
                    )
                )
            ).all()
            allowed = set(rows)
        todos = []
        for item in changes["todos"]:
            todo = dict(item)
            todo["due_at"] = _parse_dt(todo.get("due_at"), timezone)
            todo["reminder_at"] = _parse_dt(todo.get("reminder_at"), timezone)
            if todo.get("todo_id") and todo["todo_id"] not in allowed:
                raise InvalidRequestError(
                    "todo_not_in_matter", "待办不属于该事项。"
                )
            todos.append(todo)
        merged["todos"] = todos

    if "complete_todo_ids" in changes and changes["complete_todo_ids"] is not None:
        allowed = set()
        target_id = (draft.payload_json or {}).get("matter_id") or draft.matter_id
        if target_id:
            allowed = set(
                (
                    await db.scalars(
                        select(MatterTodo.todo_id).where(
                            MatterTodo.matter_id == target_id,
                            MatterTodo.deleted_at.is_(None),
                        )
                    )
                ).all()
            )
        unknown = [todo_id for todo_id in changes["complete_todo_ids"] if todo_id not in allowed]
        if unknown:
            raise InvalidRequestError("todo_not_in_matter", "待办不属于该事项。")
        merged["complete_todo_ids"] = changes["complete_todo_ids"]

    if "cancel_schedule_ids" in changes and changes["cancel_schedule_ids"] is not None:
        requested = set(changes["cancel_schedule_ids"])
        options = {
            item.get("schedule_id"): item
            for item in merged.get("schedule_cancellations") or []
            if item.get("schedule_id")
        }
        unknown = sorted(requested - set(options))
        if unknown:
            raise InvalidRequestError(
                "schedule_not_in_stop_preview",
                "只能选择当前停止跟进预览中列出的未来日程。",
            )
        read_only = [
            schedule_id
            for schedule_id in requested
            if not options[schedule_id].get("cancellable")
        ]
        if read_only:
            raise InvalidRequestError(
                "schedule_not_editable",
                "手机导入的只读日程不能在应用内取消。",
            )
        # Explicitly saving a stop preview refreshes its cancellation baseline;
        # the refreshed dates remain visible before the separate confirmation.
        target = await _get_matter(db, user, draft.matter_id)
        refreshed = await _schedule_cancellation_items(db, user, target, now=datetime.now(UTC))
        for item in refreshed:
            item["selected"] = item["schedule_id"] in requested
        merged["schedule_cancellations"] = refreshed

    merged.pop("previous_adjustment", None)
    merged.pop("selected_option", None)
    merged.pop("affected", None)
    merged.pop("communication_draft", None)
    # A manual edit invalidates both the option baseline and the selection.
    draft.option_base_json = None
    schedule = merged.get("schedule")
    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        merged,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(schedule or {}).get("schedule_id"),
    )
    merged.setdefault('analysis', {})
    if source_applications:
        merged['analysis']['memory_application_envelope'] = memory_applications.pack(db, user, source_applications)
    else:
        merged['analysis'].pop('memory_application_envelope', None)
    draft.payload_json = _jsonable(merged)
    draft.payload_json["action_plan"] = _jsonable(_build_action_plan(merged))
    draft.version += 1
    draft.conflict_json = _jsonable(conflict) if conflict else None
    await db.commit()
    await db.refresh(draft)
    return _serialize_draft(draft)


async def validate_place_draft(
    db: AsyncSession,
    user: User,
    draft_id: str,
) -> MatterDraft:
    """Require a preview with a schedule before issuing or applying a place token."""

    draft = await _get_draft(db, user, draft_id)
    if draft.status != "preview":
        raise ConflictError("draft_not_editable", "该草稿当前不能再修改地点。")
    source = (
        draft.option_base_json
        if draft.option_base_json is not None
        else draft.payload_json or {}
    )
    if not (source or {}).get("schedule"):
        raise InvalidRequestError(
            "place_target_has_no_schedule", "该草稿没有可关联的日程。"
        )
    return draft


async def create_map_pick(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    *,
    draft_id: str,
    latitude: float,
    longitude: float,
    coordinate_system: str,
) -> dict:
    """Validate the target draft before one explicit reverse-geocode request."""

    from assistant_api.services import commute_places

    await validate_place_draft(db, user, draft_id)
    return await commute_places.map_pick_place(
        runtime,
        secret=settings.tool_callback_token.get_secret_value(),
        user_id=user.user_id,
        draft_id=draft_id,
        latitude=latitude,
        longitude=longitude,
        coordinate_system=coordinate_system,
    )


async def apply_place_selection(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    *,
    draft_id: str,
    selection_token: str,
    secret: str,
) -> dict:
    """Apply one server-signed place candidate to a preview, never a formal row."""

    from assistant_api.services.commute_places import verify_selection

    draft = await validate_place_draft(db, user, draft_id)
    source = (
        draft.option_base_json
        if draft.option_base_json is not None
        else draft.payload_json or {}
    )
    current = (source or {}).get("schedule")
    if not current:
        raise InvalidRequestError(
            "place_target_has_no_schedule", "该草稿没有可关联的日程。"
        )
    try:
        candidate = verify_selection(selection_token, secret)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InvalidRequestError(
            "place_selection_invalid", "地点候选已失效或不属于服务端返回结果。"
        ) from exc
    if candidate.get("selection_kind") not in {"place_candidate", "map_pick"}:
        raise InvalidRequestError(
            "place_selection_invalid", "地点候选缺少有效的选择类型。"
        )
    if candidate.get("user_id") != user.user_id:
        raise NotFoundError("draft_not_found", "变更预览不存在。")
    if candidate.get("draft_id") != draft_id:
        raise InvalidRequestError(
            "place_selection_wrong_draft", "这个地点选择不属于当前草稿。"
        )
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    payload = schemas.DraftPatchRequest(
        expected_version=draft.version,
        schedule=schemas.SchedulePayload(
            schedule_id=current.get("schedule_id"),
            title=current["title"],
            starts_at=_parse_dt(current["starts_at"], timezone),
            ends_at=_parse_dt(current.get("ends_at"), timezone),
            location=candidate["name"],
            latitude=float(candidate["latitude"]),
            longitude=float(candidate["longitude"]),
            coordinate_system=candidate["coordinate_system"],
            location_city=candidate.get("city"),
            location_address=candidate.get("address"),
            location_source=candidate.get("source"),
            location_external_id=candidate.get("provider_place_id"),
        ),
    )
    return await patch_draft(db, runtime, settings, user, draft_id, payload)


async def cancel_draft(db: AsyncSession, user: User, draft_id: str) -> dict:
    """Apply composed independent record writes in one transaction, preserving original version checks."""
    draft = await _get_draft(db, user, draft_id)
    if draft.status == "confirmed":
        raise ConflictError("draft_confirmed", "该预览已确认，不能取消；可撤回变更。")
    if draft.status == "preview":
        draft.status = "cancelled"
        draft.cancelled_at = datetime.now(UTC)
        await db.commit()
    return _serialize_draft(draft)


# ---------------------------------------------------------------------------
# confirmation
# ---------------------------------------------------------------------------


async def confirm_draft(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    draft_id: str,
    body: schemas.ConfirmRequest,
    idempotency_key: str,
    *, client=None, notification_check=None, notification_weather=None,
) -> dict:
    """Recheck private memory sources and confirm changes with their attribution in one transaction.

    A previously committed preview remains available. The not_applied marker
    describes this confirmation alone, never earlier successful Agent steps.
    """
    draft = await _get_draft(db, user, draft_id)
    if draft.status == "confirmed":
        if draft.confirm_key == idempotency_key:
            return await _confirm_response(db, user, draft, replayed=True)
        raise ConflictError("draft_already_confirmed", "该预览已确认。")
    if draft.status != "preview":
        raise ConflictError("draft_cancelled", "该预览已取消，请重新整理。")
    if draft.version != body.expected_version:
        raise ConflictError("preview_stale", "预览已更新，请刷新后确认。")

    other_key = await db.scalar(
        select(MatterDraft).where(
            MatterDraft.user_id == user.user_id,
            MatterDraft.confirm_key == idempotency_key,
            MatterDraft.draft_id != draft.draft_id,
        )
    )
    if other_key is not None:
        raise ConflictError(
            "idempotency_key_reused", "该确认请求标识已用于另一次确认。"
        )

    payload = dict(draft.payload_json or {})
    if body.option_id is not None and payload.get("selected_option") != body.option_id:
        raise ConflictError(
            "option_not_selected", "请先在预览中选择调整方案，再提交确认。"
        )
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    now = datetime.now(UTC)

    acknowledge_conflict = body.acknowledge_conflict
    if acknowledge_conflict:
        # A capture's saved preview can also be opened through a legacy draft UI.
        # Its previous conflict acknowledgement cannot skip the fresh check there.
        captured = await db.scalar(select(NexusRun.local_run_id).where(
            NexusRun.user_id == user.user_id,
            NexusRun.context_json['api_flow']['capture_conflict']['draft_id'].as_string() == draft_id,
        ).limit(1))
        acknowledge_conflict = captured is None

    from assistant_api.services import commute_bundle
    commute_bundle.validate_quote(payload)
    from assistant_api.services import commute_lifecycle
    await commute_lifecycle.validate_revision(db, user, payload)
    from assistant_api.services import commute_day_commands
    await commute_day_commands.require_measured_day_edit(db, user, payload)
    if payload.get("commute") and not body.create_schedule:
        raise InvalidRequestError("commute_schedule_required", "组合通勤必须同时保存首日日程。")
    from assistant_api.services import memory_applications as source_records
    source_applications = [part for part in source_records.unpack(db, user, payload)
                           if part['kind'] != 'schedule' or body.create_schedule]
    await source_records.verify(db, user, source_applications, payload)
    preference_receipt=(payload.get('analysis') or {}).get('preference_application')
    if preference_receipt is not None:
        if client is None:
            raise ConflictError('preferences_verification_required','当前保存入口缺少默认项来源核对，尚未保存。')
        from assistant_api.services import preferences
        await preferences.assert_current(db,client,user,preference_receipt,schedule=payload.get('schedule'))

    claim = await db.execute(
        update(MatterDraft)
        .where(
            MatterDraft.draft_id == draft.draft_id,
            MatterDraft.user_id == user.user_id,
            MatterDraft.status == "preview",
            MatterDraft.version == body.expected_version,
        )
        .values(status="confirmed", confirm_key=idempotency_key)
    )
    if claim.rowcount == 0:
        await db.rollback()
        fresh = await _get_draft(db, user, draft_id)
        if fresh.status == "confirmed" and fresh.confirm_key == idempotency_key:
            return await _confirm_response(db, user, fresh, replayed=True)
        raise ConflictError("preview_stale", "预览已更新，请刷新后确认。")

    conflict_failure_details = None
    try:
        if payload.get("requires_choice"):
            candidate_ids = {
                candidate["matter_id"] for candidate in (draft.candidates_json or [])
            }
            if not body.matter_id or body.matter_id not in candidate_ids:
                raise InvalidRequestError(
                    "matter_choice_required", "存在多个可能事项，请先选择要接续的事项。"
                )
            payload["matter_id"] = body.matter_id
            payload["requires_choice"] = False
            payload["kind"] = "update"

        matter: Matter | None = None
        matter_id = payload.get("matter_id")
        base_matter_version = draft.base_matter_version
        if payload.get("kind") == "update":
            if not matter_id:
                raise InvalidRequestError("matter_required", "接续更新缺少事项。")
            matter = await _get_matter(db, user, matter_id)
            if base_matter_version is None:
                # Ambiguous draft: pin the version at the moment the user chooses.
                base_matter_version = matter.version
            elif matter.version != base_matter_version:
                raise ConflictError("matter_changed", "该事项已被修改，请重新整理。")
            if matter.status not in ("active", "waiting"):
                raise ConflictError("matter_not_active", "该事项当前不可接续。")

        existing_todos: dict[str, MatterTodo] = {}
        if matter is not None:
            rows = (
                await db.scalars(
                    select(MatterTodo).where(
                        MatterTodo.matter_id == matter.matter_id,
                        MatterTodo.deleted_at.is_(None),
                    )
                )
            ).all()
            existing_todos = {row.todo_id: row for row in rows}

        if draft.base_todo_id:
            base_todo = existing_todos.get(draft.base_todo_id)
            if base_todo is None:
                raise NotFoundError("todo_not_found", "预览对应的待办不存在。")
            if draft.base_todo_updated_at is not None and ensure_aware(
                base_todo.updated_at
            ) != ensure_aware(draft.base_todo_updated_at):
                raise ConflictError(
                    "todo_changed", "该待办已被其他操作修改，请刷新后再确认。"
                )

        proposed = payload.get("schedule")
        schedule_row: ScheduleEvent | None = None
        if proposed and proposed.get("schedule_id"):
            schedule_row = await db.scalar(
                select(ScheduleEvent).where(
                    ScheduleEvent.schedule_id == proposed["schedule_id"],
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
            )
            if schedule_row is None:
                raise NotFoundError("schedule_not_found", "关联日程不存在。")
            if proposed.get("schedule_id") and schedule_row.matter_id != matter_id:
                raise ConflictError(
                    "schedule_not_in_matter", "该日程属于另一个事项，不能挂到当前事项。"
                )
            if not can_edit_schedule(schedule_row.source, schedule_row.data_source_id):
                raise InvalidRequestError(
                    "schedule_not_editable", "设备导入的日程不能在应用内改写。"
                )
            if (
                draft.base_schedule_updated_at is not None
                and ensure_aware(schedule_row.updated_at)
                != ensure_aware(draft.base_schedule_updated_at)
            ):
                raise ConflictError("schedule_changed", "关联日程已变化，请重新整理。")

        for item in payload.get("todos") or []:
            if item.get("todo_id") and item["todo_id"] not in existing_todos:
                raise InvalidRequestError("todo_not_in_matter", "待办不属于该事项。")
        for todo_id in payload.get("complete_todo_ids") or []:
            if todo_id not in existing_todos:
                raise InvalidRequestError("todo_not_in_matter", "待办不属于该事项。")

        reminder_cancellations: dict[str, Reminder] = {}
        for item in payload.get("reminder_cancellations") or []:
            reminder = await db.scalar(
                select(Reminder).where(
                    Reminder.reminder_id == item.get("reminder_id"),
                    Reminder.user_id == user.user_id,
                    Reminder.matter_id == matter_id,
                    Reminder.deleted_at.is_(None),
                )
            )
            if reminder is None:
                raise NotFoundError("reminder_not_found", "待取消的提醒不存在。")
            if (
                reminder.status != "pending"
                or ensure_aware(reminder.trigger_at) <= now
                or ensure_aware(reminder.updated_at)
                != _parse_dt(item.get("base_updated_at"), timezone)
            ):
                raise ConflictError(
                    "reminder_changed",
                    "待取消的提醒已变化或已经到点，请重新整理并保留到点提醒。",
                )
            reminder_cancellations[reminder.reminder_id] = reminder

        schedule_cancellations: dict[str, ScheduleEvent] = {}
        for item in payload.get("schedule_cancellations") or []:
            if not item.get("selected"):
                continue
            if not item.get("cancellable"):
                raise InvalidRequestError(
                    "schedule_not_editable",
                    "手机导入的只读日程不能在应用内取消。",
                )
            schedule = await db.scalar(
                select(ScheduleEvent).where(
                    ScheduleEvent.schedule_id == item.get("schedule_id"),
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.matter_id == matter_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
            )
            if schedule is None:
                raise NotFoundError("schedule_not_found", "待取消的未来日程不存在。")
            if ensure_aware(schedule.starts_at) <= now:
                raise ConflictError(
                    "schedule_started",
                    "有日程已经开始，停止跟进预览需要重新读取。",
                )
            if schedule.schedule_id == (proposed or {}).get("schedule_id"):
                raise InvalidRequestError(
                    "schedule_conflict_in_stop_preview",
                    "同一日程不能同时修改和取消，请分别确认。",
                )
            if not can_edit_schedule(schedule.source, schedule.data_source_id):
                raise InvalidRequestError(
                    "schedule_not_editable",
                    "手机导入的只读日程不能在应用内取消。",
                )
            if ensure_aware(schedule.updated_at) != _parse_dt(
                item.get("base_updated_at"), timezone
            ):
                raise ConflictError(
                    "schedule_changed",
                    "待取消的未来日程已变化，请重新整理。",
                )
            schedule_cancellations[schedule.schedule_id] = schedule

        adjustment = payload.get("previous_adjustment")
        if adjustment and payload.get("selected_option") != "B":
            raise ConflictError(
                "option_not_selected", "相邻日程调整没有对应已选方案，请重新选择。"
            )
        adjacent_before = None
        adjacent_after = None
        if adjustment:
            target = await db.scalar(
                select(ScheduleEvent).where(
                    ScheduleEvent.schedule_id == adjustment["schedule_id"],
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.deleted_at.is_(None),
                )
            )
            if target is None:
                raise NotFoundError("schedule_not_found", "需要调整的相邻日程不存在。")
            if not can_edit_schedule(target.source, target.data_source_id):
                raise InvalidRequestError(
                    "option_not_executable",
                    "需要调整的相邻日程来自只读副本，不能在应用内修改。",
                )
            base = _parse_dt(adjustment["base_updated_at"], timezone)
            if ensure_aware(target.updated_at) != base:
                raise ConflictError("schedule_changed", "相邻日程已变化，请重新选择方案。")
            adjacent_before = _schedule_snapshot(target)
            delta = timedelta(seconds=int(adjustment["shift_seconds"]))
            result = await db.execute(
                update(ScheduleEvent)
                .where(
                    ScheduleEvent.schedule_id == target.schedule_id,
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.updated_at == target.updated_at,
                )
                .values(
                    starts_at=ensure_aware(target.starts_at) + delta,
                    ends_at=(ensure_aware(target.ends_at) + delta)
                    if target.ends_at
                    else None,
                    sync_status="local_only",
                )
            )
            if result.rowcount == 0:
                raise ConflictError("schedule_changed", "相邻日程已变化，请重新选择方案。")
            await db.refresh(target)
            adjacent_after = _schedule_snapshot(target)
            await db.execute(
                delete(ScheduleRouteResult).where(
                    ScheduleRouteResult.user_id == user.user_id,
                    ScheduleRouteResult.schedule_id == target.schedule_id,
                )
            )

        before = {
            "matter": None,
            "schedule": None,
            "todos": [],
            "reminders": [],
            "adjacent_schedules": [adjacent_before] if adjacent_before else [],
            "cancelled_schedules": [
                _schedule_snapshot(schedule)
                for schedule in schedule_cancellations.values()
            ],
        }
        before_todos: dict[str, dict] = {}
        before_reminders: dict[str, dict] = {}
        affected_todos: dict[str, MatterTodo] = {}
        affected_reminders: dict[str, Reminder] = {}
        created_todo_ids: list[str] = []
        created_reminder_ids: list[str] = []
        if payload["kind"] == "create":
            matter = Matter(
                user_id=user.user_id,
                title=(payload.get("title") or "未命名事项").strip(),
                goal=payload.get("goal") or "",
                next_step=payload.get("next_step"),
                status="active",
                last_progress_at=now,
            )
            db.add(matter)
            await db.flush()
        else:
            assert matter is not None
            before["matter"] = _matter_fields(matter)
            values: dict = {"version": matter.version + 1, "last_progress_at": now}
            if payload.get("title"):
                values["title"] = payload["title"].strip()
            if payload.get("goal") is not None:
                values["goal"] = payload["goal"]
            if payload.get("next_step"):
                values["next_step"] = payload["next_step"]
            if payload.get("proposed_status") == "archived":
                values["status"] = "archived"
                values["archived_at"] = now
            result = await db.execute(
                update(Matter)
                .where(
                    Matter.matter_id == matter.matter_id,
                    Matter.user_id == user.user_id,
                    Matter.version == base_matter_version,
                )
                .values(**values)
            )
            if result.rowcount == 0:
                raise ConflictError("matter_changed", "该事项已被修改，请重新整理。")
            await db.refresh(matter)

        if body.create_schedule and proposed:
            before["schedule"] = _schedule_snapshot(schedule_row)
            sync_status = "pending_ios" if body.sync_to_ios else "local_only"
            values = {
                "title": proposed["title"],
                "starts_at": _parse_dt(proposed["starts_at"], timezone),
                "ends_at": _parse_dt(proposed.get("ends_at"), timezone),
                "location": proposed.get("location"),
                "latitude": proposed.get("latitude"),
                "longitude": proposed.get("longitude"),
                "coordinate_system": proposed.get("coordinate_system") or "unknown",
                "location_city": proposed.get("location_city"),
                "location_address": proposed.get("location_address"),
                "location_source": proposed.get("location_source"),
                "location_external_id": proposed.get("location_external_id"),
                "sync_status": sync_status,
                "source": "web_native",
                "matter_id": matter.matter_id,
            }
            values.pop("matter_id")
            schedule_row = await calendar_records.save_schedule(
                db, user, matter_id=matter.matter_id, values=values, existing=schedule_row)
            for dependent_todo in existing_todos.values():
                if dependent_todo.due_schedule_id == schedule_row.schedule_id:
                    before_todos.setdefault(dependent_todo.todo_id, _todo_snapshot(dependent_todo))
                    affected_todos[dependent_todo.todo_id] = dependent_todo
                    todo_records.refresh_deadline(dependent_todo, schedule_row)
            linked_reminders = await reminder_records.schedule_dependents(db, user, schedule_row.schedule_id)
            for reminder in linked_reminders:
                before_reminders.setdefault(reminder.reminder_id, _reminder_snapshot(reminder))
                affected_reminders[reminder.reminder_id] = reminder
                linked_todo = existing_todos.get(reminder.todo_id)
                if linked_todo is not None:
                    before_todos.setdefault(linked_todo.todo_id, _todo_snapshot(linked_todo))
                    affected_todos[linked_todo.todo_id] = linked_todo
            await reminder_records.refresh_schedule_reminders(db, user, schedule_row, linked_reminders)
            if "reminder_at" in proposed or "reminder_offset_seconds" in proposed:
                reminder, created = await reminder_records.sync_schedule_reminder(
                    db, user, matter_id=matter.matter_id, schedule=schedule_row,
                    trigger_at=_parse_dt(proposed.get("reminder_at"), timezone),
                    offset_seconds=proposed.get("reminder_offset_seconds"), sync_to_ios=body.sync_to_ios)
                if reminder is not None:
                    affected_reminders[reminder.reminder_id] = reminder
                    if created:
                        created_reminder_ids.append(reminder.reminder_id)
            # Keep the measurement. validation_for_schedule compares route-relevant
            # fields against the saved fingerprint and reports unverified only
            # when those fields change; title/notes/no-op edits remain verified.

        if payload.get("commute_revision") and schedule_row is not None:
            await commute_day_commands.apply_day_revision(
                db, user, payload, schedule_row, runtime=runtime,
                check=notification_check, weather=notification_weather,
            )
            await schedule_routes.save_for_schedule(db, user, schedule_id=schedule_row.schedule_id, result={**payload["commute_revision"]["route"], "schedule_id":schedule_row.schedule_id}, commit=False)
        if payload.get("proposed_status") == "archived":
            await commute_lifecycle.stop_plans(db, user, matter.matter_id)

        commute_plan_id = None
        if payload.get("commute"):
            commute_plan_id = await commute_bundle.attach_records(db, user, draft, matter, schedule_row)

        cancelled_schedule_after: list[dict] = []
        for schedule in schedule_cancellations.values():
            result = await db.execute(
                update(ScheduleEvent)
                .where(
                    ScheduleEvent.schedule_id == schedule.schedule_id,
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.matter_id == matter.matter_id,
                    ScheduleEvent.deleted_at.is_(None),
                    ScheduleEvent.updated_at == schedule.updated_at,
                    ScheduleEvent.starts_at > now,
                )
                .values(status="cancelled", deleted_at=now, sync_status="local_only")
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 0:
                raise ConflictError(
                    "schedule_changed",
                    "待取消的未来日程已变化，请重新整理。",
                )
            await db.refresh(schedule)
            for dependent_todo in existing_todos.values():
                if dependent_todo.due_schedule_id == schedule.schedule_id:
                    before_todos.setdefault(dependent_todo.todo_id, _todo_snapshot(dependent_todo))
                    affected_todos[dependent_todo.todo_id] = dependent_todo
                    todo_records.refresh_deadline(dependent_todo, schedule, cancelled=True)
            dependent = await reminder_records.schedule_dependents(db, user, schedule.schedule_id)
            for reminder in dependent:
                before_reminders.setdefault(reminder.reminder_id, _reminder_snapshot(reminder))
                affected_reminders[reminder.reminder_id] = reminder
                linked_todo = existing_todos.get(reminder.todo_id)
                if linked_todo is not None:
                    before_todos.setdefault(linked_todo.todo_id, _todo_snapshot(linked_todo))
                    affected_todos[linked_todo.todo_id] = linked_todo
            await reminder_records.refresh_schedule_reminders(db, user, schedule, dependent, cancelled=True)
            cancelled_schedule_after.append(_schedule_snapshot(schedule))
            await db.execute(
                delete(ScheduleRouteResult).where(
                    ScheduleRouteResult.user_id == user.user_id,
                    ScheduleRouteResult.schedule_id == schedule.schedule_id,
                )
            )

        memory_target_todos = []
        position = len(existing_todos)
        for item in payload.get("todos") or []:
            existing_todo = existing_todos.get(item.get("todo_id"))
            if existing_todo is not None:
                before_todos.setdefault(existing_todo.todo_id, _todo_snapshot(existing_todo))
            timing = await reminder_records.todo_timing(
                db, user, matter_id=matter.matter_id, item=item, timezone=timezone,
                current_schedule=schedule_row if body.create_schedule else None)
            planning = await todo_records.deadline_values(
                db, user, item=item, existing=existing_todo, matter_id=matter.matter_id,
                timezone=timezone, current_schedule=schedule_row if body.create_schedule else None)
            todo = await todo_records.save_todo(
                db, user, matter_id=matter.matter_id, position=position, existing=existing_todo,
                values={**planning, "title": item["title"],
                        "reminder_at": timing[0], "status": item.get("status", existing_todo.status if existing_todo else "open")})
            if existing_todo is None:
                position += 1
                created_todo_ids.append(todo.todo_id)
                existing_todos[todo.todo_id] = todo
            memory_target_todos.append(todo)
            affected_todos[todo.todo_id] = todo
            previous = None
            if existing_todo is not None:
                previous = await db.scalar(select(Reminder).where(
                    Reminder.user_id == user.user_id, Reminder.matter_id == matter.matter_id,
                    Reminder.todo_id == todo.todo_id, Reminder.deleted_at.is_(None),
                ).order_by((Reminder.status == "pending").desc(), Reminder.created_at.desc(),
                           Reminder.reminder_id.desc()).limit(1))
            if previous is not None and previous.status == "pending":
                before_reminders.setdefault(previous.reminder_id, _reminder_snapshot(previous))
            reminder, created = await reminder_records.sync_todo_reminder(
                db, user, matter_id=matter.matter_id, todo=todo, timing=timing,
                previous=previous, sync_to_ios=body.sync_to_ios)
            if reminder is not None:
                affected_reminders[reminder.reminder_id] = reminder
                if created:
                    created_reminder_ids.append(reminder.reminder_id)

        for reminder in reminder_cancellations.values():
            if reminder.reminder_id not in before_reminders:
                before_reminders[reminder.reminder_id] = _reminder_snapshot(reminder)
            affected_reminders[reminder.reminder_id] = reminder
            reminder.status = "cancelled"
            reminder.cancelled_at = now

        for todo_id in payload.get("complete_todo_ids") or []:
            todo = existing_todos.get(todo_id)
            if todo is not None:
                if todo.todo_id not in before_todos:
                    before_todos[todo.todo_id] = _todo_snapshot(todo)
                affected_todos[todo.todo_id] = todo
                todo.status = "done"
                todo.completed_at = now

        await db.flush()
        all_after_todos = {
            todo_id: _todo_snapshot(todo)
            for todo_id, todo in affected_todos.items()
        }
        all_after_reminders = {
            reminder_id: _reminder_snapshot(reminder)
            for reminder_id, reminder in affected_reminders.items()
        }
        after_todos = {
            todo_id: snapshot
            for todo_id, snapshot in all_after_todos.items()
            if before_todos.get(todo_id) is None or snapshot != before_todos.get(todo_id)
        }
        after_reminders = {
            reminder_id: snapshot
            for reminder_id, snapshot in all_after_reminders.items()
            if before_reminders.get(reminder_id) is None
            or snapshot != before_reminders.get(reminder_id)
        }
        before["todos"] = [
            before_todos[todo_id]
            for todo_id in after_todos
            if todo_id in before_todos
        ]
        before["reminders"] = [
            before_reminders[reminder_id]
            for reminder_id in after_reminders
            if reminder_id in before_reminders
        ]

        conflict = await _conflict_for_payload(
            db,
            runtime,
            user,
            payload,
            settings=settings,
            timezone=timezone,
            exclude_schedule_id=(
                schedule_row.schedule_id
                if body.create_schedule and schedule_row is not None
                else (proposed or {}).get("schedule_id")
            ),
        )
        if conflict and conflict.get("has_conflict") and not acknowledge_conflict:
            # Snapshot before rollback expires ORM objects. Publish the marker
            # only in the AssistantError branch after rollback has succeeded.
            conflict_failure_details = {
                "draft": {"draft_id": draft_id, "version": body.expected_version, "status": "preview"},
                "target": {"matter_id": payload.get("matter_id"),
                           "schedule_id": (payload.get("schedule") or {}).get("schedule_id")},
                "conflict": _jsonable(conflict),
            }
            raise ConflictError(
                "conflict_detected",
                "本次变更与已有日程冲突，请先选择调整方案或明确接受风险。",
            )

        db.add(
            MatterProgress(
                matter_id=matter.matter_id,
                user_id=user.user_id,
                text=payload.get("changes_note") or payload.get("source_text") or "更新事项",
                kind="created" if payload["kind"] == "create" else "progress",
                source_run_id=(payload.get("analysis") or {}).get("ai_run_id"),
            )
        )
        preference_application=(payload.get('analysis') or {}).get('preference_application')
        if preference_application is not None:
            preference_application={**preference_application,'application_status':'applied' if body.create_schedule else 'not_applied'}
            draft.payload_json=_jsonable({**payload,'analysis':{
                **payload.get('analysis',{}),'preference_application':preference_application}})
        change = MatterChange(
            matter_id=matter.matter_id,
            user_id=user.user_id,
            draft_id=draft.draft_id,
            change_type=payload["kind"],
            before_json=_jsonable(before),
            after_json=_jsonable(
                {
                    "matter": _matter_fields(matter),
                    "matter_version": matter.version,
                    "schedule": (
                        _schedule_snapshot(schedule_row)
                        if body.create_schedule and proposed
                        else None
                    ),
                    "todos": list(after_todos.values()),
                    "reminders": list(after_reminders.values()),
                    "adjacent_schedules": [adjacent_after] if adjacent_after else [],
                    "cancelled_schedules": cancelled_schedule_after,
                    "created_todo_ids": created_todo_ids,
                    "created_reminder_ids": created_reminder_ids,
                    "reminder_ids": created_reminder_ids,
                    "cancelled_schedule_ids": list(schedule_cancellations),
                    "completed_todo_ids": payload.get("complete_todo_ids") or [],
                    **({'preference_application':preference_application} if preference_application is not None else {}),
                }
            ),
        )
        db.add(change)
        await db.flush()
        for source_application in source_applications:
            kind = source_application['kind']
            if kind == 'commute_bundle':
                from assistant_api.models import CommutePlan
                plan = await db.get(CommutePlan, commute_plan_id)
                await source_records.persist(db, user, {**source_application, 'kind': 'commute_plan'},
                    command_key=draft.draft_id, target_id=commute_plan_id, target_revision=plan.revision,
                    actual=source_records.bundle_values(payload))
                continue
            if kind == 'schedule' and not body.create_schedule:
                continue
            target = schedule_row if kind == 'schedule' else memory_target_todos[source_application['index']]
            actual = (dict(proposed or {}) if kind == 'schedule' else _serialize_todo(target))
            await source_records.persist(db, user, source_application, command_key=draft.draft_id,
                target_id=target.schedule_id if kind == 'schedule' else target.todo_id,
                target_revision=matter.version, actual=actual)
        draft.confirm_key = idempotency_key
        draft.result_json = {
            "commute_plan_id": commute_plan_id,
            "matter_id": matter.matter_id,
            "schedule_id": schedule_row.schedule_id
            if (body.create_schedule and schedule_row)
            else None,
            "reminder_ids": list(affected_reminders),
            "todo_ids": list(affected_todos),
            "cancelled_reminder_ids": list(reminder_cancellations),
            "cancelled_schedule_ids": list(schedule_cancellations),
            "change_id": change.change_id,
            "conflict": _jsonable(conflict) if conflict else None,
        }
        await db.commit()
    except IntegrityError:
        await db.rollback()
        other_key = await db.scalar(
            select(MatterDraft).where(
                MatterDraft.user_id == user.user_id,
                MatterDraft.confirm_key == idempotency_key,
                MatterDraft.draft_id != draft.draft_id,
            )
        )
        if other_key is not None:
            raise ConflictError(
                "idempotency_key_reused", "该确认请求标识已用于另一次确认。"
            ) from None
        raise
    except AssistantError as exc:
        await db.rollback()
        if conflict_failure_details is not None and exc.code == "conflict_detected":
            exc.details = {**conflict_failure_details, "formal_write_status": "not_applied"}
        raise
    except Exception:
        await db.rollback()
        raise

    await db.refresh(matter)
    await db.refresh(draft)
    return await _confirm_response(db, user, draft, replayed=False)


async def _confirm_response(
    db: AsyncSession, user: User, draft: MatterDraft, *, replayed: bool
) -> dict:
    """Return actual affected records from a composed save, including created or updated todos."""
    result = draft.result_json or {}
    matter = await _get_matter(db, user, result["matter_id"])
    schedule = (
        await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == result.get("schedule_id"),
                ScheduleEvent.user_id == user.user_id,
            )
        )
        if result.get("schedule_id")
        else None
    )
    reminders = list(
        (
            await db.scalars(
                select(Reminder).where(
                    Reminder.reminder_id.in_(result.get("reminder_ids") or []),
                    Reminder.user_id == user.user_id,
                )
            )
        ).all()
    )
    matter_payload = (await _serialize_matters(db, [matter]))[0]
    change = (
        await db.scalar(
            select(MatterChange).where(
                MatterChange.change_id == result.get("change_id"),
                MatterChange.user_id == user.user_id,
            )
        )
        if result.get("change_id")
        else None
    )
    todos = list(await db.scalars(select(MatterTodo).where(
        MatterTodo.todo_id.in_(result.get("todo_ids") or []), MatterTodo.user_id == user.user_id,
        MatterTodo.deleted_at.is_(None)).order_by(MatterTodo.position)))
    return {
        "todos": [_serialize_todo(todo) for todo in todos],
        "draft": _serialize_draft(draft),
        "matter": matter_payload,
        "schedule": _serialize_schedule(schedule) if schedule else None,
        "reminders": [_serialize_reminder(reminder) for reminder in reminders],
        "change_id": result.get("change_id"),
        "replayed": replayed,
        "applied": True,
        "cancelled_reminder_ids": result.get("cancelled_reminder_ids") or [],
        "cancelled_schedule_ids": result.get("cancelled_schedule_ids") or [],
        "notifications_retracted": False,
        "conflict": result.get("conflict"),
        "change": (
            {
                "change_id": change.change_id,
                "change_type": change.change_type,
                "before": change.before_json,
                "after": change.after_json,
            }
            if change is not None
            else None
        ),
    }


async def revert_change(
    db: AsyncSession,
    user: User,
    matter_id: str,
    change_id: str,
    *,
    expected_version: int,
) -> dict:
    matter = await _get_matter(db, user, matter_id)
    if matter.version != expected_version:
        raise ConflictError("matter_changed", "事项已更新，撤回前请刷新。")
    """Restore unchanged affected records, including explicit reminder-time dependencies, in one transaction."""
    change = await db.scalar(
        select(MatterChange).where(
            MatterChange.change_id == change_id,
            MatterChange.user_id == user.user_id,
        )
    )
    if change is None:
        raise NotFoundError("change_not_found", "变更记录不存在。")
    if change.matter_id != matter.matter_id:
        after = change.after_json or {}
        current_schedule_ids = set(
            (
                await db.scalars(
                    select(ScheduleEvent.schedule_id).where(
                        ScheduleEvent.user_id == user.user_id,
                        ScheduleEvent.matter_id == matter.matter_id,
                    )
                )
            ).all()
        )
        linked_to_current = matter.matter_id in _affected_matter_ids(after) or any(
            isinstance(item, dict)
            and item.get("schedule_id") in current_schedule_ids
            for key in ("adjacent_schedules", "affected")
            for item in after.get(key) or []
        )
        if linked_to_current:
            source_matter = await db.scalar(
                select(Matter).where(
                    Matter.matter_id == change.matter_id,
                    Matter.user_id == user.user_id,
                )
            )
            source_label = (
                f"事项「{source_matter.title}」" if source_matter else "来源事项"
            )
            raise ConflictError(
                "revert_from_source_matter",
                f"该变更由{source_label}发起，请到来源事项处理撤回。",
            )
        raise NotFoundError("change_not_found", "变更记录不存在。")
    if change.reverted_at is not None:
        raise ConflictError("already_reverted", "该变更已撤回。")
    later = await db.scalar(
        select(MatterChange)
        .where(
            MatterChange.matter_id == matter.matter_id,
            MatterChange.created_at > change.created_at,
            MatterChange.change_id != change.change_id,
        )
        .limit(1)
    )
    if later is not None:
        raise ConflictError(
            "later_changes", "该变更之后还有新的修改，不能直接撤回覆盖。"
        )
    eligible, reason_code, reason_text = await _change_eligibility(
        db, user, matter, change
    )
    if not eligible:
        raise ConflictError(reason_code or "not_revertable", reason_text or "该变更不能撤回。")
    before = change.before_json or {}
    after = change.after_json or {}
    now = datetime.now(UTC)

    async def current_schedule(snapshot: dict) -> ScheduleEvent:
        current = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == snapshot.get("schedule_id"),
                ScheduleEvent.user_id == user.user_id,
            )
        )
        if not _schedule_matches(current, snapshot):
            raise ConflictError("schedule_changed", "关联日程已被修改，不能覆盖撤回。")
        return current

    async def restore_schedule(current: ScheduleEvent, snapshot: dict) -> None:
        result = await db.execute(
            update(ScheduleEvent)
            .where(
                ScheduleEvent.schedule_id == current.schedule_id,
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.updated_at == current.updated_at,
            )
            .values(
                matter_id=snapshot.get("matter_id"),
                title=snapshot["title"],
                starts_at=_parse_dt(snapshot["starts_at"]),
                ends_at=_parse_dt(snapshot.get("ends_at")),
                location=snapshot.get("location"),
                status=snapshot.get("status") or "scheduled",
                source_run_id=snapshot.get("source_run_id"),
                latitude=snapshot.get("latitude"),
                longitude=snapshot.get("longitude"),
                coordinate_system=snapshot.get("coordinate_system"),
                location_city=snapshot.get("location_city"),
                location_address=snapshot.get("location_address"),
                location_source=snapshot.get("location_source"),
                location_external_id=snapshot.get("location_external_id"),
                source=snapshot.get("source"),
                sync_status=snapshot.get("sync_status") or "local_only",
                source_external_id=snapshot.get("source_external_id"),
                source_scope_key=snapshot.get("source_scope_key"),
                source_updated_at=_parse_dt(snapshot.get("source_updated_at")),
                source_version=snapshot.get("source_version"),
                data_source_id=snapshot.get("data_source_id"),
                deleted_at=_parse_dt(snapshot.get("deleted_at")),
            )
        )
        if result.rowcount == 0:
            raise ConflictError("schedule_changed", "关联日程已被修改，不能覆盖撤回。")
        # The saved route fingerprint determines whether the restored fields
        # still match. A title-only undo must not discard a valid measurement.

    after_schedule = after.get("schedule")
    before_schedule = before.get("schedule")
    if after_schedule:
        current = await current_schedule(after_schedule)
        if before_schedule is None:
            result = await db.execute(
                update(ScheduleEvent)
                .where(
                    ScheduleEvent.schedule_id == current.schedule_id,
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.updated_at == current.updated_at,
                )
                .values(status="cancelled", deleted_at=now)
            )
            if result.rowcount == 0:
                raise ConflictError("schedule_changed", "关联日程已被修改，不能覆盖撤回。")
        else:
            await restore_schedule(current, before_schedule)

    before_adjacent = {
        item.get("schedule_id"): item
        for item in before.get("adjacent_schedules") or []
    }
    for adjacent_after in after.get("adjacent_schedules") or []:
        current = await current_schedule(adjacent_after)
        adjacent_before = before_adjacent.get(adjacent_after.get("schedule_id"))
        if adjacent_before is None:
            raise ConflictError(
                "schedule_changed", "缺少相邻日程的撤回依据，不能覆盖撤回。"
            )
        await restore_schedule(current, adjacent_before)

    before_cancelled = {
        item.get("schedule_id"): item
        for item in before.get("cancelled_schedules") or []
    }
    for cancelled_after in after.get("cancelled_schedules") or []:
        current = await current_schedule(cancelled_after)
        cancelled_before = before_cancelled.get(cancelled_after.get("schedule_id"))
        if cancelled_before is None:
            raise ConflictError(
                "schedule_changed",
                "缺少停止跟进日程的撤回依据，不能覆盖撤回。",
            )
        await restore_schedule(current, cancelled_before)

    after_reminders = {
        item.get("reminder_id"): item for item in after.get("reminders") or []
    }
    before_reminders = {
        item.get("reminder_id"): item for item in before.get("reminders") or []
    }
    if after_reminders:
        for reminder_id, reminder_after in after_reminders.items():
            current = await db.scalar(
                select(Reminder).where(
                    Reminder.reminder_id == reminder_id,
                    Reminder.user_id == user.user_id,
                )
            )
            if not _reminder_matches(current, reminder_after):
                raise ConflictError(
                    "reminder_changed", "提醒已被修改，不能覆盖撤回。"
                )
            reminder_before = before_reminders.get(reminder_id)
            if reminder_before is None:
                await db.delete(current)
            else:
                current.title = reminder_before["title"]
                current.note = reminder_before.get("note")
                current.trigger_at = _parse_dt(reminder_before["trigger_at"])
                current.status = reminder_before["status"]
                current.sync_status = reminder_before.get("sync_status")
                current.source = reminder_before.get("source")
                current.source_external_id = reminder_before.get("source_external_id")
                current.source_scope_key = reminder_before.get("source_scope_key")
                current.data_source_id = reminder_before.get("data_source_id")
                current.source_updated_at = _parse_dt(
                    reminder_before.get("source_updated_at")
                )
                current.source_version = reminder_before.get("source_version")
                current.completed_at = _parse_dt(reminder_before.get("completed_at"))
                current.acknowledged_at = _parse_dt(
                    reminder_before.get("acknowledged_at")
                )
                current.cancelled_at = _parse_dt(reminder_before.get("cancelled_at"))
                current.deleted_at = _parse_dt(reminder_before.get("deleted_at"))
                current.schedule_id = reminder_before.get("schedule_id")
                current.schedule_offset_seconds = reminder_before.get("schedule_offset_seconds")
                current.result_json = reminder_before.get("result_json")
    after_todos = {item.get("todo_id"): item for item in after.get("todos") or []}
    before_todos = {item.get("todo_id"): item for item in before.get("todos") or []}
    if after_todos:
        for todo_id, todo_after in after_todos.items():
            current = await db.scalar(
                select(MatterTodo).where(
                    MatterTodo.todo_id == todo_id,
                    MatterTodo.matter_id == matter.matter_id,
                    MatterTodo.user_id == user.user_id,
                )
            )
            if not _todo_matches(current, todo_after):
                raise ConflictError("todo_changed", "待办已被修改，不能覆盖撤回。")
            todo_before = before_todos.get(todo_id)
            if todo_before is None:
                await db.delete(current)
            else:
                current.title = todo_before["title"]
                current.status = todo_before["status"]
                current.due_at = _parse_dt(todo_before.get("due_at"))
                for field in todo_records.PLANNING_FIELDS:
                    if field in todo_before:
                        setattr(current, field, _parse_dt(todo_before[field]) if field == 'available_after' else todo_before[field])
                if 'schedule_due' in todo_before:
                    relation = todo_before['schedule_due'] or {}
                    current.due_schedule_id = relation.get('schedule_id')
                    current.due_schedule_offset_seconds = relation.get('offset_seconds')
                current.reminder_at = _parse_dt(todo_before.get("reminder_at"))
                current.completed_at = _parse_dt(todo_before.get("completed_at"))
                current.deleted_at = _parse_dt(todo_before.get("deleted_at"))
                if todo_before.get("position") is not None:
                    current.position = todo_before["position"]
    values = {"version": matter.version + 1}
    if before.get("matter"):
        values.update(before["matter"])
    result = await db.execute(
        update(Matter)
        .where(
            Matter.matter_id == matter.matter_id,
            Matter.user_id == user.user_id,
            Matter.version == expected_version,
        )
        .values(**values)
    )
    if result.rowcount == 0:
        raise ConflictError("matter_changed", "事项已更新，撤回前请刷新。")
    change.reverted_at = now
    db.add(
        MatterProgress(
            matter_id=matter.matter_id,
            user_id=user.user_id,
            text="已撤回上一次确认的变更。",
            kind="revert",
        )
    )
    await db.commit()
    await db.refresh(matter)
    return {
        "matter": (await _serialize_matters(db, [matter]))[0],
        "change_id": change.change_id,
        "reverted_at": now,
    }


async def _change_eligibility(
    db: AsyncSession, user: User, matter: Matter, change: MatterChange
) -> tuple[bool, str | None, str | None]:
    """Single source of truth for "can this change still be reverted?"."""

    if change.reverted_at is not None:
        return False, "already_reverted", "该变更已经撤回。"
    later = await db.scalar(
        select(MatterChange)
        .where(
            MatterChange.matter_id == matter.matter_id,
            MatterChange.created_at > change.created_at,
            MatterChange.change_id != change.change_id,
        )
        .limit(1)
    )
    if later is not None:
        return False, "later_changes", "该变更之后还有新的修改，不能直接撤回。"
    after = change.after_json or {}
    after_version = after.get("matter_version")
    if after_version is not None and matter.version != after_version:
        return False, "matter_changed", "事项在此之后被直接修改过。"
    if change.change_type == "create":
        return (
            False,
            "creation_revert_unsupported",
            "新建事项的完整撤回尚未定义（规划未决定是否删除新事项）；当前不能声称已撤销。",
        )
    before = change.before_json or {}
    if _change_snapshot_incomplete(before, after):
        return (
            False,
            "incomplete_change_snapshot",
            "这条旧变更缺少完整的前后快照，服务端无法保证全部恢复，因此不能撤回。",
        )

    schedule = after.get("schedule")
    if schedule:
        current = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == schedule.get("schedule_id"),
                ScheduleEvent.user_id == user.user_id,
            )
        )
        if not _schedule_matches(current, schedule):
            return False, "schedule_changed", "关联日程在此之后被修改或删除了。"

    for adjacent in after.get("adjacent_schedules") or []:
        current = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == adjacent.get("schedule_id"),
                ScheduleEvent.user_id == user.user_id,
            )
        )
        if not _schedule_matches(current, adjacent):
            return False, "schedule_changed", "相邻日程在此之后被修改或删除了。"

    for cancelled in after.get("cancelled_schedules") or []:
        current = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == cancelled.get("schedule_id"),
                ScheduleEvent.user_id == user.user_id,
            )
        )
        if not _schedule_matches(current, cancelled):
            return False, "schedule_changed", "已取消的日程在此之后被修改或恢复了。"

    for todo_snapshot in after.get("todos") or []:
        current = await db.scalar(
            select(MatterTodo).where(
                MatterTodo.todo_id == todo_snapshot.get("todo_id"),
                MatterTodo.matter_id == matter.matter_id,
                MatterTodo.user_id == user.user_id,
            )
        )
        if not _todo_matches(current, todo_snapshot):
            return False, "todo_changed", "待办在此之后被修改或删除了。"

    for reminder_snapshot in after.get("reminders") or []:
        current = await db.scalar(
            select(Reminder).where(
                Reminder.reminder_id == reminder_snapshot.get("reminder_id"),
                Reminder.user_id == user.user_id,
            )
        )
        if not _reminder_matches(current, reminder_snapshot):
            return False, "reminder_changed", "提醒在此之后被修改或删除了。"

    return True, None, None


async def _initial_delete_eligibility(
    db: AsyncSession, user: User, matter: Matter, change: MatterChange
) -> tuple[bool, str | None, str | None]:
    """Check whether the latest create change can be deleted as one initial unit."""

    if change.change_type != "create":
        return False, "not_initial_create", "只有一次新建事项的确认记录可以初始态删除。"
    if change.reverted_at is not None:
        return False, "already_reverted", "这条新建记录已经处理过。"
    later = await db.scalar(
        select(MatterChange)
        .where(
            MatterChange.matter_id == matter.matter_id,
            MatterChange.created_at > change.created_at,
            MatterChange.change_id != change.change_id,
        )
        .limit(1)
    )
    if later is not None:
        return False, "later_changes", "事项已有后续确认修改，不能初始态删除。"
    after = change.after_json or {}
    if after.get("matter_version") is None or matter.version != after["matter_version"]:
        return False, "matter_changed", "事项版本已经变化，不能初始态删除。"
    if matter.status not in ("active", "waiting"):
        return False, "matter_changed", "事项已经归档或删除，不能继续初始态删除。"
    progress = list(
        (
            await db.scalars(
                select(MatterProgress).where(
                    MatterProgress.matter_id == matter.matter_id,
                    MatterProgress.user_id == user.user_id,
                )
            )
        ).all()
    )
    if len(progress) != 1 or progress[0].kind != "created":
        return False, "progress_added", "事项已有新增进展，不能初始态删除。"

    expected_schedule = after.get("schedule")
    schedules = list(
        (
            await db.scalars(
                select(ScheduleEvent).where(
                    ScheduleEvent.matter_id == matter.matter_id,
                    ScheduleEvent.user_id == user.user_id,
                )
            )
        ).all()
    )
    expected_schedule_ids = (
        {expected_schedule.get("schedule_id")} if expected_schedule else set()
    )
    if {row.schedule_id for row in schedules} != expected_schedule_ids:
        return False, "schedule_added", "事项关联了新建之外的日程，不能初始态删除。"
    if expected_schedule and not _schedule_matches(
        next(iter(schedules), None), expected_schedule
    ):
        return False, "schedule_changed", "新建日程已被修改，不能初始态删除。"

    expected_todos = {item.get("todo_id"): item for item in after.get("todos") or []}
    todos = list(
        (
            await db.scalars(
                select(MatterTodo).where(
                    MatterTodo.matter_id == matter.matter_id,
                    MatterTodo.user_id == user.user_id,
                )
            )
        ).all()
    )
    if {row.todo_id for row in todos} != set(expected_todos):
        return False, "todo_added", "事项有新建之外的待办，不能初始态删除。"
    if any(not _todo_matches(row, expected_todos[row.todo_id]) for row in todos):
        return False, "todo_changed", "新建待办已被修改，不能初始态删除。"

    expected_reminders = {
        item.get("reminder_id"): item for item in after.get("reminders") or []
    }
    reminders = list(
        (
            await db.scalars(
                select(Reminder).where(
                    Reminder.matter_id == matter.matter_id,
                    Reminder.user_id == user.user_id,
                )
            )
        ).all()
    )
    if {row.reminder_id for row in reminders} != set(expected_reminders):
        return False, "reminder_added", "事项有新建之外的提醒，不能初始态删除。"
    if any(
        not _reminder_matches(row, expected_reminders[row.reminder_id])
        for row in reminders
    ):
        return False, "reminder_changed", "新建提醒已被修改，不能初始态删除。"
    return True, None, None


async def initial_delete_matter(
    db: AsyncSession, user: User, matter_id: str
) -> dict:
    """Delete one untouched initially-created matter and only its created records."""

    matter = await _get_matter(db, user, matter_id)
    change = await db.scalar(
        select(MatterChange)
        .where(
            MatterChange.matter_id == matter.matter_id,
            MatterChange.user_id == user.user_id,
        )
        .order_by(MatterChange.created_at.desc())
        .limit(1)
    )
    if change is None:
        raise ConflictError("initial_delete_unavailable", "没有可删除的新建确认记录。")
    eligible, reason_code, reason = await _initial_delete_eligibility(
        db, user, matter, change
    )
    if not eligible:
        raise ConflictError(
            reason_code or "initial_delete_unavailable",
            reason or "不能初始态删除。",
        )

    from assistant_api.services import commute_lifecycle
    await commute_lifecycle.stop_plans(db, user, matter.matter_id)
    after = change.after_json or {}
    schedule_ids = (
        [after["schedule"]["schedule_id"]] if after.get("schedule") else []
    )
    todo_ids = [item["todo_id"] for item in after.get("todos") or []]
    reminder_ids = [item["reminder_id"] for item in after.get("reminders") or []]
    now = datetime.now(UTC)
    claimed = await db.execute(
        update(Matter)
        .where(
            Matter.matter_id == matter.matter_id,
            Matter.user_id == user.user_id,
            Matter.version == matter.version,
            Matter.deleted_at.is_(None),
        )
        .values(status="deleted", deleted_at=now, version=matter.version + 1)
    )
    if claimed.rowcount == 0:
        raise ConflictError("matter_changed", "事项已被修改，请刷新后再试。")
    if schedule_ids:
        await db.execute(
            update(ScheduleEvent)
            .where(
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.schedule_id.in_(schedule_ids),
                ScheduleEvent.matter_id == matter.matter_id,
                ScheduleEvent.deleted_at.is_(None),
            )
            .values(status="cancelled", deleted_at=now)
        )
        await db.execute(
            delete(ScheduleRouteResult).where(
                ScheduleRouteResult.user_id == user.user_id,
                ScheduleRouteResult.schedule_id.in_(schedule_ids),
            )
        )
    if todo_ids:
        await db.execute(
            update(MatterTodo)
            .where(
                MatterTodo.user_id == user.user_id,
                MatterTodo.matter_id == matter.matter_id,
                MatterTodo.todo_id.in_(todo_ids),
                MatterTodo.deleted_at.is_(None),
            )
            .values(deleted_at=now)
        )
    if reminder_ids:
        await db.execute(
            update(Reminder)
            .where(
                Reminder.user_id == user.user_id,
                Reminder.matter_id == matter.matter_id,
                Reminder.reminder_id.in_(reminder_ids),
                Reminder.deleted_at.is_(None),
            )
            .values(status="cancelled", cancelled_at=now, deleted_at=now)
        )
    await db.execute(
        update(MatterDraft)
        .where(
            MatterDraft.user_id == user.user_id,
            MatterDraft.matter_id == matter.matter_id,
            MatterDraft.status == "preview",
        )
        .values(status="cancelled", cancelled_at=now)
    )
    await db.commit()
    return {
        "matter_id": matter.matter_id,
        "deleted_at": now,
        "schedule_ids": schedule_ids,
        "todo_ids": todo_ids,
        "reminder_ids": reminder_ids,
    }


async def list_changes(
    db: AsyncSession, user: User, matter_id: str
) -> list[dict]:
    matter = await _get_matter(db, user, matter_id)
    current_schedule_ids = set(
        (
            await db.scalars(
                select(ScheduleEvent.schedule_id).where(
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.matter_id == matter.matter_id,
                )
            )
        ).all()
    )

    def related_exists(path: str, alias_name: str):
        values = (
            func.json_each(MatterChange.after_json, path)
            .table_valued("value")
            .alias(alias_name)
        )
        return (
            select(1)
            .select_from(values)
            .where(
                or_(
                    func.json_extract(values.c.value, "$.matter_id")
                    == matter.matter_id,
                    func.json_extract(values.c.value, "$.schedule_id").in_(
                        current_schedule_ids
                    ),
                )
            )
            .exists()
        )

    related_by_schedule = or_(
        related_exists("$.adjacent_schedules", "affected_schedule"),
        related_exists("$.affected", "affected_record"),
    )
    rows = list(
        (
            await db.scalars(
                select(MatterChange)
                .where(
                    MatterChange.user_id == user.user_id,
                    or_(
                        MatterChange.matter_id == matter.matter_id,
                        related_by_schedule,
                    ),
                )
                .order_by(MatterChange.created_at.desc())
                .limit(50)
            )
        ).all()
    )
    source_matter_ids = {row.matter_id for row in rows if row.matter_id}
    source_titles = {
        row.matter_id: row.title
        for row in (
            await db.scalars(
                select(Matter).where(
                    Matter.user_id == user.user_id,
                    Matter.matter_id.in_(source_matter_ids),
                    Matter.deleted_at.is_(None),
                )
            )
        ).all()
    }
    all_affected_matter_ids = {
        matter_id
        for change in rows
        for matter_id in _affected_matter_ids(change.after_json or {})
    }
    visible_affected_matter_ids = set(
        (
            await db.scalars(
                select(Matter.matter_id).where(
                    Matter.user_id == user.user_id,
                    Matter.matter_id.in_(all_affected_matter_ids),
                    Matter.deleted_at.is_(None),
                )
            )
        ).all()
    )
    items = []
    for change in rows:
        after = change.after_json or {}
        affected_matter_ids = [
            matter_id
            for matter_id in _affected_matter_ids(after)
            if matter_id in visible_affected_matter_ids
        ]
        is_primary = change.matter_id == matter.matter_id
        if not is_primary and change.matter_id not in source_titles:
            continue
        initial_delete_allowed = False
        if is_primary:
            if change.change_type == "create":
                initial_delete_allowed, code, reason = await _initial_delete_eligibility(
                    db, user, matter, change
                )
                eligible = False
                if initial_delete_allowed:
                    code = "initial_delete_available"
                    reason = "这是新建事项的初始状态，可使用初始态连带删除。"
            else:
                eligible, code, reason = await _change_eligibility(
                    db, user, matter, change
                )
            relation = "primary"
            schedule_id = (after.get("schedule") or {}).get("schedule_id")
        else:
            eligible = False
            code = "revert_from_source_matter"
            reason = (
                f"该变更由事项「{source_titles.get(change.matter_id) or '来源事项'}」"
                "确认，请到来源事项处理撤回。"
            )
            relation = "affected"
            linked = next(
                (
                    item
                    for key in ("adjacent_schedules", "affected")
                    for item in after.get(key) or []
                    if isinstance(item, dict)
                    and (
                        item.get("matter_id") == matter.matter_id
                        or item.get("schedule_id") in current_schedule_ids
                    )
                ),
                None,
            )
            schedule_id = linked.get("schedule_id") if linked else None
        items.append(
            {
                "change_id": change.change_id,
                "matter_id": change.matter_id,
                "source_matter_id": change.matter_id,
                "source_matter_title": source_titles.get(change.matter_id),
                "relation": relation,
                "affected_matter_ids": affected_matter_ids,
                "change_type": change.change_type,
                "draft_id": change.draft_id,
                "created_at": change.created_at,
                "schedule_id": schedule_id,
                "before": change.before_json or {},
                "after": after,
                "revertable": eligible,
                "initial_delete_allowed": initial_delete_allowed,
                "reason_code": code,
                "reason": reason,
            }
        )
    return items


async def _save_prepared_draft(db, user, body, *, matter, conflict, origin_key,
                               base_schedule=None, base_todo=None) -> dict:
    """Persist a preview and reconcile races without losing omission or per-request default choices."""
    draft = MatterDraft(
        user_id=user.user_id, kind=body["kind"],
        matter_id=matter.matter_id if matter else None, status="preview", version=1,
        payload_json=_jsonable(body), conflict_json=_jsonable(conflict) if conflict else None,
        base_matter_version=matter.version if matter else None,
        base_schedule_id=base_schedule.schedule_id if base_schedule else None,
        base_schedule_updated_at=base_schedule.updated_at if base_schedule else None,
        base_todo_id=base_todo.todo_id if base_todo else None,
        base_todo_updated_at=base_todo.updated_at if base_todo else None,
        origin_key=origin_key,
    )
    user_id = user.user_id
    identity = (draft.kind, draft.matter_id, draft.base_schedule_id, draft.base_todo_id)
    db.add(draft)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        winner = await db.scalar(select(MatterDraft).where(
            MatterDraft.user_id == user_id, MatterDraft.origin_key == origin_key))
        if winner is None:
            raise
        if ((winner.kind, winner.matter_id, winner.base_schedule_id, winner.base_todo_id) != identity
                or (winner.payload_json or {}).get("analysis", {}).get("creation_request")
                != body.get("analysis", {}).get("creation_request")
                or (winner.payload_json or {}).get('analysis',{}).get('preference_request')
                != body.get('analysis',{}).get('preference_request')):
            raise ConflictError("idempotency_key_reused", "该请求标识已用于另一项操作。")
        return _serialize_draft(winner)
    await db.refresh(draft)
    return _serialize_draft(draft)


async def create_structured_draft(db, runtime, settings, user,
                                  request: schemas.StructuredDraftRequest, *, preference_application=None,
                                  preference_request=None, memory_applications=None, execution_run_id=None) -> dict:
    """Prepare combined records with encrypted checked sources, preserving old replay payloads."""
    from assistant_api.services import memory_applications as source_records
    original = source_records.request_identity(request)
    existing = await db.scalar(select(MatterDraft).where(
        MatterDraft.user_id == user.user_id, MatterDraft.origin_key == request.idempotency_key))
    if existing is not None:
        if (existing.payload_json or {}).get("analysis", {}).get("creation_request") != original:
            raise ConflictError("idempotency_key_reused", "该请求标识已用于另一项操作。")
        if preference_request is not None and (existing.payload_json or {}).get('analysis',{}).get('preference_request')!=preference_request:
            raise ConflictError('idempotency_key_reused','该请求标识的默认项选择或明确字段已改变。')
        return _serialize_draft(existing)
    if memory_applications is None:
        resolved, memory_applications = await source_records.prepare_combination(db, user, request, execution_run_id=execution_run_id)
    else:
        # Direct operations already resolved these options, so keep only formal record fields.
        resolved = request.model_dump(exclude={
            'schedule': source_records.OPTIONS,
            'todos': {'__all__': source_records.OPTIONS},
        })
    matter = await _get_matter(db, user, request.matter_id) if request.matter_id else None
    if matter is not None:
        if matter.status not in ("active", "waiting"):
            raise ConflictError("matter_not_active", "该事项当前不可接续。")
        if matter.version != request.expected_matter_version:
            raise ConflictError("matter_changed", "该事项已被修改，请重新读取。")
    body = {key: value for key, value in resolved.items() if key not in {"idempotency_key", "matter_id", "expected_matter_version"}}
    action='更新' if matter else '创建'
    if body.get('schedule'):
        progress_text=f'{action}日程：{body["schedule"]["title"]}'
    else:
        progress_text=f'{action}待办：'+ '、'.join(item['title'] for item in body.get('todos') or [])
    body.update(kind="update" if matter else "create", matter_id=request.matter_id,
                requires_choice=False, source_text=progress_text,
                analysis={"creation_request": original})
    if memory_applications:
        body['analysis']['memory_application_envelope'] = source_records.pack(db, user, memory_applications)
    if preference_application is not None:
        body['analysis']['preference_application']=preference_application
    if preference_request is not None:
        body['analysis']['preference_request']=preference_request
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    if body.get("schedule"):
        schedule = body["schedule"]
        schedule["starts_at"] = _parse_dt(schedule["starts_at"], timezone)
        schedule["ends_at"] = _parse_dt(schedule.get("ends_at"), timezone)
        if "reminder_at" in schedule:
            schedule["reminder_at"] = _parse_dt(schedule.get("reminder_at"), timezone)
    for todo in body.get("todos") or []:
        for field in ("due_at", "reminder_at"):
            todo[field] = _parse_dt(todo.get(field), timezone)
    conflict = await _conflict_for_payload(db, runtime, user, body, settings=settings, timezone=timezone)
    body["action_plan"] = _jsonable(_build_action_plan(body))
    return await _save_prepared_draft(db, user, body, matter=matter, conflict=conflict,
                                     origin_key=request.idempotency_key)


async def create_edit_draft(
    db: AsyncSession,
    runtime: CommuteRuntime,
    settings: Settings,
    user: User,
    matter_id: str,
    payload: schemas.MatterEditRequest,
) -> dict:
    """Open one existing record with its current fields and explicit reminder dependency for editing."""

    matter = await _get_matter(db, user, matter_id)
    if matter.status not in ("active", "waiting"):
        raise ConflictError("matter_not_active", "该事项当前不可编辑。")
    existing = await db.scalar(
        select(MatterDraft).where(
            MatterDraft.user_id == user.user_id,
            MatterDraft.origin_key == payload.idempotency_key,
        )
    )
    if existing is not None:
        if existing.matter_id != matter.matter_id:
            raise ConflictError(
                "idempotency_key_reused", "该编辑请求标识已用于另一个事项。"
            )
        existing_body = existing.payload_json or {}
        existing_schedule_id = (
            existing.base_schedule_id
            or (existing_body.get("schedule") or {}).get("schedule_id")
        )
        existing_todos = existing_body.get("todos") or []
        existing_todo_id = (
            existing.base_todo_id
            or (existing_todos[0].get("todo_id") if existing_todos else None)
        )
        if payload.schedule_id and existing_schedule_id != payload.schedule_id:
            raise ConflictError(
                "idempotency_key_reused", "该编辑请求标识已用于另一条日程。"
            )
        if payload.todo_id and existing_todo_id != payload.todo_id:
            raise ConflictError(
                "idempotency_key_reused", "该编辑请求标识已用于另一条待办。"
            )
        return _serialize_draft(existing)
    timezone = await user_timezone(db, user, settings.matter_default_timezone)
    body: dict = {
        "kind": "update",
        "matter_id": matter.matter_id,
        "requires_choice": False,
        "title": None,
        "goal": None,
        "changes_note": None,
        "next_step": None,
        "schedule": None,
        "todos": [],
        "complete_todo_ids": [],
        "source_text": "直接编辑",
        "analysis": {},
    }
    base_schedule = None
    base_todo = None
    if payload.schedule_id:
        schedule = await db.scalar(
            select(ScheduleEvent).where(
                ScheduleEvent.schedule_id == payload.schedule_id,
                ScheduleEvent.user_id == user.user_id,
                ScheduleEvent.deleted_at.is_(None),
            )
        )
        if schedule is None:
            raise NotFoundError("schedule_not_found", "日程不存在。")
        if schedule.matter_id != matter.matter_id:
            raise ConflictError("schedule_not_in_matter", "该日程不属于这个事项。")
        if not can_edit_schedule(schedule.source, schedule.data_source_id):
            raise InvalidRequestError(
                "schedule_not_editable", "设备导入的日程不能在应用内改写。"
            )
        base_schedule = schedule
        body["schedule"] = {
            "schedule_id": schedule.schedule_id,
            "title": schedule.title,
            "starts_at": schedule.starts_at,
            "ends_at": schedule.ends_at,
            "location": schedule.location,
            "latitude": schedule.latitude,
            "longitude": schedule.longitude,
            "coordinate_system": schedule.coordinate_system or "unknown",
            "location_city": schedule.location_city,
            "location_address": schedule.location_address,
            "location_source": schedule.location_source,
            "location_external_id": schedule.location_external_id,
        }
        body["changes_note"] = "修改日程"
    else:
        todo = await db.scalar(
            select(MatterTodo).where(
                MatterTodo.todo_id == payload.todo_id,
                MatterTodo.matter_id == matter.matter_id,
                MatterTodo.user_id == user.user_id,
                MatterTodo.deleted_at.is_(None),
            )
        )
        if todo is None:
            raise NotFoundError("todo_not_found", "待办不存在。")
        base_todo = todo
        body["todos"] = [
            {
                **todo_records.planning_snapshot(todo),
                "todo_id": todo.todo_id,
                "title": todo.title,
                "due_at": None if todo.due_schedule_id else todo.due_at,
                "reminder_at": todo.reminder_at,
                "status": todo.status,
            }
        ]
        relative = await db.scalar(select(Reminder).where(
            Reminder.user_id == user.user_id, Reminder.todo_id == todo.todo_id,
            Reminder.status == "pending", Reminder.schedule_offset_seconds.is_not(None),
            Reminder.deleted_at.is_(None)))
        if relative is not None:
            body["todos"][0]["schedule_reminder"] = {"schedule_id": relative.schedule_id, "offset_seconds": relative.schedule_offset_seconds}
            body["todos"][0]["reminder_at"] = None
        body["changes_note"] = "修改待办时间"
    conflict = await _conflict_for_payload(
        db,
        runtime,
        user,
        body,
        settings=settings,
        timezone=timezone,
        exclude_schedule_id=(base_schedule.schedule_id if base_schedule else None),
    )
    return await _save_prepared_draft(
        db, user, body, matter=matter, conflict=conflict, origin_key=payload.idempotency_key,
        base_schedule=base_schedule, base_todo=base_todo,
    )


# ---------------------------------------------------------------------------
# today and reminders
# ---------------------------------------------------------------------------


async def today_view(
    db: AsyncSession, user: User, *, day: date, timezone: str
) -> dict:
    """Read one local day, including commute display facts and still-unacknowledged due reminders."""

    zone = ZoneInfo(timezone)
    starts = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
    ends = starts + timedelta(days=1)
    now = datetime.now(UTC)
    deleted_matter_ids = select(Matter.matter_id).where(
        Matter.user_id == user.user_id,
        Matter.deleted_at.is_not(None),
    )
    schedules = list(
        (
            await db.scalars(
                select(ScheduleEvent)
                .where(
                    ScheduleEvent.user_id == user.user_id,
                    ScheduleEvent.deleted_at.is_(None),
                    ScheduleEvent.status.notin_(("cancelled", "deleted")),
                    or_(
                        ScheduleEvent.matter_id.is_(None),
                        ScheduleEvent.matter_id.notin_(deleted_matter_ids),
                    ),
                    ScheduleEvent.starts_at < ends,
                    or_(
                        ScheduleEvent.ends_at >= starts,
                        (ScheduleEvent.ends_at.is_(None))
                        & (ScheduleEvent.starts_at >= starts),
                    ),
                )
                .order_by(ScheduleEvent.starts_at)
            )
        ).all()
    )
    reminders = list(
        (
            await db.scalars(
                select(Reminder)
                .where(
                    Reminder.user_id == user.user_id,
                    Reminder.status == "pending",
                    Reminder.deleted_at.is_(None),
                    or_(
                        Reminder.matter_id.is_(None),
                        Reminder.matter_id.notin_(deleted_matter_ids),
                    ),
                    Reminder.trigger_at < ends,
                    or_(
                        Reminder.trigger_at >= starts,
                        Reminder.trigger_at <= now,
                    ),
                )
                .order_by(Reminder.trigger_at)
            )
        ).all()
    )
    matter_ids = {row.matter_id for row in schedules if row.matter_id}
    matter_ids |= {row.matter_id for row in reminders if row.matter_id}
    matters = {
        row.matter_id: row
        for row in (
            await db.scalars(
                select(Matter).where(Matter.user_id == user.user_id)
                .where(Matter.deleted_at.is_(None))
            )
        ).all()
    }
    deadlines = list(
        (
            await db.scalars(
                select(MatterTodo)
                .join(Matter, Matter.matter_id == MatterTodo.matter_id)
                .where(
                    MatterTodo.user_id == user.user_id,
                    MatterTodo.status == "open",
                    MatterTodo.deleted_at.is_(None),
                    MatterTodo.due_at.is_not(None),
                    MatterTodo.due_at < ends,
                    Matter.deleted_at.is_(None),
                    Matter.status.in_(("active", "waiting")),
                )
                .order_by(MatterTodo.due_at)
                .limit(50)
            )
        ).all()
    )
    matter_ids |= {row.matter_id for row in deadlines}

    preview_rows = list(
        (
            await db.scalars(
                select(MatterDraft)
                .where(
                    MatterDraft.user_id == user.user_id,
                    MatterDraft.status == "preview",
                )
                .order_by(MatterDraft.updated_at.desc())
                .limit(100)
            )
        ).all()
    )
    drafts = []
    for draft in preview_rows:
        body = draft.payload_json or {}
        if draft.matter_id and (
            draft.matter_id not in matters
            or matters[draft.matter_id].deleted_at is not None
        ):
            continue
        schedule = body.get("schedule")
        if schedule:
            start = _parse_dt(schedule.get("starts_at"))
            if start is None or not (starts <= start < ends):
                continue
            impact = "拟修改日程"
        else:
            created = _as_utc(draft.created_at)
            if created is None or not (starts <= created < ends):
                continue
            impact = "拟补充进展"
        conflict = draft.conflict_json or {}
        if conflict.get("has_conflict"):
            impact = "与已有安排冲突，需用户确认调整方案"
        drafts.append(
            {
                "draft_id": draft.draft_id,
                "matter_id": draft.matter_id,
                "matter_title": (
                    matters[draft.matter_id].title
                    if draft.matter_id and draft.matter_id in matters
                    else None
                ),
                "kind": draft.kind,
                "version": draft.version,
                "updated_at": draft.updated_at,
                "schedule": schedule,
                "conflict": conflict or None,
                "impact": impact,
            }
        )
        if draft.matter_id:
            matter_ids.add(draft.matter_id)

    changes = [
        row
        for row in (
            await db.scalars(
                select(MatterChange)
                .where(
                    MatterChange.user_id == user.user_id,
                    MatterChange.created_at >= starts,
                    MatterChange.created_at < ends,
                )
                .order_by(MatterChange.created_at.desc())
                .limit(50)
            )
        ).all()
        if row.matter_id in matters and matters[row.matter_id].deleted_at is None
    ]
    matter_ids |= {row.matter_id for row in changes}

    unverified_route = {
        "status": "unverified",
        "reason_code": "no_linked_route_result",
        "message": "尚无与该日程关联的路线结果；可打开事项后重新测算。",
        "advisory_id": None,
        "duration_seconds": None,
        "mode": None,
        "fetched_at": None,
        "origin_basis": None,
    }
    schedule_items = []
    route_contexts = await schedule_routes.today_route_contexts(db, user, schedules)
    for row in schedules:
        item = _serialize_schedule(row)
        item["matter_title"] = (
            matters[row.matter_id].title
            if row.matter_id and row.matter_id in matters
            else None
        )
        linked, route_reason, origin_known, commute = route_contexts[row.schedule_id]
        item["route"] = (
            {
                "status": "available",
                "reason_code": None,
                "message": (
                    f"{'公共交通' if linked.get('mode') == 'transit' else '驾车'}"
                    f"约 {max(1, (linked.get('duration_seconds') or 0) // 60)} 分钟"
                ),
                "advisory_id": None,
                "duration_seconds": linked.get("duration_seconds"),
                "mode": linked.get("mode"),
                "fetched_at": linked.get("fetched_at"),
                "origin_basis": linked.get("origin_basis"),
            }
            if linked
            else {
                **unverified_route,
                "reason_code": route_reason or "no_linked_route_result",
                "message": schedule_routes.unverified_message(
                    route_reason or "no_linked_route_result"
                ),
            }
        )
        item["route"].update(origin_known=origin_known, commute=commute)
        schedule_items.append(item)
    reminder_items = []
    for row in reminders:
        item = _serialize_reminder(row)
        item["matter_title"] = (
            matters[row.matter_id].title
            if row.matter_id and row.matter_id in matters
            else None
        )
        reminder_items.append(item)
    change_items = []
    for change in changes:
        after = change.after_json or {}
        schedule = after.get("schedule") or {}
        parts = [
            part
            for part in (
                change.change_type,
                schedule.get("title"),
                schedule.get("starts_at"),
                schedule.get("location"),
            )
            if part
        ]
        change_items.append(
            {
                "change_id": change.change_id,
                "matter_id": change.matter_id,
                "matter_title": matters[change.matter_id].title,
                "change_type": change.change_type,
                "created_at": change.created_at,
                "summary": " / ".join(str(part) for part in parts),
            }
        )
    from assistant_api.services.capture_intake import pending_replies

    capture_replies = await pending_replies(db, user.user_id)
    capture_draft_ids = {reply['draft_id'] for reply in capture_replies if reply['draft_id']}
    drafts = [draft for draft in drafts if draft['draft_id'] not in capture_draft_ids]
    return {
        "date": day.isoformat(),
        "timezone": timezone,
        "schedules": schedule_items,
        "reminders": reminder_items,
        "pending_drafts": len(drafts),
        "deadlines": [
            {
                "todo_id": row.todo_id,
                "matter_id": row.matter_id,
                "matter_title": matters[row.matter_id].title
                if row.matter_id in matters
                else "",
                "title": row.title,
                "due_at": row.due_at,
                "status": row.status,
                "reminder_at": row.reminder_at,
            }
            for row in deadlines
        ],
        "drafts": drafts,
        "capture_replies": capture_replies,
        "changes": change_items,
    }


async def list_reminders(
    db: AsyncSession,
    user: User,
    *,
    starts_at: datetime | None,
    ends_at: datetime | None,
    status: str | None,
) -> list[dict]:
    """List visible reminders and filter by the projected four-state lifecycle."""

    deleted_matter_ids = select(Matter.matter_id).where(
        Matter.user_id == user.user_id,
        Matter.deleted_at.is_not(None),
    )
    query = select(Reminder).where(
        Reminder.user_id == user.user_id,
        Reminder.deleted_at.is_(None),
        or_(
            Reminder.matter_id.is_(None),
            Reminder.matter_id.notin_(deleted_matter_ids),
        ),
    )
    if starts_at is not None:
        query = query.where(Reminder.trigger_at >= ensure_aware(starts_at))
    if ends_at is not None:
        query = query.where(Reminder.trigger_at < ensure_aware(ends_at))
    rows = list((await db.scalars(query.order_by(Reminder.trigger_at))).all())
    items = [_serialize_reminder(row) for row in rows]
    if status is None:
        return items
    if status == "pending":
        return [item for item in items if item["status"] in ("scheduled", "due")]
    return [item for item in items if item["status"] == status]


async def acknowledge_reminder(
    db: AsyncSession, user: User, reminder_id: str
) -> dict:
    """Mark one due reminder as seen without duplicating acknowledgement."""

    reminder = await db.scalar(
        select(Reminder).where(
            Reminder.reminder_id == reminder_id,
            Reminder.user_id == user.user_id,
            Reminder.deleted_at.is_(None),
        )
    )
    if reminder is None:
        raise NotFoundError("reminder_not_found", "提醒不存在。")
    if reminder.matter_id:
        matter = await db.scalar(
            select(Matter).where(
                Matter.matter_id == reminder.matter_id,
                Matter.user_id == user.user_id,
                Matter.deleted_at.is_(None),
            )
        )
        if matter is None:
            raise NotFoundError("reminder_not_found", "提醒不存在。")
    if reminder.status == "cancelled":
        raise ConflictError("reminder_cancelled", "该提醒已取消。")
    if reminder.acknowledged_at is not None or reminder.status == "completed":
        return _serialize_reminder(reminder)
    now = datetime.now(UTC)
    if ensure_aware(reminder.trigger_at) > now:
        raise ConflictError("reminder_not_due", "提醒尚未到点，不能标记为已知晓。")
    result = await db.execute(
        update(Reminder)
        .where(
            Reminder.reminder_id == reminder.reminder_id,
            Reminder.user_id == user.user_id,
            Reminder.status == "pending",
            Reminder.acknowledged_at.is_(None),
            Reminder.trigger_at <= now,
            Reminder.deleted_at.is_(None),
        )
        .values(status="completed", completed_at=now, acknowledged_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        await db.rollback()
        fresh = await db.scalar(
            select(Reminder).where(
                Reminder.reminder_id == reminder.reminder_id,
                Reminder.user_id == user.user_id,
                Reminder.deleted_at.is_(None),
            )
        )
        if fresh is None:
            raise NotFoundError("reminder_not_found", "提醒不存在。")
        if fresh.acknowledged_at is not None or fresh.status == "completed":
            return _serialize_reminder(fresh)
        raise ConflictError("reminder_changed", "提醒状态已变化，请刷新后再试。")
    await db.commit()
    await db.refresh(reminder)
    return _serialize_reminder(reminder)
