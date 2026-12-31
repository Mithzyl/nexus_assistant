"""Import every model so metadata is complete before create_all or migrations run."""

from assistant_api.models.base import Base
from assistant_api.models.next_actions import UserAvailability, NextActionState, NextActionCommandReceipt
from assistant_api.models.memory import MemoryEntry, MemoryScope, MemoryVersion, MemoryOperation, BusinessMemoryApplication
from assistant_api.models.browser_push import BrowserPushSubscription, BrowserPushDelivery
from assistant_api.models.bark import BarkReminderSetting
from assistant_api.models.bridge import AgentResponseReceipt, NexusRun, ToolCallReceipt, UserAsk
from assistant_api.models.business import BusinessRecord, Note, ScheduleEvent, TaskItem
from assistant_api.models.calendar import CalendarSubscription
from assistant_api.models.content import (
    ContentItem,
    ContentSource,
    ContentSourceScope,
    ContentSyncBatch,
    SyncUploadToken,
)
from assistant_api.models.commute import (
    AdvisoryAction,
    CommuteAdvisory,
    CommuteCheck,
    CommuteEtaSnapshot,
    CommuteIdempotencyKey,
    CommuteInstance,
    CommuteLease,
    CommutePlan,
    CommuteWeatherSnapshot,
    ServiceHeartbeat,
    NotificationOutbox,
    PushAttempt,
    PushDevice,
)
from assistant_api.models.identity import NexusIdentityLink, User, UserProfile, UserSession
from assistant_api.models.matter import (
    MATTER_STATUSES,
    SYNC_STATUSES,
    TODO_STATUSES,
    Matter,
    MatterChange,
    MatterDraft,
    MatterProgress,
    MatterTodo,
    Reminder,
    ScheduleRouteResult,
)

__all__ = [
    "UserAvailability", "NextActionState", "NextActionCommandReceipt",
    "AdvisoryAction",
    "Base",
    "BarkReminderSetting",
    "BusinessRecord",
    "CalendarSubscription",
    "CommuteAdvisory",
    "ContentItem",
    "ContentSource",
    "ContentSourceScope",
    "ContentSyncBatch",
    "SyncUploadToken",
    "CommuteCheck",
    "CommuteEtaSnapshot",
    "CommuteIdempotencyKey",
    "CommuteInstance",
    "CommuteLease",
    "CommutePlan",
    "CommuteWeatherSnapshot",
    "ServiceHeartbeat",
    "MATTER_STATUSES",
    "MemoryEntry",
    "MemoryScope",
    "MemoryVersion",
    "MemoryOperation",
    "Matter",
    "MatterChange",
    "MatterDraft",
    "MatterProgress",
    "MatterTodo",
    "NexusIdentityLink",
    "NexusRun",
    "Reminder",
    "SYNC_STATUSES",
    "TODO_STATUSES",
    "Note",
    "NotificationOutbox",
    "PushAttempt",
    "PushDevice",
    "ScheduleEvent",
    "ScheduleRouteResult",
    "TaskItem",
    "ToolCallReceipt",
    "User",
    "UserAsk",
    "UserProfile",
    "UserSession",
]

from assistant_api.models.follow_up import FollowUp, FollowUpExecution, BusinessChangeEvent
from assistant_api.models.supplement import MatterSupplement, SupplementText

__all__ += ["MatterSupplement", "SupplementText"]

from assistant_api.models.display_card import DisplayCard

__all__ += ["DisplayCard"]

from assistant_api.models.image_attachment import ImageAttachment

__all__ += ["ImageAttachment"]

from assistant_api.models.markdown_attachment import MarkdownAttachment

__all__ += ["MarkdownAttachment"]

from assistant_api.models import conversation_memory, conversation_topics
