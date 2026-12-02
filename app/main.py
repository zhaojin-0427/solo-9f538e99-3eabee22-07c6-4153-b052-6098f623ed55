"""FastAPI application: costume-panel re-labelling (补签) and repair dispatch (送修)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from . import services
from .db import create_db_engine, create_session_factory, get_db, init_db
from .repair_routes import router as repair_router
from .schemas import (
    BatchCreate,
    BatchDetail,
    BatchSummary,
    IssueResult,
    PiecePatch,
    RemeasureResult,
    RevealRequest,
    RevealResult,
)

TAGS = [
    {
        "name": "补签",
        "description": (
            "录入至多 40 个带临时号的裁片和等量纸样片位（两处缝边长度，整毫米），"
            "全批共用容差。发签只给在每种整批配法中都对应同一片位的裁片；"
            "整批配不齐时停发。"
        ),
    },
    {
        "name": "复测",
        "description": "更正裁片尺寸后重算整批；已发签的归属若无法再唯一证实，转为待揭。",
    },
    {
        "name": "揭签",
        "description": "确认揭掉待揭签，释放其占用的裁片和片位。",
    },
    {
        "name": "送修登记",
        "description": (
            "按裁片临时号一次登记同批实物：哪些片固定在衣身上（固定片）、"
            "已缝好的接缝及其两端临时号；可补登记接缝、查看批次与审计事件。"
        ),
    },
    {
        "name": "接缝开合",
        "description": (
            "现场登记接缝开合：open=开缝，closed=复缝（合缝）。"
            "任一端裁片正在送修单中时禁止登记。"
        ),
    },
    {
        "name": "送修查询",
        "description": (
            "按目标裁片临时号列出当前经闭合接缝仍缝在一起的整组；"
            "组内有固定片时给出从目标经闭合接缝连回衣身的路径，"
            "并标出需断开的衣身连接接缝。"
        ),
    },
    {
        "name": "送修单",
        "description": (
            "确认送修以入账时的接缝状态为准：整组仍连衣身则 409 退回（不建单）；"
            "已脱开才为整组开一张送修单（RX-xxxxxx）。送修中的片不能开缝、复缝或另开单。"
            "凭当前单号整组归还并保留组内接缝；归还后可再送修，旧单不能归还新一轮的片。"
        ),
    },
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = create_db_engine()
    init_db(engine)
    app.state.engine = engine
    app.state.SessionLocal = create_session_factory(engine)
    yield
    engine.dispose()


app = FastAPI(
    title="戏服裁片补签与送修 API",
    version="1.1.0",
    description=(
        "服装组裁片管理服务，包含两个相互独立的子系统：\n\n"
        "**一、补签（找回纸样编号）**\n"
        "- 两处缝边长度差都在全批共用容差（含边界）内，才可配对。\n"
        "- 整批必须一片一位（完全匹配）；任一裁片或片位落空即停发。\n"
        "- 只给在**每一种**整批配法中都对应同一片位的裁片发签。\n"
        "- 复测可更正裁片尺寸；已发签的归属若无法再唯一证实，列为待揭。\n"
        "- 待揭签仍占用裁片和片位，确认揭掉才释放。\n\n"
        "**二、送修（按实际取下范围整组送修）**\n"
        "- `POST /repair/batches` 按裁片临时号一次登记固定在衣身上的片与已缝接缝。\n"
        "- `POST /repair/seams/{id}/state` 现场登记接缝开合（open 开缝 / closed 复缝）。\n"
        "- `GET /repair/batches/{id}/pieces/{temp_no}/group` 列出仍与目标片缝在一起的整组；"
        "组内有固定片时返回从目标连回衣身的路径。\n"
        "- `POST /repair/batches/{id}/orders` 确认送修以**入账时接缝状态**为准："
        "还连着衣身返回 409 退回（附路径，不建单）；已脱开才给整组开一张 `RX-xxxxxx` 送修单。\n"
        "- 送修中的片不能开缝、复缝或另开单；`POST /repair/orders/{order_no}/return` "
        "凭当前单号整组归还并保留组内接缝；归还后可再送修，旧单不能归还新一轮送修的片。\n"
        "- 按批次加锁、SQLite WAL：核对 A 批范围时，B 批仍可登记开合。\n\n"
        "**补签演示顺序**：`POST /demo/batches` → `POST /batches/{id}/issue`"
        " → `PATCH /batches/{id}/pieces/{piece_id}` 复测"
        " → `POST /tags/{tag_id}/reveal` 揭签。\n\n"
        "**送修演示顺序**：`POST /repair/demo` → 查 `Y-01` 整组与回衣身路径"
        " → 直接确认送修（仍连衣身，409 退回）→ 把接缝 `J-01` 置为 open"
        " → 再次确认开单 → 尝试动接缝/另开单（409）→ 凭单号归还"
        " → `J-01` 复缝 closed → 再开缝、再送修、用旧单归还被拒、用新单归还成功。"
    ),
    openapi_tags=TAGS,
    lifespan=lifespan,
)

app.include_router(repair_router)


@app.exception_handler(services.ServiceError)
async def _service_error_handler(request: Request, exc: services.ServiceError):
    from fastapi.responses import JSONResponse

    content: dict = {"detail": exc.message}
    if exc.details:
        content["details"] = exc.details
    return JSONResponse(status_code=exc.status_code, content=content)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["运维"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/demo/batches",
    response_model=BatchDetail,
    tags=["补签"],
    status_code=201,
    summary="生成演示批次（补签示例）",
)
def create_demo_batch(db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    """Create a small batch that exercises the whole workflow.

    Four pieces and four slots with a shared tolerance of 1 mm:

    * ``T-01``/``P-A``, ``T-03``/``P-C`` and ``T-04``/``P-D`` are unique fits.
    * ``T-02`` (100,102) only fits ``P-B`` (100,101), while ``T-01`` (100,100)
      also fits ``P-B``.  There is still exactly one full matching, so
      recording the batch (``POST /demo/batches``) already issues all four
      tags; ``POST /batches/{id}/issue`` returns the same set as already
      issued.

    Re-measuring ``T-02`` to ``(100,101)`` (use ``PATCH /batches/{id}/pieces/
    {piece_id}`` with ``length_b: 101``) makes ``T-01`` and ``T-02``
    interchangeable between ``P-A`` and ``P-B``.  The batch still matches,
    but those two tags can no longer be uniquely proven, so they become
    待揭 while ``T-03``/``T-04`` stay issued.  Revealing one 待揭 tag releases
    its piece and slot; re-measuring ``T-02`` back to 102 then lets the issue
    endpoint re-tag the released piece.
    """
    payload = BatchCreate.model_validate(
        {
            "tolerance_mm": 1,
            "pieces": [
                {"temp_no": "T-01", "length_a": 100, "length_b": 100},
                {"temp_no": "T-02", "length_a": 100, "length_b": 102},
                {"temp_no": "T-03", "length_a": 300, "length_b": 300},
                {"temp_no": "T-04", "length_a": 500, "length_b": 500},
            ],
            "slots": [
                {"slot_no": "P-A", "length_a": 100, "length_b": 100},
                {"slot_no": "P-B", "length_a": 100, "length_b": 101},
                {"slot_no": "P-C", "length_a": 300, "length_b": 300},
                {"slot_no": "P-D", "length_a": 500, "length_b": 500},
            ],
        }
    )
    return services.create_batch(db, payload)


@app.post(
    "/batches",
    response_model=BatchDetail,
    status_code=201,
    tags=["补签"],
    summary="录入裁片与片位（至多 40 对，两处缝边长度，整毫米，全批共用容差）",
)
def create_batch(payload: BatchCreate, db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    return services.create_batch(db, payload)


@app.get("/batches", response_model=list[BatchSummary], tags=["补签"], summary="列出批次")
def list_batches(db: Annotated[Session, Depends(get_db)]) -> list[BatchSummary]:
    return services.list_batches(db)


@app.get("/batches/{batch_id}", response_model=BatchDetail, tags=["补签"], summary="批次详情")
def get_batch(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    return services.batch_detail(db, services.get_batch(db, batch_id))


@app.get(
    "/batches/{batch_id}/analysis",
    tags=["补签"],
    summary="整批配法分析（强制配对 / 存疑裁片）",
)
def get_analysis(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> dict:
    """Return every forced pairing and every piece that is still ambiguous."""
    return services.analysis_view(services.get_batch(db, batch_id))


@app.post(
    "/batches/{batch_id}/issue",
    response_model=IssueResult,
    tags=["补签"],
    summary="按入账尺寸发签（可重复调用补签）",
)
def issue_batch(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> IssueResult:
    return services.issue_batch(db, batch_id)


@app.patch(
    "/batches/{batch_id}/pieces/{piece_id}",
    response_model=RemeasureResult,
    tags=["复测"],
    summary="复测：更正裁片尺寸并重算整批",
)
def remeasure(
    batch_id: int,
    piece_id: int,
    payload: PiecePatch,
    db: Annotated[Session, Depends(get_db)],
) -> RemeasureResult:
    return services.remeasure_piece(db, batch_id, piece_id, payload)


@app.post(
    "/tags/{tag_id}/reveal",
    response_model=RevealResult,
    tags=["揭签"],
    summary="确认揭掉待揭签并释放裁片与片位",
)
def reveal(
    tag_id: int, payload: RevealRequest, db: Annotated[Session, Depends(get_db)]
) -> RevealResult:
    return services.reveal_tag(db, tag_id, payload.confirm)
