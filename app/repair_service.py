"""Business logic for the 送修 (repair dispatch) subsystem.

Sewing graph semantics
-----------------------
* Nodes are ``RepairPiece`` rows keyed by ``temp_no`` inside a batch.
* Edges are ``RepairSeam`` rows with a live state; only ``closed`` seams
  (合 / 已缝好) count as "still sewn together".
* A piece with ``fixed_to_body=True`` is an anchor on the garment body.
  The body is the implicit root; the route back to it ends with a
  ``body`` step after the nearest fixed piece.

Order lifecycle
----------------
::

    register batch (pieces + seams)
        -> seam state open/closed (blocked while any endpoint is in an order)
        -> POST orders (target temp_no)
               ├─ closed component contains a fixed piece -> 409 退回 (no order)
               └─ component detached -> create ONE order for the whole group
                      (pieces marked active, scope/seams snapshotted)
        -> POST orders/{order_no}/return -> whole group returned, seams kept
        -> seam toggles / new order allowed again (new repair round)

Concurrency
------------
A per-batch ``threading.Lock`` serialises the read-check-book and the
state transitions *within one batch*.  Different batches use different
locks, so while batch A is being checked/booked, batch B can still record
seam open/close.  SQLite runs in WAL mode with a busy timeout (see
``app.db``), so cross-process writers also wait briefly instead of failing.
"""

from __future__ import annotations

import threading
from collections import deque
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import (
    RepairBatch,
    RepairEvent,
    RepairOrder,
    RepairOrderItem,
    RepairOrderSeam,
    RepairPiece,
    RepairSeam,
    utc_now,
)
from .repair_schemas import (
    GroupView,
    OrderCreate,
    RepairBatchCreate,
    RepairBatchDetail,
    RepairBatchSummary,
    RepairEventOut,
    RepairOrderItemOut,
    RepairOrderOut,
    RepairOrderSeamOut,
    RepairOrderSummary,
    RepairPieceOut,
    RouteStep,
    SeamIn,
    SeamOut,
    SeamStateUpdate,
)
from .services import ServiceError

# --------------------------------------------------------------------------- #
# Per-batch serialization locks (in-process; SQLite + busy_timeout covers the
# multi-process Docker case).
# --------------------------------------------------------------------------- #

_locks_guard = threading.Lock()
_batch_locks: dict[int, threading.Lock] = {}


