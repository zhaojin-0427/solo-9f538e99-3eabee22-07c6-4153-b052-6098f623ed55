"""Business services: entry, issuing, re-measuring and tag reveal.

Tag state machine::

    (none) --发签--> issued --复测后失去唯一证明--> pending --揭签--> revealed
    (none) --整批配不齐--> (none, 停发)
    issued --整批配不齐--> pending

* ``issued``   (已发签) reserves its piece + slot; its pairing is provably
  the same slot in every full matching of the batch.
* ``pending``  (待揭)   reserves its piece + slot until someone physically
  confirms the reveal; it is never re-pointed or auto-released.
* ``revealed`` (已揭掉) releases piece + slot and remains as an audit row.

Issuing is a pass over the **currently booked** dimensions: the dimensions
entered when the batch was recorded, or the corrected values after a
re-measure.  A piece is issued a tag only when every full matching of the
batch pairs it with the same slot.  Re-measuring only corrects dimensions and
demotes tags; the issue endpoint can then be called to issue tags newly proven
by the corrected evidence.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .matching import Analysis, analyze
from .matching import Piece as MPiece
from .matching import Slot as MSlot
from .models import Batch, Piece, Slot, Tag, utc_now
from .schemas import (
    BatchCreate,
    BatchDetail,
    BatchSummary,
    IssueResult,
    PieceOut,
    PiecePatch,
    RemeasureResult,
    RevealResult,
    SlotOut,
    TagOut,
)

ACTIVE_STATUSES = ("issued", "pending")


class ServiceError(Exception):
    """A business-rule violation mapped to an HTTP status by the API layer."""

    def __init__(
        self,
        message: str,
        status_code: int = 409,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        # Optional structured payload (e.g. the group/path that blocked a
        # repair order) returned as ``details`` in the error response.
        self.details = details


# --------------------------------------------------------------------------- #
# Lookups and serialisation
# --------------------------------------------------------------------------- #


def get_batch(session: Session, batch_id: int) -> Batch:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise ServiceError(f"批次 {batch_id} 不存在", 404)
    return batch


def get_piece(session: Session, batch_id: int, piece_id: int) -> Piece:
    piece = session.get(Piece, piece_id)
    if piece is None or piece.batch_id != batch_id:
        raise ServiceError(f"裁片 {piece_id} 不存在于批次 {batch_id}", 404)
    return piece


def get_tag(session: Session, tag_id: int) -> Tag:
    tag = session.get(Tag, tag_id)
    if tag is None:
        raise ServiceError(f"签 {tag_id} 不存在", 404)
    return tag


def active_tags(session: Session, batch_id: int) -> list[Tag]:
    return list(
        session.scalars(
            select(Tag)
            .where(Tag.batch_id == batch_id, Tag.status.in_(ACTIVE_STATUSES))
            .order_by(Tag.id)
        )
    )


def _tag_out(tag: Tag) -> TagOut:
    return TagOut(
        id=tag.id,
        piece_id=tag.piece_id,
        temp_no=tag.piece.temp_no,
        slot_id=tag.slot_id,
        slot_no=tag.slot.slot_no,
        status=tag.status,  # type: ignore[arg-type]
        issued_at=tag.issued_at,
        updated_at=tag.updated_at,
        note=tag.note,
    )


def _piece_out(piece: Piece) -> PieceOut:
    return PieceOut(
        id=piece.id,
        temp_no=piece.temp_no,
        length_a=piece.length_a,
        length_b=piece.length_b,
        updated_at=piece.updated_at,
    )


def _slot_out(slot: Slot) -> SlotOut:
    return SlotOut(
        id=slot.id,
        slot_no=slot.slot_no,
        length_a=slot.length_a,
        length_b=slot.length_b,
    )


def batch_summary(session: Session, batch: Batch) -> BatchSummary:
    tags = list(session.scalars(select(Tag).where(Tag.batch_id == batch.id)))
    return BatchSummary(
        id=batch.id,
        tolerance_mm=batch.tolerance_mm,
        created_at=batch.created_at,
        piece_count=len(batch.pieces),
        slot_count=len(batch.slots),
        issued_count=sum(t.status == "issued" for t in tags),
        pending_count=sum(t.status == "pending" for t in tags),
    )


def batch_detail(session: Session, batch: Batch) -> BatchDetail:
    return BatchDetail(
        batch=batch_summary(session, batch),
        pieces=[_piece_out(p) for p in sorted(batch.pieces, key=lambda x: x.id)],
        slots=[_slot_out(s) for s in sorted(batch.slots, key=lambda x: x.id)],
        # Every tag is shown, including revealed ones (status tells the state).
        tags=[_tag_out(t) for t in sorted(batch.tags, key=lambda x: x.id)],
    )


# --------------------------------------------------------------------------- #
# Whole-batch analysis helpers
# --------------------------------------------------------------------------- #


def _matching_inputs(batch: Batch) -> tuple[list[MPiece], list[MSlot]]:
    pieces = [
        MPiece(id=p.id, temp_no=p.temp_no, length_a=p.length_a, length_b=p.length_b)
        for p in sorted(batch.pieces, key=lambda x: x.id)
    ]
    slots = [
        MSlot(id=s.id, slot_no=s.slot_no, length_a=s.length_a, length_b=s.length_b)
        for s in sorted(batch.slots, key=lambda x: x.id)
    ]
    return pieces, slots


def analyze_batch(batch: Batch) -> tuple[Analysis, list[MPiece], list[MSlot]]:
    pieces, slots = _matching_inputs(batch)
    return analyze(pieces, slots, batch.tolerance_mm), pieces, slots


def _demote_unproven_issued(
    session: Session,
    tags: list[Tag],
    analysis: Analysis,
    pieces: list[MPiece],
    slots: list[MSlot],
    note: str,
) -> list[Tag]:
    """Turn an ``issued`` tag into ``pending`` when its pairing is not forced.

    Only pairings present in every full matching keep their issued status.  If
    the batch has no full matching at all, every issued tag is demoted.
    """
    piece_index = {p.id: i for i, p in enumerate(pieces)}
    slot_index = {s.id: i for i, s in enumerate(slots)}
    demoted: list[Tag] = []
    for tag in tags:
        if tag.status != "issued":
            continue
        pi = piece_index.get(tag.piece_id)
        si = slot_index.get(tag.slot_id)
        if (
            analysis.matchable
            and pi is not None
            and si is not None
            and analysis.forced.get(pi) == si
        ):
            continue
        tag.status = "pending"
        tag.note = note
        tag.updated_at = utc_now()
        demoted.append(tag)
    if demoted:
        session.flush()
    return demoted


def _issue_forced_pairs(
    session: Session,
    batch: Batch,
    analysis: Analysis,
    pieces: list[MPiece],
    slots: list[MSlot],
    note: str,
) -> tuple[list[Tag], int]:
    """Issue tags for forced pairs whose piece and slot are both unreserved.

    Returns the new tags and the number of forced pairs skipped because the
    slot is still reserved by a pending tag (reservations are honoured).
    """
    reserved_by_piece = {t.piece_id: t for t in active_tags(session, batch.id)}
    reserved_by_slot = {t.slot_id: t for t in reserved_by_piece.values()}
    new_tags: list[Tag] = []
    blocked = 0
    # A tag already on the piece (issued or pending) keeps its reservation and
    # prevents a second tag; a pending tag on a different slot also blocks a
    # new pairing until it is explicitly revealed.
    for pi, si in sorted(analysis.forced.items()):
        piece = pieces[pi]
        slot = slots[si]
        if piece.id in reserved_by_piece:
            continue  # already reserved, issued or pending
        if slot.id in reserved_by_slot:
            blocked += 1
            continue
        tag = Tag(
            batch_id=batch.id,
            piece_id=piece.id,
            slot_id=slot.id,
            status="issued",
            note=note,
        )
        session.add(tag)
        reserved_by_piece[piece.id] = tag
        reserved_by_slot[slot.id] = tag
        new_tags.append(tag)
    if new_tags:
        session.flush()
    return new_tags, blocked


def _issue_pass(session: Session, batch: Batch) -> IssueResult:
    """Run demotion then issuing over the booked dimensions, flush only."""
    analysis, pieces, slots = analyze_batch(batch)
    active_before = active_tags(session, batch.id)
    _demote_unproven_issued(
        session,
        active_before,
        analysis,
        pieces,
        slots,
        "整批配不齐或失去唯一证明，待揭",
    )

    if not analysis.matchable:
        session.flush()
        pending = [t for t in active_tags(session, batch.id) if t.status == "pending"]
        message = (
            "整批配不齐，停发；已发签全列为待揭。"
            if active_before
            else "整批配不齐，停发。"
        )
        return IssueResult(
            batch_id=batch.id,
            matchable=False,
            newly_issued=[],
            issued=[],
            pending=[_tag_out(t) for t in pending],
            message=message,
        )

    new_tags, blocked = _issue_forced_pairs(
        session,
        batch,
        analysis,
        pieces,
        slots,
        note=(
            f"容差 {batch.tolerance_mm} mm 内两处缝边均匹配，"
            "且在每种整批配法中对应同一片位"
        ),
    )
    session.flush()
    pending = [t for t in active_tags(session, batch.id) if t.status == "pending"]
    issued_now = [t for t in active_tags(session, batch.id) if t.status == "issued"]
    message: str | None = None
    if blocked:
        message = f"{blocked} 个可发签配对因裁片或片位被待揭签占用，暂缓发签。"
    elif not new_tags and not pending:
        message = "没有新的可发签裁片；其余裁片在整批配法中不能唯一对应片位。"
    return IssueResult(
        batch_id=batch.id,
        matchable=True,
        newly_issued=[_tag_out(t) for t in new_tags],
        issued=[_tag_out(t) for t in issued_now],
        pending=[_tag_out(t) for t in pending],
        message=message,
    )


# --------------------------------------------------------------------------- #
# Entry
# --------------------------------------------------------------------------- #


def create_batch(session: Session, payload: BatchCreate) -> BatchDetail:
    """Record the batch and immediately issue tags from the booked sizes.

    "发签按入账时的尺寸判断": the issuing pass runs on the dimensions as
    recorded.  Re-measuring later only corrects dimensions and demotes tags;
    ``POST /batches/{id}/issue`` can re-run the pass afterwards.
    """
    batch = Batch(tolerance_mm=payload.tolerance_mm)
    for item in payload.pieces:
        batch.pieces.append(
            Piece(length_a=item.length_a, length_b=item.length_b, temp_no=item.temp_no)
        )
    for item in payload.slots:
        batch.slots.append(
            Slot(length_a=item.length_a, length_b=item.length_b, slot_no=item.slot_no)
        )
    session.add(batch)
    session.flush()
    _issue_pass(session, batch)
    session.commit()
    session.refresh(batch)
    return batch_detail(session, batch)


def list_batches(session: Session) -> list[BatchSummary]:
    return [
        batch_summary(session, b)
        for b in session.scalars(select(Batch).order_by(Batch.id))
    ]


# --------------------------------------------------------------------------- #
# Issue / 补签
# --------------------------------------------------------------------------- #


def issue_batch(session: Session, batch_id: int) -> IssueResult:
    batch = get_batch(session, batch_id)
    result = _issue_pass(session, batch)
    session.commit()
    return result


# --------------------------------------------------------------------------- #
# Re-measure / 复测
# --------------------------------------------------------------------------- #


def remeasure_piece(
    session: Session, batch_id: int, piece_id: int, patch: PiecePatch
) -> RemeasureResult:
    """Correct a piece's booked dimensions and re-check the whole batch.

    Tags that lose their unique proof become pending and keep reserving their
    piece and slot.  This operation never issues new tags; call the issue
    endpoint afterwards for the corrected evidence.
    """
    batch = get_batch(session, batch_id)
    piece = get_piece(session, batch_id, piece_id)
    changed = False
    if patch.length_a is not None and patch.length_a != piece.length_a:
        piece.length_a = patch.length_a
        changed = True
    if patch.length_b is not None and patch.length_b != piece.length_b:
        piece.length_b = patch.length_b
        changed = True
    piece.updated_at = utc_now()
    session.flush()

    analysis, pieces, slots = analyze_batch(batch)
    active = active_tags(session, batch.id)
    demoted = _demote_unproven_issued(
        session,
        active,
        analysis,
        pieces,
        slots,
        "复测后无法唯一证实原归属，待揭",
    )
    session.commit()

    still_pending = [t for t in active if t.status == "pending" and t not in demoted]
    remaining_issued = [t for t in active if t.status == "issued"]

    if not analysis.matchable:
        message = "复测后整批配不齐，停发；已发签全列为待揭。"
    elif demoted:
        message = f"复测后 {len(demoted)} 个已发签归属无法唯一证实，转为待揭。"
    elif not changed:
        message = "尺寸未变化，整批分析已重算。"
    else:
        message = "复测已更新入账尺寸；可再次调用发签接口补发新签。"
    return RemeasureResult(
        batch_id=batch.id,
        piece=_piece_out(piece),
        matchable=analysis.matchable,
        newly_issued=[],  # deliberately: re-measure only corrects and demotes
        newly_pending=[_tag_out(t) for t in demoted],
        still_pending=[_tag_out(t) for t in still_pending],
        remaining_issued=[_tag_out(t) for t in remaining_issued],
        message=message,
    )


# --------------------------------------------------------------------------- #
# Reveal / 揭签
# --------------------------------------------------------------------------- #


def reveal_tag(session: Session, tag_id: int, confirm: bool) -> RevealResult:
    tag = get_tag(session, tag_id)
    if not confirm:
        raise ServiceError("揭签需 confirm=true 明确确认。", 400)
    if tag.status == "revealed":
        raise ServiceError("该签已揭掉，裁片与片位已释放。", 409)
    if tag.status != "pending":
        raise ServiceError("只有待揭签可以揭掉；已发签需先经复测降为待揭。", 409)
    tag.status = "revealed"
    tag.updated_at = utc_now()
    tag.note = "已确认揭掉，裁片与片位释放"
    try:
        session.commit()
    except IntegrityError as exc:  # pragma: no cover - defensive
        session.rollback()
        raise ServiceError("揭签时数据冲突，请重试。", 409) from exc
    session.refresh(tag)
    return RevealResult(
        tag=_tag_out(tag),
        released_piece_id=tag.piece_id,
        released_slot_id=tag.slot_id,
    )


# --------------------------------------------------------------------------- #
# Analysis view (for the /docs demo)
# --------------------------------------------------------------------------- #


def analysis_view(batch: Batch) -> dict:
    analysis, pieces, slots = analyze_batch(batch)
    return {
        "batch_id": batch.id,
        "tolerance_mm": batch.tolerance_mm,
        "matchable": analysis.matchable,
        "forced": [
            {
                "piece_id": pieces[pi].id,
                "temp_no": pieces[pi].temp_no,
                "slot_id": slots[si].id,
                "slot_no": slots[si].slot_no,
            }
            for pi, si in sorted(analysis.forced.items())
        ],
        "ambiguous": [
            {
                "piece_id": pieces[pi].id,
                "temp_no": pieces[pi].temp_no,
                "possible_slot_nos": [slots[si].slot_no for si in analysis.possible[pi]],
            }
            for pi in sorted(analysis.possible)
            if len(analysis.possible[pi]) > 1
        ],
        "note": (
            "matchable=false 表示整批配不齐，停发。"
            "ambiguous 中的裁片在整批配法中不总对应同一片位，不发签。"
        ),
    }
