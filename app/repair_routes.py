"""HTTP routes for the 送修 (repair dispatch) API.

All routes are mounted under ``/repair`` and documented in ``/docs`` with
Chinese summaries.  The workflow:

1. ``POST /repair/batches``            一次登记实物批次：裁片临时号、固定片、已缝接缝
2. ``GET  /repair/batches/{id}``      批次全貌（片/接缝/送修单/事件）
3. ``POST /repair/seams/{id}/state``  现场登记接缝开合（open 开缝 / closed 复缝）
   plus ``/open`` and ``/close`` action aliases
4. ``GET  /repair/batches/{id}/pieces/{temp_no}/group``
                                       查询仍与目标片缝在一起的整组 + 回衣身路径
5. ``POST /repair/batches/{id}/orders``
                                       按入账时接缝状态核对并确认送修
                                       （还连衣身 -> 409 退回；已脱开 -> 一张整组单）
6. ``POST /repair/orders/{order_no}/return``
                                       凭当前单号整组归还（保留组内接缝）
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from . import repair_service as svc
from .db import get_db
from .repair_schemas import (
    GroupView,
    OrderCreate,
    RepairBatchCreate,
    RepairBatchDetail,
    RepairBatchSummary,
    RepairEventOut,
    RepairOrderOut,
    RepairOrderSummary,
    ReturnRequest,
    SeamIn,
    SeamOut,
    SeamStateUpdate,
)

router = APIRouter(prefix="/repair", tags=["送修"])

DbSession = Annotated[Session, Depends(get_db)]


# --------------------------------------------------------------------------- #
# Batch registration
# --------------------------------------------------------------------------- #


@router.post(
    "/demo",
    response_model=RepairBatchDetail,
    status_code=201,
    tags=["送修登记"],
    summary="生成送修演示批次（肩袖组：Y-10 固定在衣身）",
)
def create_demo_repair_batch(db: DbSession) -> RepairBatchDetail:
    """Seed the canonical walkthrough topology.

    Chain: ``Y-10 (固定片/衣身) --J-01-- Y-01 (目标待修) --J-02-- Y-02
    --J-03-- Y-03`` with every seam initially closed.  Querying ``Y-01``
    lists all four panels and the route back to the body; confirming the
    order while ``J-01`` is closed is rejected (still attached).  Open
    ``J-01`` first, then book the order for the detached group.
    """
    return svc.create_demo_repair_batch(db)


@router.post(
    "/batches",
    response_model=RepairBatchDetail,
    status_code=201,
    tags=["送修登记"],
    summary="一次登记同批实物：裁片临时号、固定在衣身上的片、已缝好的接缝",
)
def create_repair_batch(payload: RepairBatchCreate, db: DbSession) -> RepairBatchDetail:
    """Register a physical batch atomically.

    Every seam endpoint must be one of the registered ``temp_no`` values;
    the whole payload is validated and committed in one transaction.
    Seams default to ``closed`` (已缝好); pass ``state: "open"`` only when a
    seam was already unpicked at registration.
    """
    return svc.create_repair_batch(db, payload)


@router.get(
    "/batches",
    response_model=list[RepairBatchSummary],
    tags=["送修登记"],
    summary="列出送修实物批次",
)
def list_repair_batches(db: DbSession) -> list[RepairBatchSummary]:
    return svc.list_repair_batches(db)


@router.get(
    "/batches/{batch_id}",
    response_model=RepairBatchDetail,
    tags=["送修登记"],
    summary="送修批次详情（裁片/接缝/送修单/登记事件）",
)
def get_repair_batch(batch_id: int, db: DbSession) -> RepairBatchDetail:
    batch = svc.get_repair_batch(db, batch_id)
    return svc.batch_detail(db, batch)


@router.post(
    "/batches/{batch_id}/seams",
    response_model=SeamOut,
    status_code=201,
    tags=["接缝开合"],
    summary="补登记一条接缝（两端须为已登记临时号）",
)
def add_repair_seam(batch_id: int, payload: SeamIn, db: DbSession) -> SeamOut:
    return svc.add_seam(db, batch_id, payload)


@router.get(
    "/batches/{batch_id}/events",
    response_model=list[RepairEventOut],
    tags=["送修登记"],
    summary="批次送修操作审计事件流",
)
def list_repair_events(batch_id: int, db: DbSession) -> list[RepairEventOut]:
    return svc.list_repair_events(db, batch_id)


# --------------------------------------------------------------------------- #
# Seam open / close
# --------------------------------------------------------------------------- #


@router.post(
    "/seams/{seam_id}/state",
    response_model=SeamOut,
    tags=["接缝开合"],
    summary="现场登记接缝开合（state=open 开缝 / closed 复缝）",
)
def update_seam_state(
    seam_id: int, payload: SeamStateUpdate, db: DbSession
) -> SeamOut:
    """Record the current on-site state of a seam.

    A seam incident to any panel on an open repair order is rejected with
    409: 送修中的片不能开缝、复缝。
    """
    return svc.set_seam_state(db, seam_id, payload)


@router.post(
    "/seams/{seam_id}/open",
    response_model=SeamOut,
    tags=["接缝开合"],
    summary="登记开缝（把接缝置为 open）",
)
def open_seam(seam_id: int, db: DbSession) -> SeamOut:
    return svc.set_seam_state(db, seam_id, SeamStateUpdate(state="open"))


@router.post(
    "/seams/{seam_id}/close",
    response_model=SeamOut,
    tags=["接缝开合"],
    summary="登记复缝/合缝（把接缝置为 closed）",
)
def close_seam(seam_id: int, db: DbSession) -> SeamOut:
    return svc.set_seam_state(db, seam_id, SeamStateUpdate(state="closed"))


# --------------------------------------------------------------------------- #
# Group query / scope check
# --------------------------------------------------------------------------- #


@router.get(
    "/batches/{batch_id}/pieces/{temp_no}/group",
    response_model=GroupView,
    tags=["送修查询"],
    summary="查询仍与目标裁片缝在一起的整组（含回衣身路径）",
)
def get_piece_group(batch_id: int, temp_no: str, db: DbSession) -> GroupView:
    """List the connected component reachable through **closed** seams.

    If the group contains a fixed panel, ``path_to_body`` gives the route
    from the target through closed seams to that fixed panel and then to
    ``衣身``; ``attached_to_body=true`` means the group cannot be sent yet.
    """
    return svc.build_group_view(db, batch_id, temp_no)


@router.get(
    "/batches/{batch_id}/scope-check",
    response_model=GroupView,
    tags=["送修查询"],
    summary="核对送修范围（同 group 视图：能否开单、需断开哪些接缝）",
)
def scope_check(
    batch_id: int,
    target_temp_no: Annotated[str, Query(min_length=1, max_length=60)],
    db: DbSession,
) -> GroupView:
    """Read-only scope check; the confirm endpoint recomputes this atomically."""
    return svc.build_group_view(db, batch_id, target_temp_no)


# --------------------------------------------------------------------------- #
# Repair orders
# --------------------------------------------------------------------------- #


@router.post(
    "/batches/{batch_id}/orders",
    response_model=RepairOrderOut,
    status_code=201,
    tags=["送修单"],
    summary="确认送修：按入账时接缝状态核对，脱开才为整组开一张送修单",
)
def create_repair_order(
    batch_id: int, payload: OrderCreate, db: DbSession
) -> RepairOrderOut:
    """Book the repair order for the target's whole current group.

    * If the closed-seam group still contains a fixed panel (connected to
      the body), the request is **退回** with HTTP 409 and a structured
      ``details`` payload (the group view with ``path_to_body``); no order
      is created.
    * If the group is detached, exactly one order (``RX-xxxxxx``) is opened
      for every panel in the group; the booked seams are snapshotted.
    * Panels already on an open order are rejected.
    """
    return svc.create_repair_order(db, batch_id, payload)


@router.get(
    "/orders",
    response_model=list[RepairOrderSummary],
    tags=["送修单"],
    summary="列出送修单（可按批次/状态过滤）",
)
def list_repair_orders(
    db: DbSession,
    batch_id: int | None = Query(default=None),
    status: str | None = Query(default=None, pattern="^(open|returned)$"),
) -> list[RepairOrderSummary]:
    return svc.list_repair_orders(db, batch_id=batch_id, status=status)


@router.get(
    "/orders/{order_no}",
    response_model=RepairOrderOut,
    tags=["送修单"],
    summary="送修单详情（整组裁片、入账接缝快照与当前状态）",
)
def get_repair_order(order_no: str, db: DbSession) -> RepairOrderOut:
    return svc.get_repair_order_out(db, order_no)


@router.post(
    "/orders/{order_no}/return",
    response_model=RepairOrderOut,
    tags=["送修单"],
    summary="凭当前单号整组归还（保留组内接缝）",
)
def return_repair_order(
    db: DbSession,
    order_no: str,
    payload: ReturnRequest | None = None,
) -> RepairOrderOut:
    """Return the whole group against the current order number.

    All panels of the order are released together; seam states are left
    untouched so in-group seams are preserved.  Returning an already
    returned/old order is rejected (409) -- an old number cannot return the
    panels of a later repair round.  The request body is optional, e.g.
    ``{"note": "修复完成"}``.
    """
    note = payload.note if payload is not None else None
    return svc.return_repair_order(db, order_no, note)
