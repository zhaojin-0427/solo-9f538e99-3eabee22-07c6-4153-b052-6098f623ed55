"""Pydantic request/response schemas for the 送修 (repair dispatch) API.

The repair domain models a sewing graph:

* ``RepairPiece``  -- a cut panel keyed by its workshop temporary number
  (``temp_no``); ``fixed_to_body`` marks panels fixed on the garment body.
* ``RepairSeam``   -- a seam between two panels with state ``closed``
  (合 / 已缝好) or ``open`` (开 / 已开缝).
* ``RepairOrder``   -- one repair note for the whole closed-seam component
  of a target panel; status ``open`` (送修中) -> ``returned`` (已归还).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_REPAIR_PIECES = 200
MAX_REPAIR_SEAMS = 1000
MAX_TEMP_NO = 60

SeamState = Literal["open", "closed"]
OrderStatus = Literal["open", "returned"]


# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #


class RepairPieceIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"temp_no": "Y-01", "fixed_to_body": False}]}
    )

    temp_no: str = Field(min_length=1, max_length=MAX_TEMP_NO, description="裁片临时号（批内唯一）")
    fixed_to_body: bool = Field(
        default=False, description="是否为固定在衣身上的片（固定片）"
    )


class SeamIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "seam_no": "J-01",
                    "piece_a": "Y-10",
                    "piece_b": "Y-01",
                    "state": "closed",
                }
            ]
        }
    )

    seam_no: str | None = Field(
        default=None, max_length=MAX_TEMP_NO, description="接缝编号（批内唯一，可省略）"
    )
    piece_a: str = Field(min_length=1, max_length=MAX_TEMP_NO, description="一端裁片临时号")
    piece_b: str = Field(min_length=1, max_length=MAX_TEMP_NO, description="另一端裁片临时号")
    state: SeamState = Field(
        default="closed", description="登记时接缝状态：closed=已缝好（合），open=已开（开缝）"
    )


class RepairBatchCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "summary": "一次登记：4 个裁片（Y-10 为衣身固定片）与 3 条已缝接缝",
                    "value": {
                        "batch_no": "DEMO-REPAIR-01",
                        "name": "礼服肩袖待修组",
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
                    },
                }
            ]
        }
    )

    batch_no: str | None = Field(
        default=None, max_length=MAX_TEMP_NO, description="实物批次号；省略则自动分配 RB-<id>"
    )
    name: str | None = Field(default=None, max_length=120, description="批次备注名称")
    pieces: list[RepairPieceIn] = Field(min_length=1, max_length=MAX_REPAIR_PIECES)
    seams: list[SeamIn] = Field(default_factory=list, max_length=MAX_REPAIR_SEAMS)

    @model_validator(mode="after")
    def _validate_topology(self) -> RepairBatchCreate:
        nos = [p.temp_no for p in self.pieces]
        if len(set(nos)) != len(nos):
            raise ValueError("裁片临时号在批次内必须唯一")
        seam_nos = [s.seam_no for s in self.seams if s.seam_no is not None]
        if len(set(seam_nos)) != len(seam_nos):
            raise ValueError("接缝编号在批次内必须唯一")
        known = set(nos)
        for seam in self.seams:
            if seam.piece_a == seam.piece_b:
                raise ValueError(f"接缝 {seam.seam_no or ''} 两端不能是同一片裁片")
            missing = [n for n in (seam.piece_a, seam.piece_b) if n not in known]
            if missing:
                raise ValueError(
                    f"接缝引用了未登记的裁片临时号: {', '.join(missing)}（请先在 pieces 中登记）"
                )
        return self


class SeamStateUpdate(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"state": "open"}]})

    state: SeamState = Field(description="open=登记开缝；closed=登记复缝（合缝）")


class OrderCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"target_temp_no": "Y-01", "note": "肩片磨破送修"}]}
    )

    target_temp_no: str = Field(
        min_length=1, max_length=MAX_TEMP_NO, description="目标待修裁片临时号；按其当前闭合接缝整组核对"
    )
    note: str | None = Field(default=None, max_length=500)


class ReturnRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"note": "修复完成，整组归还"}]})

    note: str | None = Field(default=None, max_length=500)


# --------------------------------------------------------------------------- #
# Responses
# --------------------------------------------------------------------------- #


class RepairPieceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    temp_no: str
    fixed_to_body: bool
    in_repair: bool = Field(description="是否正处于某张送修单（送修中）")
    active_order_no: str | None = Field(default=None, description="当前送修单号；未送修时为 null")


class SeamOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seam_no: str | None
    piece_a_id: int
    piece_b_id: int
    piece_a_temp_no: str
    piece_b_temp_no: str
    state: SeamState
    updated_at: str
    blocked_by_order_no: str | None = Field(
        default=None, description="若任一端裁片送修中，返回该送修单号，此接缝禁止开合登记"
    )


class RouteStep(BaseModel):
    """One step of the route from the target panel back to the garment body."""

    kind: Literal["piece", "seam", "body"]
    # kind == "piece"
    temp_no: str | None = None
    fixed_to_body: bool | None = None
    piece_id: int | None = None
    # kind == "seam"
    seam_id: int | None = None
    seam_no: str | None = None
    state: SeamState | None = None
    from_temp_no: str | None = None
    to_temp_no: str | None = None
    # kind == "body"
    label: str | None = None


class GroupView(BaseModel):
    """The whole group still sewn to the target via *closed* seams."""

    batch_id: int
    batch_no: str
    target_temp_no: str
    # True when the closed-seam component contains a fixed panel -> still
    # connected to the garment body.
    attached_to_body: bool
    # True exactly when a repair order may be booked now (group detached).
    sendable: bool
    reason: str | None = None
    group_pieces: list[RepairPieceOut]
    closed_seams: list[SeamOut]
    # Fixed panels inside the group (anchors to the body).
    fixed_pieces: list[RepairPieceOut]
    # Shortest route target -> ... -> fixed panel -> 衣身; null when detached.
    path_to_body: list[RouteStep] | None = None
    # Closed seams touching a fixed panel inside the group: opening these
    # disconnects the removable group from the body anchors.
    body_attachment_seams: list[SeamOut]
    # Every seam crossing the group boundary (any state), for现场核对.
    boundary_seams: list[SeamOut]


class RepairOrderItemOut(BaseModel):
    piece_id: int
    temp_no: str
    fixed_to_body: bool


class RepairOrderSeamOut(BaseModel):
    seam_id: int
    seam_no: str | None
    piece_a_temp_no: str
    piece_b_temp_no: str
    state_at_booking: SeamState
    current_state: SeamState


class RepairOrderOut(BaseModel):
    order_no: str
    batch_id: int
    batch_no: str
    target_temp_no: str
    status: OrderStatus
    note: str | None = None
    return_note: str | None = None
    created_at: str
    returned_at: str | None = None
    pieces: list[RepairOrderItemOut]
    seams: list[RepairOrderSeamOut]


class RepairOrderSummary(BaseModel):
    order_no: str
    batch_id: int
    batch_no: str
    target_temp_no: str
    status: OrderStatus
    piece_count: int
    created_at: str
    returned_at: str | None = None


class RepairBatchSummary(BaseModel):
    id: int
    batch_no: str
    name: str | None
    created_at: str
    piece_count: int
    seam_count: int
    closed_seam_count: int
    open_seam_count: int
    fixed_piece_count: int
    active_order_count: int
    returned_order_count: int


class RepairEventOut(BaseModel):
    id: int
    batch_id: int
    order_no: str | None
    kind: str
    message: str
    created_at: str


class RepairBatchDetail(BaseModel):
    batch: RepairBatchSummary
    pieces: list[RepairPieceOut]
    seams: list[SeamOut]
    orders: list[RepairOrderSummary]
    events: list[RepairEventOut] = []
