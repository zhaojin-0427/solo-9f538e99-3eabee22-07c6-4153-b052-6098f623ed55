"""Pydantic request/response schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_ITEMS = 40
MAX_LENGTH_MM = 10_000


class PieceIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"temp_no": "T-01", "length_a": 120, "length_b": 88}]
        }
    )

    temp_no: str = Field(min_length=1, max_length=60)
    length_a: int = Field(ge=0, le=MAX_LENGTH_MM, strict=True, description="缝边一长度, 整毫米")
    length_b: int = Field(ge=0, le=MAX_LENGTH_MM, strict=True, description="缝边二长度, 整毫米")


class SlotIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"slot_no": "P-A", "length_a": 120, "length_b": 88}]
        }
    )

    slot_no: str = Field(min_length=1, max_length=60)
    length_a: int = Field(ge=0, le=MAX_LENGTH_MM, strict=True, description="缝边一长度, 整毫米")
    length_b: int = Field(ge=0, le=MAX_LENGTH_MM, strict=True, description="缝边二长度, 整毫米")


class BatchCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "summary": "三对裁片/片位，全批容差 3 mm",
                    "value": {
                        "tolerance_mm": 3,
                        "pieces": [
                            {"temp_no": "T-01", "length_a": 100, "length_b": 100},
                            {"temp_no": "T-02", "length_a": 103, "length_b": 100},
                            {"temp_no": "T-03", "length_a": 500, "length_b": 500},
                        ],
                        "slots": [
                            {"slot_no": "P-A", "length_a": 100, "length_b": 100},
                            {"slot_no": "P-B", "length_a": 105, "length_b": 100},
                            {"slot_no": "P-C", "length_a": 500, "length_b": 500},
                        ],
                    },
                }
            ]
        }
    )

    tolerance_mm: int = Field(
        ge=0, le=MAX_LENGTH_MM // 2, strict=True, description="全批共用容差, 整毫米"
    )
    pieces: list[PieceIn] = Field(min_length=1, max_length=MAX_ITEMS)
    slots: list[SlotIn] = Field(min_length=1, max_length=MAX_ITEMS)

    @model_validator(mode="after")
    def _sizes_match_and_unique(self) -> BatchCreate:
        if len(self.pieces) != len(self.slots):
            raise ValueError("裁片数与纸样片位数必须相等")
        piece_nos = [p.temp_no for p in self.pieces]
        slot_nos = [s.slot_no for s in self.slots]
        if len(set(piece_nos)) != len(piece_nos):
            raise ValueError("临时号在批内必须唯一")
        if len(set(slot_nos)) != len(slot_nos):
            raise ValueError("纸样编号在批内必须唯一")
        return self


class PiecePatch(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"length_a": 121}]})

    length_a: int | None = Field(default=None, ge=0, le=MAX_LENGTH_MM, strict=True)
    length_b: int | None = Field(default=None, ge=0, le=MAX_LENGTH_MM, strict=True)

    @model_validator(mode="after")
    def _at_least_one(self) -> PiecePatch:
        if self.length_a is None and self.length_b is None:
            raise ValueError("复测至少需要一个新尺寸")
        return self


class RevealRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"confirm": True}]})

    confirm: bool = Field(description="确认揭掉并释放裁片与片位")


class MeasurementOut(BaseModel):
    length_a: int
    length_b: int


class PieceOut(MeasurementOut):
    model_config = ConfigDict(from_attributes=True)
    id: int
    temp_no: str
    updated_at: str


class SlotOut(MeasurementOut):
    model_config = ConfigDict(from_attributes=True)
    id: int
    slot_no: str


TagStatus = Literal["issued", "pending", "revealed"]
ActiveStatus = Literal["issued", "pending"]


class TagOut(BaseModel):
    id: int
    piece_id: int
    temp_no: str
    slot_id: int
    slot_no: str
    status: TagStatus
    issued_at: str
    updated_at: str
    note: str | None = None


class BatchSummary(BaseModel):
    id: int
    tolerance_mm: int
    created_at: str
    piece_count: int
    slot_count: int
    issued_count: int
    pending_count: int


class IssueResult(BaseModel):
    batch_id: int
    matchable: bool
    # Tags freshly issued by this run.
    newly_issued: list[TagOut]
    # Every tag currently in 已发签 status after this run.
    issued: list[TagOut] = []
    # Tags in 待揭 status after this run.
    pending: list[TagOut]
    # Human-readable reason when nothing new could be issued.
    message: str | None = None


class RemeasureResult(BaseModel):
    batch_id: int
    piece: PieceOut
    matchable: bool
    # Deliberately always empty: re-measure only corrects and demotes.
    newly_issued: list[TagOut]
    newly_pending: list[TagOut]
    # Tags that were already pending and remain pending.
    still_pending: list[TagOut]
    # Tags that remain provably correct and keep their issued status.
    remaining_issued: list[TagOut]
    message: str | None = None


class RevealResult(BaseModel):
    tag: TagOut
    released_piece_id: int
    released_slot_id: int


class BatchDetail(BaseModel):
    batch: BatchSummary
    pieces: list[PieceOut]
    slots: list[SlotOut]
    tags: list[TagOut]