def batch_lock(batch_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _batch_locks.get(batch_id)
        if lock is None:
            lock = threading.Lock()
            _batch_locks[batch_id] = lock
        return lock


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #


def get_repair_batch(session: Session, batch_id: int) -> RepairBatch:
    batch = session.get(RepairBatch, batch_id)
    if batch is None:
        raise ServiceError(f"送修批次 {batch_id} 不存在", 404)
    return batch


def get_repair_seam(session: Session, seam_id: int) -> RepairSeam:
    seam = session.get(RepairSeam, seam_id)
    if seam is None:
        raise ServiceError(f"接缝 {seam_id} 不存在", 404)
    return seam


def get_repair_order_by_no(session: Session, order_no: str) -> RepairOrder:
    order = session.scalar(select(RepairOrder).where(RepairOrder.order_no == order_no))
    if order is None:
        raise ServiceError(f"送修单 {order_no} 不存在", 404)
    return order


def get_piece_by_temp_no(
    session: Session, batch: RepairBatch, temp_no: str
) -> RepairPiece:
    for piece in batch.pieces:
        if piece.temp_no == temp_no:
            return piece
    raise ServiceError(
        f"裁片临时号 {temp_no} 未登记于批次 {batch.batch_no or batch.id}", 404
    )


# --------------------------------------------------------------------------- #
# Serialisation
# --------------------------------------------------------------------------- #


def _order_no_map(session: Session, order_ids) -> dict[int, str]:
    ids = {oid for oid in order_ids if oid is not None}
    if not ids:
        return {}
    orders = session.scalars(select(RepairOrder).where(RepairOrder.id.in_(ids))).all()
    return {order.id: order.order_no for order in orders}


def _piece_out(piece: RepairPiece, order_no_map: dict[int, str]) -> RepairPieceOut:
    return RepairPieceOut(
        id=piece.id,
        temp_no=piece.temp_no,
        fixed_to_body=bool(piece.fixed_to_body),
        in_repair=piece.active_order_id is not None,
        active_order_no=(
            order_no_map.get(piece.active_order_id)
            if piece.active_order_id is not None
            else None
        ),
    )


def _seam_out(seam: RepairSeam, order_no_map: dict[int, str]) -> SeamOut:
    blocked_order_id = seam.piece_a.active_order_id or seam.piece_b.active_order_id
    return SeamOut(
        id=seam.id,
        seam_no=seam.seam_no,
        piece_a_id=seam.piece_a_id,
        piece_b_id=seam.piece_b_id,
        piece_a_temp_no=seam.piece_a.temp_no,
        piece_b_temp_no=seam.piece_b.temp_no,
        state=seam.state,  # type: ignore[arg-type]
        updated_at=seam.updated_at,
        blocked_by_order_no=(
            order_no_map.get(blocked_order_id) if blocked_order_id is not None else None
        ),
    )


def _batch_no(batch: RepairBatch) -> str:
    return batch.batch_no or f"RB-{batch.id:04d}"


def _batch_summary(session: Session, batch: RepairBatch) -> RepairBatchSummary:
    seams = list(batch.seams)
    orders = list(batch.orders)
    return RepairBatchSummary(
        id=batch.id,
        batch_no=_batch_no(batch),
        name=batch.name,
        created_at=batch.created_at,
        piece_count=len(batch.pieces),
        seam_count=len(seams),
        closed_seam_count=sum(s.state == "closed" for s in seams),
        open_seam_count=sum(s.state == "open" for s in seams),
        fixed_piece_count=sum(p.fixed_to_body for p in batch.pieces),
        active_order_count=sum(o.status == "open" for o in orders),
        returned_order_count=sum(o.status == "returned" for o in orders),
    )


def _order_summary(order: RepairOrder) -> RepairOrderSummary:
    return RepairOrderSummary(
        order_no=order.order_no,
        batch_id=order.batch_id,
        batch_no=_batch_no(order.batch),  # type: ignore[arg-type]
        target_temp_no=order.target_piece.temp_no,
        status=order.status,  # type: ignore[arg-type]
        piece_count=len(order.items),
        created_at=order.created_at,
        returned_at=order.returned_at,
    )


def _order_out(session: Session, order: RepairOrder) -> RepairOrderOut:
    batch = session.get(RepairBatch, order.batch_id)
    pieces = [
        RepairOrderItemOut(
            piece_id=item.piece_id,
            temp_no=item.temp_no,
            fixed_to_body=bool(item.fixed_to_body),
        )
        for item in sorted(order.items, key=lambda i: i.id)
    ]
    seam_views: list[RepairOrderSeamOut] = []
    for booked in sorted(order.booked_seams, key=lambda s: s.id):
        seam = session.get(RepairSeam, booked.seam_id)
        current_state = seam.state if seam is not None else booked.state_at_booking
        seam_views.append(
            RepairOrderSeamOut(
                seam_id=booked.seam_id,
                seam_no=booked.seam_no,
                piece_a_temp_no=booked.piece_a_temp_no,
                piece_b_temp_no=booked.piece_b_temp_no,
                state_at_booking=booked.state_at_booking,  # type: ignore[arg-type]
                current_state=current_state,  # type: ignore[arg-type]
            )
        )
    return RepairOrderOut(
        order_no=order.order_no,
        batch_id=order.batch_id,
        batch_no=_batch_no(batch) if batch is not None else f"RB-{order.batch_id:04d}",
        target_temp_no=order.target_piece.temp_no,
        status=order.status,  # type: ignore[arg-type]
        note=order.note,
        return_note=order.return_note,
        created_at=order.created_at,
        returned_at=order.returned_at,
        pieces=pieces,
        seams=seam_views,
    )


def batch_detail(session: Session, batch: RepairBatch) -> RepairBatchDetail:
    order_no_map = _order_no_map(
        session, [p.active_order_id for p in batch.pieces]
    )
    pieces_out = [
        _piece_out(piece, order_no_map) for piece in sorted(batch.pieces, key=lambda p: p.id)
    ]
    seams_out = [
        _seam_out(seam, order_no_map) for seam in sorted(batch.seams, key=lambda s: s.id)
    ]
    orders_out = [
        _order_summary(order) for order in sorted(batch.orders, key=lambda o: o.id)
    ]
    events_out = [
        RepairEventOut(
            id=event.id,
            batch_id=event.batch_id,
            order_no=event.order_no,
            kind=event.kind,
            message=event.message,
            created_at=event.created_at,
        )
        for event in sorted(batch.events, key=lambda e: e.id)
    ]
    return RepairBatchDetail(
        batch=_batch_summary(session, batch),
        pieces=pieces_out,
        seams=seams_out,
        orders=orders_out,
        events=events_out,
    )


# --------------------------------------------------------------------------- #
# Sewing graph: closed-seam component + route back to the body
# --------------------------------------------------------------------------- #


def _adjacency(batch: RepairBatch) -> dict[int, list[tuple[int, RepairSeam]]]:
    adjacency: dict[int, list[tuple[int, RepairSeam]]] = {p.id: [] for p in batch.pieces}
    for seam in batch.seams:
        if seam.state != "closed":
            continue
        adjacency[seam.piece_a_id].append((seam.piece_b_id, seam))
        adjacency[seam.piece_b_id].append((seam.piece_a_id, seam))
    return adjacency


def _component(
    adjacency: dict[int, list[tuple[int, RepairSeam]]], start_id: int
) -> tuple[set[int], dict[int, tuple[int, RepairSeam]], list[int]]:
    """BFS over closed seams.

    Returns the component id set, parent links (``node -> (prev, seam)``)
    and the BFS discovery order (so the first fixed panel found is a
    nearest anchor).
    """
    seen = {start_id}
    order = [start_id]
    parent: dict[int, tuple[int, RepairSeam]] = {}
    queue: deque[int] = deque([start_id])
    while queue:
        current = queue.popleft()
        for neighbour, seam in adjacency.get(current, []):
            if neighbour not in seen:
                seen.add(neighbour)
                parent[neighbour] = (current, seam)
                order.append(neighbour)
                queue.append(neighbour)
    return seen, parent, order


def _piece_step(piece: RepairPiece) -> RouteStep:
    return RouteStep(
        kind="piece",
        piece_id=piece.id,
        temp_no=piece.temp_no,
        fixed_to_body=bool(piece.fixed_to_body),
    )


def _seam_step(seam: RepairSeam, from_id: int, to_id: int, piece_by_id: dict[int, RepairPiece]) -> RouteStep:
    return RouteStep(
        kind="seam",
        seam_id=seam.id,
        seam_no=seam.seam_no,
        state=seam.state,  # type: ignore[arg-type]
        from_temp_no=piece_by_id[from_id].temp_no,
        to_temp_no=piece_by_id[to_id].temp_no,
    )


def _build_path_to_body(
    target: RepairPiece,
    fixed_id: int,
    parent: dict[int, tuple[int, RepairSeam]],
    piece_by_id: dict[int, RepairPiece],
) -> list[RouteStep]:
    """Reconstruct the forward route target -> ... -> fixed piece -> 衣身."""
    # Walk from the fixed anchor back to the target along BFS parent links,
    # collecting edges as (seam, from_id_closer_to_target, to_id_closer_anchor).
    collected_edges: list[tuple[RepairSeam, int, int]] = []
    node = fixed_id
    while node != target.id:
        previous, seam = parent[node]
        collected_edges.append((seam, previous, node))
        node = previous

    steps: list[RouteStep] = [_piece_step(piece_by_id[target.id])]
    for seam, from_id, to_id in reversed(collected_edges):
        steps.append(_seam_step(seam, from_id, to_id, piece_by_id))
        steps.append(_piece_step(piece_by_id[to_id]))
    steps.append(RouteStep(kind="body", label="衣身"))
    return steps


def build_group_view(
    session: Session, batch_id: int, target_temp_no: str
) -> GroupView:
    """Compute the current closed-seam group of ``target_temp_no``.

    This is the single read model used by the query endpoint and by the
    booking check, so both always agree on the seam states "at 入账".
    """
    batch = get_repair_batch(session, batch_id)
    target = get_piece_by_temp_no(session, batch, target_temp_no)
    piece_by_id = {p.id: p for p in batch.pieces}
    adjacency = _adjacency(batch)
    component_ids, parent, discovery_order = _component(adjacency, target.id)

    order_no_map = _order_no_map(session, [p.active_order_id for p in batch.pieces])
    group_pieces = [
        _piece_out(piece_by_id[pid], order_no_map)
        for pid in sorted(component_ids)
    ]
    group_id_set = set(component_ids)

    closed_seams = [
        _seam_out(seam, order_no_map)
        for seam in sorted(batch.seams, key=lambda s: s.id)
        if seam.state == "closed"
        and seam.piece_a_id in group_id_set
        and seam.piece_b_id in group_id_set
    ]

    fixed_pieces = [
        _piece_out(piece_by_id[pid], order_no_map)
        for pid in sorted(component_ids)
        if piece_by_id[pid].fixed_to_body
    ]

    # Shortest BFS route to the nearest fixed anchor (discovery order is
    # breadth-first; the first fixed node reached is a nearest one).
    nearest_fixed: int | None = next(
        (pid for pid in discovery_order if piece_by_id[pid].fixed_to_body),
        None,
    )
    path_to_body: list[RouteStep] | None = None
    if nearest_fixed is not None:
        path_to_body = _build_path_to_body(
            target, nearest_fixed, parent, piece_by_id
        )

    body_attachment_seams = [
        _seam_out(seam, order_no_map)
        for seam in sorted(batch.seams, key=lambda s: s.id)
        if seam.state == "closed"
        and seam.piece_a_id in group_id_set
        and seam.piece_b_id in group_id_set
        and (
            piece_by_id[seam.piece_a_id].fixed_to_body
            or piece_by_id[seam.piece_b_id].fixed_to_body
        )
    ]

    boundary_seams = [
        _seam_out(seam, order_no_map)
        for seam in sorted(batch.seams, key=lambda s: s.id)
        if (seam.piece_a_id in group_id_set) != (seam.piece_b_id in group_id_set)
    ]

    attached = bool(fixed_pieces)
    any_in_repair = any(p.in_repair for p in group_pieces)
    if attached:
        anchor_nos = "、".join(p.temp_no for p in fixed_pieces)
        reason = (
            f"目标片 {target.temp_no} 所在整组仍经闭合接缝连回衣身"
            f"（组内固定片：{anchor_nos}）。按入账时接缝状态不能开送修单，"
            "请先登记开缝、断开连回固定片/衣身的接缝后再确认送修。"
        )
    elif any_in_repair:
        busy = next(p for p in group_pieces if p.in_repair)
        reason = (
            f"整组虽已脱开衣身，但裁片 {busy.temp_no} 正在送修单 "
            f"{busy.active_order_no} 中，不能另开单。"
        )
    else:
        reason = (
            f"整组 {len(group_pieces)} 片已与衣身脱开，"
            "可按当前闭合接缝范围为整组开一张送修单。"
        )

    return GroupView(
        batch_id=batch.id,
        batch_no=_batch_no(batch),
        target_temp_no=target.temp_no,
        attached_to_body=attached,
        sendable=(not attached) and (not any_in_repair),
        reason=reason,
        group_pieces=group_pieces,
        closed_seams=closed_seams,
        fixed_pieces=fixed_pieces,
        path_to_body=path_to_body,
        body_attachment_seams=body_attachment_seams,
        boundary_seams=boundary_seams,
    )


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def _add_event(
    session: Session,
    batch_id: int,
    kind: str,
    message: str,
    order_no: str | None = None,
) -> None:
    session.add(
        RepairEvent(
            batch_id=batch_id, kind=kind, message=message, order_no=order_no
        )
    )


def create_repair_batch(
    session: Session, payload: RepairBatchCreate
) -> RepairBatchDetail:
    if payload.batch_no is not None:
        existing = session.scalar(
            select(RepairBatch).where(RepairBatch.batch_no == payload.batch_no)
        )
        if existing is not None:
            raise ServiceError(f"送修批次号 {payload.batch_no} 已存在", 409)

    batch = RepairBatch(batch_no=payload.batch_no, name=payload.name)
    piece_by_no: dict[str, RepairPiece] = {}
    for item in payload.pieces:
        piece = RepairPiece(temp_no=item.temp_no, fixed_to_body=item.fixed_to_body)
        batch.pieces.append(piece)
        piece_by_no[item.temp_no] = piece
    session.add(batch)
    session.flush()  # assign batch id so the auto batch_no can be derived
    if payload.batch_no is None:
        batch.batch_no = f"RB-{batch.id:04d}"

    for item in payload.seams:
        seam = RepairSeam(
            seam_no=item.seam_no,
            piece_a=piece_by_no[item.piece_a],
            piece_b=piece_by_no[item.piece_b],
            state=item.state,
        )
        batch.seams.append(seam)

    fixed_nos = [p.temp_no for p in payload.pieces if p.fixed_to_body]
    _add_event(
        session,
        batch.id,
        "registered",
        f"一次登记 {len(payload.pieces)} 个裁片（固定片 {len(fixed_nos)} 个："
        f"{'、'.join(fixed_nos) or '无'}）与 {len(payload.seams)} 条接缝。",
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ServiceError(
            "登记冲突：批次号或接缝编号重复，请核对后重试。", 409
        ) from exc
    session.refresh(batch)
    return batch_detail(session, batch)


def list_repair_batches(session: Session) -> list[RepairBatchSummary]:
    batches = list(session.scalars(select(RepairBatch).order_by(RepairBatch.id)))
    return [_batch_summary(session, batch) for batch in batches]


def add_seam(
    session: Session, batch_id: int, payload: SeamIn
) -> SeamOut:
    batch = get_repair_batch(session, batch_id)
    with batch_lock(batch.id):
        piece_by_no = {p.temp_no: p for p in batch.pieces}
        missing = [n for n in (payload.piece_a, payload.piece_b) if n not in piece_by_no]
        if missing:
            raise ServiceError(
                f"接缝引用了本批次未登记的裁片临时号: {'、'.join(missing)}", 404
            )
        if payload.seam_no is not None:
            dup = session.scalar(
                select(RepairSeam).where(
                    RepairSeam.batch_id == batch.id,
                    RepairSeam.seam_no == payload.seam_no,
                )
            )
            if dup is not None:
                raise ServiceError(f"接缝编号 {payload.seam_no} 在批次内已存在", 409)
        for temp_no in (payload.piece_a, payload.piece_b):
            piece = piece_by_no[temp_no]
            if piece.active_order_id is not None:
                order = session.get(RepairOrder, piece.active_order_id)
                raise ServiceError(
                    f"裁片 {temp_no} 正在送修单 "
                    f"{order.order_no if order else piece.active_order_id} 中，"
                    "送修中的片不能新增/登记接缝。",
                    409,
                )
        seam = RepairSeam(
            batch_id=batch.id,
            seam_no=payload.seam_no,
            piece_a_id=piece_by_no[payload.piece_a].id,
            piece_b_id=piece_by_no[payload.piece_b].id,
            state=payload.state,
        )
        session.add(seam)
        session.flush()
        _add_event(
            session,
            batch.id,
            "seam_registered",
            f"补登记接缝 {seam.seam_no or seam.id}（{payload.piece_a}—"
            f"{payload.piece_b}），初始状态 {payload.state}。",
        )
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise ServiceError("接缝登记冲突，请核对编号与端点。", 409) from exc
        session.refresh(seam)
        order_no_map = _order_no_map(session, [])
        return _seam_out(seam, order_no_map)


# --------------------------------------------------------------------------- #
# Seam open / close registration (现场开合)
# --------------------------------------------------------------------------- #


def set_seam_state(
    session: Session, seam_id: int, update: SeamStateUpdate
) -> SeamOut:
    seam = get_repair_seam(session, seam_id)
    batch_id = seam.batch_id
    with batch_lock(batch_id):
        # Re-fetch inside the lock/session to read the latest committed state.
        seam = session.get(RepairSeam, seam_id)
        assert seam is not None
        new_state = update.state
        action = "开缝（登记为 open）" if new_state == "open" else "复缝（登记为 closed）"

        if seam.state == new_state:
            order_no_map = _order_no_map(
                session,
                [seam.piece_a.active_order_id, seam.piece_b.active_order_id],
            )
            return _seam_out(seam, order_no_map)

        for piece in (seam.piece_a, seam.piece_b):
            if piece.active_order_id is not None:
                order = session.get(RepairOrder, piece.active_order_id)
                order_no = order.order_no if order is not None else str(piece.active_order_id)
                raise ServiceError(
                    f"接缝 {seam.seam_no or f'#{seam.id}'} 连在送修中的裁片 "
                    f"{piece.temp_no}（送修单 {order_no}）上，不能{action}；"
                    "送修中的片不能开缝、复缝。",
                    409,
                )

        old_state = seam.state
        seam.state = new_state
        seam.updated_at = utc_now()
        label = seam.seam_no or f"#{seam.id}"
        _add_event(
            session,
            batch_id,
            "seam_opened" if new_state == "open" else "seam_closed",
            f"接缝 {label}（{seam.piece_a.temp_no}—{seam.piece_b.temp_no}）"
            f"状态 {old_state} -> {new_state}（{action}）。",
        )
        try:
            session.commit()
        except IntegrityError as exc:  # pragma: no cover - defensive
            session.rollback()
            raise ServiceError("接缝状态登记冲突，请重试。", 409) from exc
        session.refresh(seam)
        order_no_map = _order_no_map(
            session,
            [seam.piece_a.active_order_id, seam.piece_b.active_order_id],
        )
        return _seam_out(seam, order_no_map)


# --------------------------------------------------------------------------- #
# Repair order: confirm (book) and return
# --------------------------------------------------------------------------- #


def create_repair_order(
    session: Session, batch_id: int, payload: OrderCreate
) -> RepairOrderOut:
    batch = get_repair_batch(session, batch_id)
    with batch_lock(batch.id):
        # The check uses the seam states as persisted at this moment
        # ("以入账时的接缝状态为准") and the same read model as the query.
        view = build_group_view(session, batch.id, payload.target_temp_no)
        if view.attached_to_body:
            # 还连着衣身 -> 退回: no order is created.  The structured view
            # carries the path back to the body and the actionable seams.
            raise ServiceError(
                view.reason or "整组仍连着衣身，不能开送修单。",
                409,
                details=view.model_dump(mode="json"),
            )
        busy = next((p for p in view.group_pieces if p.in_repair), None)
        if busy is not None:
            raise ServiceError(
                f"裁片 {busy.temp_no} 已在送修单 {busy.active_order_no} 中，"
                "送修中的片不能另开单。",
                409,
                details=view.model_dump(mode="json"),
            )

        target = get_piece_by_temp_no(session, batch, payload.target_temp_no)
        order = RepairOrder(
            order_no=f"RX-PENDING-{uuid4().hex[:12]}",
            batch_id=batch.id,
            target_piece_id=target.id,
            status="open",
            note=payload.note,
        )
        session.add(order)
        session.flush()
        order.order_no = f"RX-{order.id:06d}"

        for piece_out in view.group_pieces:
            piece = next(p for p in batch.pieces if p.id == piece_out.id)
            session.add(
                RepairOrderItem(
                    order_id=order.id,
                    piece_id=piece.id,
                    temp_no=piece.temp_no,
                    fixed_to_body=bool(piece.fixed_to_body),
                    released=False,
                )
            )
            piece.active_order_id = order.id

        for seam_out in view.closed_seams:
            session.add(
                RepairOrderSeam(
                    order_id=order.id,
                    seam_id=seam_out.id,
                    seam_no=seam_out.seam_no,
                    piece_a_temp_no=seam_out.piece_a_temp_no,
                    piece_b_temp_no=seam_out.piece_b_temp_no,
                    state_at_booking="closed",
                )
            )

        group_nos = [p.temp_no for p in view.group_pieces]
        _add_event(
            session,
            batch.id,
            "order_created",
            f"确认送修并开单 {order.order_no}：目标片 {target.temp_no}，"
            f"整组 {len(group_nos)} 片（{'、'.join(group_nos)}），"
            f"组内闭合接缝 {len(view.closed_seams)} 条按入账状态封存。",
            order.order_no,
        )
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise ServiceError(
                "开单时发生并发冲突（同一裁片可能已被开单），请刷新后重试。",
                409,
            ) from exc

    session.refresh(order)
    return _order_out(session, order)


def list_repair_orders(
    session: Session,
    batch_id: int | None = None,
    status: str | None = None,
) -> list[RepairOrderSummary]:
    stmt = select(RepairOrder).order_by(RepairOrder.id.desc())
    if batch_id is not None:
        stmt = stmt.where(RepairOrder.batch_id == batch_id)
    if status is not None:
        stmt = stmt.where(RepairOrder.status == status)
    orders = list(session.scalars(stmt))
    return [_order_summary(order) for order in orders]


def get_repair_order_out(session: Session, order_no: str) -> RepairOrderOut:
    order = get_repair_order_by_no(session, order_no)
    return _order_out(session, order)


def return_repair_order(
    session: Session, order_no: str, note: str | None
) -> RepairOrderOut:
    order = get_repair_order_by_no(session, order_no)
    with batch_lock(order.batch_id):
        # Defensive guard: if any panel of this note is now covered by a
        # newer open order, the old number must not return the new round.
        for item in order.items:
            piece = session.get(RepairPiece, item.piece_id)
            if piece is not None and piece.active_order_id is not None and (
                piece.active_order_id != order.id
            ):
                newer = session.get(RepairOrder, piece.active_order_id)
                newer_no = newer.order_no if newer is not None else str(piece.active_order_id)
                raise ServiceError(
                    f"裁片 {item.temp_no} 已属于新一轮送修单 {newer_no}；"
                    f"旧单号 {order_no} 不能归还新一轮送修的片，请凭当前单号 {newer_no} 整组归还。",
                    409,
                )

        if order.status == "returned":
            raise ServiceError(
                f"送修单 {order_no} 已归还，不能重复归还；"
                "归还后再次送修会生成新单号，旧单不能归还新一轮送修的片。",
                409,
            )

        order.status = "returned"
        order.returned_at = utc_now()
        order.return_note = note
        for item in order.items:
            item.released = True
            piece = session.get(RepairPiece, item.piece_id)
            if piece is not None and piece.active_order_id == order.id:
                piece.active_order_id = None
        # Deliberately do NOT touch any seam state: 保留组内接缝.
        _add_event(
            session,
            order.batch_id,
            "order_returned",
            f"凭当前单号 {order_no} 整组归还 {len(order.items)} 个裁片；"
            "组内接缝及其开合状态全部保留，可再登记复缝或再次送修。",
            order.order_no,
        )
        try:
            session.commit()
        except IntegrityError as exc:  # pragma: no cover - defensive
            session.rollback()
            raise ServiceError("归还时数据冲突，请重试。", 409) from exc
        session.refresh(order)
    return _order_out(session, order)


def list_repair_events(session: Session, batch_id: int) -> list[RepairEventOut]:
    get_repair_batch(session, batch_id)
    events = list(
        session.scalars(
            select(RepairEvent)
            .where(RepairEvent.batch_id == batch_id)
            .order_by(RepairEvent.id)
        )
    )
    return [
        RepairEventOut(
            id=e.id,
            batch_id=e.batch_id,
            order_no=e.order_no,
            kind=e.kind,
            message=e.message,
            created_at=e.created_at,
        )
        for e in events
    ]


# --------------------------------------------------------------------------- #
# Demo seed
# --------------------------------------------------------------------------- #


def create_demo_repair_batch(session: Session) -> RepairBatchDetail:
    payload = RepairBatchCreate.model_validate(
        {
            "batch_no": "DEMO-REPAIR-01",
            "name": "演示：礼服肩袖待修组（Y-10 为衣身固定片）",
            "pieces": [
                {"temp_no": "Y-01", "fixed_to_body": False},
                {"temp_no": "Y-02", "fixed_to_body": False},
                {"temp_no": "Y-03", "fixed_to_body": False},
                {"temp_no": "Y-10", "fixed_to_body": True},
            ],
            "seams": [
                {"seam_no": "J-01", "piece_a": "Y-10", "piece_b": "Y-01", "state": "closed"},
                {"seam_no": "J-02", "piece_a": "Y-01", "piece_b": "Y-02", "state": "closed"},
                {"seam_no": "J-03", "piece_a": "Y-02", "piece_b": "Y-03", "state": "closed"},
            ],
        }
    )
    return create_repair_batch(session, payload)
