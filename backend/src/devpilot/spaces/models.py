from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base


class Role(StrEnum):
    OWNER = "owner"
    MAINTAINER = "maintainer"
    MEMBER = "member"
    VIEWER = "viewer"


class Space(Base):
    __tablename__ = "spaces"
    __table_args__ = (
        CheckConstraint("revision > 0 AND acl_revision > 0", name="ck_space_revisions"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100))
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    default_product_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    active_embedding_profile: Mapped[str | None] = mapped_column(String(200), nullable=True)
    corpus_revision: Mapped[int] = mapped_column(default=0, server_default="0")
    acl_revision: Mapped[int] = mapped_column(default=1, server_default="1")
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SpaceMember(Base):
    __tablename__ = "space_members"
    __table_args__ = (
        CheckConstraint("role IN ('owner','maintainer','member','viewer')", name="ck_member_role"),
        CheckConstraint("revision > 0 AND memory_revision >= 0", name="ck_member_revisions"),
        Index("uq_space_owner", "space_id", unique=True, postgresql_where=text("role = 'owner'")),
        Index("ix_space_members_user", "user_id", "space_id"),
    )

    space_id: Mapped[UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    memory_revision: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
