"""Account-scoped completion order, recoverable analysis batches and daily spending reservations."""

from datetime import date, datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from assistant_api.models.base import Base, new_id


class ConversationMemoryAccount(Base):
    """Allocate sequence numbers under SQLite's short write lock and retain a contiguous cursor."""

    __tablename__ = "conversation_memory_accounts"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), primary_key=True)
    next_sequence: Mapped[int] = mapped_column(default=1)
    memory_processed_through_sequence: Mapped[int] = mapped_column(default=0)
    # This is the user's independent preference. The service must also be explicitly enabled.
    analysis_authorized: Mapped[bool] = mapped_column(default=True)
    analysis_version: Mapped[int] = mapped_column(default=0, server_default="0")
    last_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConversationMemoryEvent(Base):
    """Point to one visible run, never copy its model prompt or business data."""

    __tablename__ = "conversation_memory_events"
    __table_args__ = (
        UniqueConstraint("user_id", "local_run_id"),
        Index("ix_memory_events_pending", "user_id", "state", "memory_event_sequence"),
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), primary_key=True)
    memory_event_sequence: Mapped[int] = mapped_column(primary_key=True)
    local_run_id: Mapped[str] = mapped_column(ForeignKey("nexus_runs.local_run_id"))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(32))
    batch_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversation_memory_batches.batch_id"), index=True
    )


class ConversationMemoryBatch(Base):
    """Freeze input membership and model results; one unfinished batch per authorized account."""

    __tablename__ = "conversation_memory_batches"
    __table_args__ = (
        Index(
            "uq_memory_batch_open",
            "user_id",
            unique=True,
            sqlite_where=text("finished_at IS NULL"),
        ),
    )
    batch_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), index=True)
    first_sequence: Mapped[int]
    last_sequence: Mapped[int]
    state: Mapped[str] = mapped_column(String(24), index=True, default="ready")
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_generation: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovery_only: Mapped[bool] = mapped_column(default=False)
    attempts: Mapped[int] = mapped_column(default=0)
    request_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    model_execution_id: Mapped[str | None] = mapped_column(String(128))
    input_envelope: Mapped[bytes | None] = mapped_column(LargeBinary)
    output_envelope: Mapped[bytes | None] = mapped_column(LargeBinary)
    budget_date: Mapped[date | None]
    reserved_tokens: Mapped[int] = mapped_column(default=0)
    reserved_cost_micros: Mapped[int] = mapped_column(default=0)
    callback_error_code: Mapped[str | None] = mapped_column(String(48))
    error_code: Mapped[str | None] = mapped_column(String(48))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConversationMemoryDailyUsage(Base):
    """Account usage includes unresolved paid reservations until reconciliation."""

    __tablename__ = "conversation_memory_daily_usage"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), primary_key=True)
    budget_date: Mapped[date] = mapped_column(primary_key=True)
    calls: Mapped[int] = mapped_column(default=0)
    tokens: Mapped[int] = mapped_column(default=0)
    cost_micros: Mapped[int] = mapped_column(default=0)
