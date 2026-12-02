"""Database models for the re-labelling service.

All measurements are stored as integer millimetres.  Tags keep their whole
history: ``issued`` -> ``pending`` -> ``revealed``.  A revealed tag no longer
reserves its piece or slot, but it stays in the table as an audit record.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Base(DeclarativeBase):
    pass


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tolerance_mm: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    pieces: Mapped[list[Piece]] = relationship(
        back_populates="batch", order_by="Piece.id", cascade="all, delete-orphan"
    )
    slots: Mapped[list[Slot]] = relationship(
        back_populates="batch", order_by="Slot.id", cascade="all, delete-orphan"
    )
    tags: Mapped[list[Tag]] = relationship(
        back_populates="batch", order_by="Tag.id", cascade="all, delete-orphan"
    )

    __table_args__ = (CheckConstraint("tolerance_mm >= 0", name="ck_tolerance_nonnegative"),)


class Piece(Base):
    __tablename__ = "pieces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    temp_no: Mapped[str] = mapped_column(String(60), nullable=False)
    length_a: Mapped[int] = mapped_column(Integer, nullable=False)
    length_b: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    batch: Mapped[Batch] = relationship(back_populates="pieces")
    tags: Mapped[list[Tag]] = relationship(back_populates="piece", order_by="Tag.id")

    __table_args__ = (
        UniqueConstraint("batch_id", "temp_no", name="uq_piece_batch_temp_no"),
        CheckConstraint("length_a >= 0 AND length_b >= 0", name="ck_piece_lengths"),
    )


class Slot(Base):
    __tablename__ = "slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    slot_no: Mapped[str] = mapped_column(String(60), nullable=False)
    length_a: Mapped[int] = mapped_column(Integer, nullable=False)
    length_b: Mapped[int] = mapped_column(Integer, nullable=False)

    batch: Mapped[Batch] = relationship(back_populates="slots")
    tags: Mapped[list[Tag]] = relationship(back_populates="slot", order_by="Tag.id")

    __table_args__ = (
        UniqueConstraint("batch_id", "slot_no", name="uq_slot_batch_slot_no"),
        CheckConstraint("length_a >= 0 AND length_b >= 0", name="ck_slot_lengths"),
    )


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    piece_id: Mapped[int] = mapped_column(
        ForeignKey("pieces.id", ondelete="CASCADE"), nullable=False
    )
    slot_id: Mapped[int] = mapped_column(
        ForeignKey("slots.id", ondelete="CASCADE"), nullable=False
    )
    # issued = 已发签, pending = 待揭, revealed = 已揭掉
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="issued")
    issued_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    batch: Mapped[Batch] = relationship(back_populates="tags")
    piece: Mapped[Piece] = relationship(back_populates="tags")
    slot: Mapped[Slot] = relationship(back_populates="tags")

    __table_args__ = (
        CheckConstraint(
            "status IN ('issued', 'pending', 'revealed')", name="ck_tag_status"
        ),
        # One piece / one slot may hold at most one live (non-revealed) tag.
        Index(
            "uq_tag_active_piece",
            "piece_id",
            unique=True,
            sqlite_where=text("status IN ('issued', 'pending')"),
        ),
        Index(
            "uq_tag_active_slot",
            "slot_id",
            unique=True,
            sqlite_where=text("status IN ('issued', 'pending')"),
        ),
    )
