"""Account-owned topic identities and independent references to original evidence."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from assistant_api.models.base import Base, TimestampMixin


class ConversationTopic(TimestampMixin, Base):
    """A durable topic; discussion age changes only when a user-visible turn is linked."""

    __tablename__ = "conversation_topics"
    __table_args__ = (
        Index("ix_topic_owner_activity", "user_id", "status", "last_discussed_at"),
        CheckConstraint("length(topic_summary) <= 500"),
        CheckConstraint(
            "topic_type in ('formal','temporary') AND ((topic_type='formal')=(matter_id IS NOT NULL))"
        ),
    )
    # Generate the UUID in SQLite so direct SQL and ORM callers share the same identity rule.
    topic_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        server_default=text(
            "(lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || "
            "substr(hex(randomblob(2)), 2) || '-' || substr('89ab', (random() & 3) + 1, 1) || "
            "substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))))"
        ),
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"))
    topic_type: Mapped[str] = mapped_column(String(12))
    matter_id: Mapped[str | None] = mapped_column(ForeignKey("matters.matter_id"))
    topic_title: Mapped[str] = mapped_column(String(80))
    topic_scope: Mapped[str] = mapped_column(String(240))
    topic_summary: Mapped[str] = mapped_column(String(500), default="")
    summary_facts: Mapped[list] = mapped_column(JSON, default=list)
    summary_version: Mapped[int] = mapped_column(default=1)
    status: Mapped[str] = mapped_column(String(12), default="active")
    redirect_topic_id: Mapped[str | None] = mapped_column(ForeignKey("conversation_topics.topic_id"))
    last_discussed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TopicSourceRun(Base):
    """One original conversation may support several topics; retain moved link provenance."""

    __tablename__ = "topic_source_runs"
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("conversation_topics.topic_id", ondelete="CASCADE"), primary_key=True
    )
    local_run_id: Mapped[str] = mapped_column(
        ForeignKey("nexus_runs.local_run_id", ondelete="CASCADE"), primary_key=True, index=True
    )
    previous_topic_ids: Mapped[list] = mapped_column(JSON, default=list)


class TopicBusinessEntity(Base):
    """Reference only an entity identified by the original user-visible turn."""

    __tablename__ = "topic_business_entities"
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("conversation_topics.topic_id", ondelete="CASCADE"), primary_key=True
    )
    local_run_id: Mapped[str] = mapped_column(
        ForeignKey("nexus_runs.local_run_id", ondelete="CASCADE"), primary_key=True
    )
    entity_id: Mapped[str] = mapped_column(String(128), primary_key=True)


class TopicBusinessReceipt(Base):
    """Keep the run to which the local receipt belongs, including legacy step identifiers."""

    __tablename__ = "topic_business_receipts"
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("conversation_topics.topic_id", ondelete="CASCADE"), primary_key=True
    )
    local_run_id: Mapped[str] = mapped_column(
        ForeignKey("nexus_runs.local_run_id", ondelete="CASCADE"), primary_key=True
    )
    receipt_id: Mapped[str] = mapped_column(String(128), primary_key=True)


class TopicAlias(Base):
    """An alternate name belongs to a stable topic; different topics may share a name."""

    __tablename__ = "topic_aliases"
    topic_id: Mapped[str] = mapped_column(
        ForeignKey("conversation_topics.topic_id", ondelete="CASCADE"), primary_key=True
    )
    alias: Mapped[str] = mapped_column(String(80), primary_key=True)
