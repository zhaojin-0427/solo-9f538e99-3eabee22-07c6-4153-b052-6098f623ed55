"""Database models for the re-labelling service.

All measurements are stored as integer millimetres.  Tags keep their whole
history: ``issued`` -> ``pending`` -> ``revealed``.  A revealed tag no longer
reserves its piece or slot, but it stays in the table as an audit record.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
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


# --------------------------------------------------------------------------- #
# 送修 (repair dispatch) domain
#
# Physical cut panels (裁片) are sewn to neighbouring panels by seams
# (接缝).  A panel may be *fixed to the garment body* (固定片,
# ``fixed_to_body=True``); the body itself is the root of the sewing graph
# and is not stored as a row.  Seams have a live state:
#
#   ``closed`` = 合 / 已缝好 (the panels are sewn together)
#   ``open``   = 开 / 已开缝 (the seam has been unpicked)
#
# A repair order (送修单) covers exactly the connected component of the
# target panel reachable through *closed* seams at booking time.  The order
# is created only when that component contains no fixed panel (i.e. the
# whole group is detached from the body).  While an order is ``open`` its
# panels cannot have seams toggled and cannot be put on another order.
# Returning the order by its number releases the panels but leaves every
# seam (including the seams inside the group) untouched.
# --------------------------------------------------------------------------- #


class RepairBatch(Base):
    """A batch of physical panels registered for the repair workflow."""

    __tablename__ = "repair_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Human-readable batch code; NULL means the service assigns ``RB-<id>``.
    batch_no: Mapped[str | None] = mapped_column(String(60), unique=True, nullable=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    pieces: Mapped[list[RepairPiece]] = relationship(
        back_populates="batch", order_by="RepairPiece.id", cascade="all, delete-orphan"
    )
    seams: Mapped[list[RepairSeam]] = relationship(
        back_populates="batch", order_by="RepairSeam.id", cascade="all, delete-orphan"
    )
    orders: Mapped[list[RepairOrder]] = relationship(
        back_populates="batch", order_by="RepairOrder.id", cascade="all, delete-orphan"
    )
    events: Mapped[list[RepairEvent]] = relationship(
        back_populates="batch", order_by="RepairEvent.id", cascade="all, delete-orphan"
    )


class RepairPiece(Base):
    """A physical cut panel identified by its workshop temporary number."""

    __tablename__ = "repair_pieces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("repair_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    temp_no: Mapped[str] = mapped_column(String(60), nullable=False)
    # 固定在衣身上的片 (anchor panel attached to the garment body).
    fixed_to_body: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The currently open repair order id covering this piece; NULL when free.
    # Plain integer (no FK constraint) to avoid a circular FK with orders.
    active_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    batch: Mapped[RepairBatch] = relationship(back_populates="pieces")

    __table_args__ = (
        UniqueConstraint("batch_id", "temp_no", name="uq_repair_piece_batch_temp_no"),
    )


class RepairSeam(Base):
    """A seam between two registered panels, with its current open/closed state."""

    __tablename__ = "repair_seams"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("repair_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seam_no: Mapped[str | None] = mapped_column(String(60), nullable=True)
    piece_a_id: Mapped[int] = mapped_column(
        ForeignKey("repair_pieces.id", ondelete="CASCADE"), nullable=False
    )
    piece_b_id: Mapped[int] = mapped_column(
        ForeignKey("repair_pieces.id", ondelete="CASCADE"), nullable=False
    )
    # closed = 合 (sewn), open = 开 (unpicked)
    state: Mapped[str] = mapped_column(String(8), nullable=False, default="closed")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    batch: Mapped[RepairBatch] = relationship(back_populates="seams")
    piece_a: Mapped[RepairPiece] = relationship(foreign_keys=[piece_a_id])
    piece_b: Mapped[RepairPiece] = relationship(foreign_keys=[piece_b_id])

    __table_args__ = (
        UniqueConstraint("batch_id", "seam_no", name="uq_repair_seam_batch_no"),
        CheckConstraint("state IN ('open', 'closed')", name="ck_repair_seam_state"),
        CheckConstraint(
            "piece_a_id <> piece_b_id", name="ck_repair_seam_endpoints_distinct"
        ),
        Index("ix_repair_seam_piece_a", "piece_a_id"),
        Index("ix_repair_seam_piece_b", "piece_b_id"),
    )


class RepairOrder(Base):
    """One repair dispatch note (送修单) for a whole detached group."""

    __tablename__ = "repair_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Human-facing order number, e.g. ``RX-000001``; assigned from the id.
    order_no: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("repair_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_piece_id: Mapped[int] = mapped_column(
        ForeignKey("repair_pieces.id", ondelete="RESTRICT"), nullable=False
    )
    # open = 送修中, returned = 已整组归还
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    return_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    returned_at: Mapped[str | None] = mapped_column(String(40), nullable=True)

    batch: Mapped[RepairBatch] = relationship(back_populates="orders")
    target_piece: Mapped[RepairPiece] = relationship(foreign_keys=[target_piece_id])
    items: Mapped[list[RepairOrderItem]] = relationship(
        back_populates="order", order_by="RepairOrderItem.id", cascade="all, delete-orphan"
    )
    booked_seams: Mapped[list[RepairOrderSeam]] = relationship(
        back_populates="order", order_by="RepairOrderSeam.id", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint("status IN ('open', 'returned')", name="ck_repair_order_status"),
    )


class RepairOrderItem(Base):
    """A panel covered by an order, with the temp number as booked snapshot."""

    __tablename__ = "repair_order_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("repair_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    piece_id: Mapped[int] = mapped_column(
        ForeignKey("repair_pieces.id", ondelete="RESTRICT"), nullable=False
    )
    temp_no: Mapped[str] = mapped_column(String(60), nullable=False)
    fixed_to_body: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # False while the order is open; flipped to True on return so a later
    # repair round can create fresh active items for the same panel.
    released: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    order: Mapped[RepairOrder] = relationship(back_populates="items")

    __table_args__ = (
        # At most one unreleased (active) order item per panel.
        Index(
            "uq_repair_order_active_piece",
            "piece_id",
            unique=True,
            sqlite_where=text("released = 0"),
        ),
    )


class RepairOrderSeam(Base):
    """Snapshot of a group-internal seam at the moment the order is booked."""

    __tablename__ = "repair_order_seams"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("repair_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seam_id: Mapped[int] = mapped_column(
        ForeignKey("repair_seams.id", ondelete="RESTRICT"), nullable=False
    )
    seam_no: Mapped[str | None] = mapped_column(String(60), nullable=True)
    piece_a_temp_no: Mapped[str] = mapped_column(String(60), nullable=False)
    piece_b_temp_no: Mapped[str] = mapped_column(String(60), nullable=False)
    state_at_booking: Mapped[str] = mapped_column(String(8), nullable=False, default="closed")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    order: Mapped[RepairOrder] = relationship(back_populates="booked_seams")

    __table_args__ = (
        UniqueConstraint("order_id", "seam_id", name="uq_repair_order_seam"),
    )


class RepairEvent(Base):
    """Append-only audit trail for registration, seam toggles and orders."""

    __tablename__ = "repair_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("repair_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    order_no: Mapped[str | None] = mapped_column(String(40), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)

    batch: Mapped[RepairBatch] = relationship(back_populates="events")
