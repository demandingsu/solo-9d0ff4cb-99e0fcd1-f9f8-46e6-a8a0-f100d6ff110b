"""古籍扫描图：引文定位 + 校对领区服务 FastAPI 应用。

角色与流程
==========
馆员：
  POST /api/librarian/revisions        按 90° 倍数旋转原图并设竖切线，生成新版次
                                        （所据版次过时 / 切线无效 -> 409/400 退回，
                                         沿用当前拆页，不产生新版次）
读者：
  POST /api/citations                  用打开时的版次 + 页号 + 页内框取固定引文号
  GET  /api/citations/{id}             按现行拆页查号：页号、页图地址、页内框，
                                        跨页分开列，拼合恰好覆盖原框内容
  GET  /api/citations/{id}/image       （便捷）直接取该号现行第一页的页图
校对员（领区）：
  POST /api/claims                     填**现行版次** + 页号 + 页内框（可多个），
                                        领走框内“尚无人领、也未核完”的像素；
                                        返回工单号 WO-xxxxxx、本版页图地址与
                                        互不重叠、恰好覆盖可领部分的页内框。
                                        版次过时或框内无处可领 -> 409 退回，
                                        工单不入库、不占号。
  GET  /api/work-orders[?status=...]  工单列表
  GET  /api/work-orders/{id}           工单详情（状态、核发框、原图区域、地址）
  POST /api/work-orders/{id}/complete  完工：每单仅一次；完工后该处不再分派
  POST /api/work-orders/{id}/return   退回：每单仅一次；退回后像素释放、可再领
  GET  /api/revisions/{rid}/pages/{p}/occupancy
                                       某版次某页当前被占（已领/已核完）的页内框
页图：
  GET  /api/revisions/{rid}/pages/{p}/image   版次固定的永久页图地址

领区占用以**原图坐标**持久化：转正/重拆后旧单仍可凭工单号完工或退回；
新页领区按原图像素避开所有 active/completed 区域。领区临界区在进程写锁内
完成“读占用→求差→写单”，并发抢领不会分到同一像素；SQLite 落盘，重启不丢。
"""
from __future__ import annotations

import io
import os
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field, field_validator, model_validator

from . import allocation, geometry, imaging
from .database import (
    ORDER_COMPLETED,
    ORDER_RETURNED,
    ORDER_ACTIVE,
    Database,
    WorkOrderNotFound,
    WorkOrderStateError,
)
from .sample_image import SAMPLE_WIDTH, ensure_sample_image

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "citations.db"))
# 首次建库时的默认拆页（整图中缝一刀，两页），方便打开就能试
DEFAULT_FIRST_CUTS = [SAMPLE_WIDTH // 2]


class RevisionCreate(BaseModel):
    base_revision_id: Optional[int] = Field(
        None, description="馆员当前所据版次 id；必须等于现行版次，否则 409 退回"
    )
    rotation: int = Field(..., description="顺时针旋转角，只允许 0/90/180/270（度）")
    cuts: List[int] = Field(
        ..., description="旋转后图上的竖切线（像素列），严格递增且位于图宽之内；空数组=不拆"
    )
    note: str = Field("", description="备注，例如“转正 90° 后按书口重拆”")


class CitationCreate(BaseModel):
    revision_id: int = Field(..., description="读者打开页面时所用的版次 id")
    page_no: int = Field(..., ge=0, description="页号，从 0 开始，自左向右")
    box: List[int] = Field(..., description="页内半开像素框 [x0, y0, x1, y1)")


class ClaimRequest(BaseModel):
    """领区请求：现行版次 + 页号 + 页内框（单个 ``box`` 或多个 ``boxes``）。

    多个框按**并集**处理；服务端从并集中扣除所有已领/已核完像素，
    把剩余可领部分切成互不重叠的页内框返回。
    """

    revision_id: int = Field(
        ..., description="当前打开的**现行版次** id；必须等于最新版次，否则 409 退回"
    )
    page_no: int = Field(..., ge=0, description="页号，从 0 开始，自左向右")
    box: Optional[List[int]] = Field(
        None,
        description="单个页内半开像素框 [x0,y0,x1,y1)；与 boxes 至少给一个",
        examples=[[120, 300, 460, 900]],
    )
    boxes: Optional[List[List[int]]] = Field(
        None,
        description="多个页内半开像素框，按并集领走；例如 [[100,100,300,500],[320,100,500,500]]",
        examples=[[[120, 300, 460, 900]]],
    )
    assignee: Optional[str] = Field(
        None, max_length=64, description="校对员标识（可选，仅记录在工单上）", examples=["proofreader-zhang"]
    )
    note: str = Field("", max_length=500, description="备注（可选）")

    @field_validator("boxes", mode="before")
    @classmethod
    def _coerce_flat_boxes(cls, v):
        # 容忍把单个框直接写在 boxes 里：boxes=[x0,y0,x1,y1] -> [[x0,y0,x1,y1]]
        if isinstance(v, list) and v and all(
            isinstance(x, int) and not isinstance(x, bool) for x in v
        ):
            return [v]
        return v

    @model_validator(mode="after")
    def _normalize_boxes(self) -> "ClaimRequest":
        if self.box is None and not self.boxes:
            raise ValueError("必须提供 box（单个框）或 boxes（框列表）中的至少一个")
        normalized: List[List[int]] = []
        if self.box is not None:
            normalized.append(self.box)
        if self.boxes:
            normalized.extend(self.boxes)
        self.boxes = normalized
        self.box = None
        return self


class OrderAction(BaseModel):
    """完工/退回的可选附言（请求体可完全省略）。"""

    note: str = Field("", max_length=500, description="完工/退回说明（可选）")
    assignee: Optional[str] = Field(
        None, max_length=64, description="操作人标识（可选，仅记录）"
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(DATA_DIR, exist_ok=True)
    app.state.source_path = ensure_sample_image(DATA_DIR)
    app.state.db = Database(DB_PATH)
    db: Database = app.state.db
    # 首启播种一个默认版次（沿用整图中缝一刀）
    if db.get_latest_revision() is None:
        db.create_revision(rotation=0, cuts=list(DEFAULT_FIRST_CUTS),
                           note="初始版次：原图中缝默认一刀")
    yield


app = FastAPI(
    title="古籍扫描图：引文定位 + 校对领区服务",
    description=(
        "扫描图转正、重拆之后，读者凭固定引文号仍能定位原处；"
        "多位校对员可在同一张图上**按像素领区**、完工或退回。\n\n"
        "- 馆员按 90° 倍数旋转原图并设竖切线，生成只追加的拆页版次；\n"
        "- 读者用打开时的版次/页号/页内像素框取固定引文号，查号按现行拆页返回；\n"
        "- **校对领区** `POST /api/claims`：提交现行版次/页号/页内框，"
        "返回工单号、本版页图地址与互不重叠、恰好覆盖可领部分的页内框；\n"
        "  并发抢领按像素互斥（写锁内读占用→求差→写单）；版次过时或无处可领 409 退回、工单不入库；\n"
        "- 工单每单只能完工/退回一次；完工区域不再分派，退回区域释放可再领；\n"
        "- 占用以原图坐标持久化，转正/重拆后旧单仍可结单，新页自动避开已领与已核完区域；重启不丢；\n"
        "- 旧版次页图地址永久有效（版次只追加）。"
    ),
    version="1.1.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "meta", "description": "服务概览、源图与健康信息"},
        {"name": "librarian", "description": "馆员：转正（90° 倍数旋转）与竖切线重拆，版次只追加"},
        {"name": "pages", "description": "版次固定的永久页图地址（确定性渲染）"},
        {"name": "reader", "description": "读者：按版次/页号/页内框取固定引文号并按现行拆页查号"},
        {"name": "claims", "description": "校对员：按像素领区（并发互斥）、工单完工/退回、页占用查询"},
    ],
)


# ---------------------------------------------------------------- 工具函数

def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _source() -> Image.Image:
    return imaging.load_source(app.state.source_path)


def _get_revision_or_404(revision_id: int) -> dict:
    rev = app.state.db.get_revision_by_id(revision_id)
    if rev is None:
        raise HTTPException(status_code=404, detail=f"版次 {revision_id} 不存在")
    return rev


def _png_response(img: Image.Image) -> Response:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return Response(content=buf.getvalue(), media_type="image/png")


def _map_citation_to_current(orig_box: List[int], rev: dict, base_url: str) -> dict:
    """把原图坐标框映射到指定（现行）版次的页内框列表，并校验恰好覆盖。"""
    src = _source()
    width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
    cur_box = geometry.rotate_box(orig_box, src.width, src.height, rev["rotation"])
    geometry.validate_box(cur_box, width, height)

    regions = geometry.cuts_to_regions(width, rev["cuts"])
    pieces: list[dict] = []
    covered = 0
    for page_no, region in enumerate(regions):
        hit = geometry.intersect_box_with_region(cur_box, region)
        if hit is None:
            continue
        page_box = hit
        covered += geometry.pixel_area(page_box)
        pieces.append({
            "page_no": page_no,
            "page_image_url": f"{base_url}/api/revisions/{rev['id']}/pages/{page_no}/image",
            "page_box": page_box,
        })

    if not pieces:
        raise HTTPException(status_code=500, detail="映射失败：原框在现行版次上没有落到任何页")
    if covered != geometry.pixel_area(cur_box):
        # 数学上不应发生（轴对齐框与页区间必为平铺分割），守住“恰好覆盖”的承诺
        raise HTTPException(
            status_code=500,
            detail=f"覆盖校验失败：覆盖 {covered} 像素，原框 {geometry.pixel_area(cur_box)} 像素",
        )
    return {
        "width": width,
        "height": height,
        "cur_box": cur_box,
        "pieces": pieces,
    }


# ---------------------------------------------------------------- 概览

@app.get("/", tags=["meta"], summary="服务概览与源图信息")
def root(request: Request):
    src = _source()
    latest = app.state.db.get_latest_revision()
    return {
        "service": "古籍扫描图：引文定位 + 校对领区服务",
        "source_image": {
            "url": f"{_base_url(request)}/api/source/image",
            "width": src.width,
            "height": src.height,
        },
        "latest_revision_id": latest["id"] if latest else None,
        "work_orders": app.state.db.work_order_counts(),
        "claim_api": {
            "claim": f"{_base_url(request)}/api/claims",
            "work_orders": f"{_base_url(request)}/api/work-orders",
            "docs": f"{_base_url(request)}/docs",
        },
        "docs": f"{_base_url(request)}/docs",
    }


@app.get("/api/source/image", tags=["meta"], summary="下载内置样例源图 PNG")
def source_image():
    return _png_response(_source())


# ---------------------------------------------------------------- 版次（馆员）

@app.get("/api/revisions", tags=["librarian"], summary="列出全部拆页版次（旧版次永久保留）")
def list_revisions(request: Request):
    src = _source()
    result = []
    for rev in app.state.db.list_revisions():
        width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
        result.append({
            **rev,
            "rotated_width": width,
            "rotated_height": height,
            "page_count": imaging.page_count(width, rev["cuts"]),
            "rotated_image_url": f"{_base_url(request)}/api/revisions/{rev['id']}/rotated-image",
            "pages_url": f"{_base_url(request)}/api/revisions/{rev['id']}/pages",
        })
    return result


@app.get("/api/revisions/{revision_id}", tags=["librarian"], summary="查看单个版次")
def get_revision(revision_id: int, request: Request):
    rev = _get_revision_or_404(revision_id)
    src = _source()
    width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
    return {
        **rev,
        "rotated_width": width,
        "rotated_height": height,
        "page_count": imaging.page_count(width, rev["cuts"]),
        "pages": imaging.page_metas(rev["rotation"], rev["cuts"], src.width, src.height),
        "rotated_image_url": f"{_base_url(request)}/api/revisions/{revision_id}/rotated-image",
    }


@app.post(
    "/api/librarian/revisions",
    tags=["librarian"],
    status_code=201,
    summary="馆员：旋转原图并设竖切线，创建新版次",
)
def create_revision(payload: RevisionCreate, request: Request):
    latest = app.state.db.get_latest_revision()
    # 乐观并发：所据版次过时就退回，沿用当前拆页，不写入
    if (
        payload.base_revision_id is not None
        and latest is not None
        and payload.base_revision_id != latest["id"]
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"所据版次 {payload.base_revision_id} 已过时，现行版次为 {latest['id']}；"
                "请按现行拆页重新设定后再提交（本次退回，未生成新版次）"
            ),
        )

    if payload.rotation not in geometry.ROTATIONS:
        raise HTTPException(
            status_code=400,
            detail=f"旋转角只允许 0/90/180/270（90° 的倍数），收到 {payload.rotation}",
        )

    src = _source()
    width, height = geometry.rotated_size(src.width, src.height, payload.rotation)
    try:
        geometry.validate_cuts(payload.cuts, width)
    except ValueError as exc:
        # 切线无效：退回，沿用当前拆页
        raise HTTPException(status_code=400, detail=f"切线无效：{exc}") from exc

    rev = app.state.db.create_revision(payload.rotation, payload.cuts, payload.note)
    return JSONResponse(
        status_code=201,
        content={
            **rev,
            "rotated_width": width,
            "rotated_height": height,
            "page_count": imaging.page_count(width, rev["cuts"]),
            "pages": imaging.page_metas(rev["rotation"], rev["cuts"], src.width, src.height),
            "rotated_image_url": f"{_base_url(request)}/api/revisions/{rev['id']}/rotated-image",
            "pages_url": f"{_base_url(request)}/api/revisions/{rev['id']}/pages",
        },
    )


@app.get(
    "/api/revisions/{revision_id}/rotated-image",
    tags=["librarian"],
    summary="某版次旋转后的整图（设切线前预览用）",
)
def revision_rotated_image(revision_id: int):
    rev = _get_revision_or_404(revision_id)
    img = imaging.render_rotated(_source(), rev["rotation"])
    return _png_response(img)


@app.get("/api/revisions/{revision_id}/pages", tags=["pages"], summary="列出该版次全部页的元信息")
def list_pages(revision_id: int, request: Request):
    rev = _get_revision_or_404(revision_id)
    src = _source()
    metas = imaging.page_metas(rev["rotation"], rev["cuts"], src.width, src.height)
    for m in metas:
        m["page_image_url"] = (
            f"{_base_url(request)}/api/revisions/{revision_id}/pages/{m['page_no']}/image"
        )
    return {"revision_id": revision_id, "pages": metas}


@app.get(
    "/api/revisions/{revision_id}/pages/{page_no}/image",
    tags=["pages"],
    summary="页图（永久地址：版次只追加，旧地址始终可打开）",
)
def page_image(revision_id: int, page_no: int):
    rev = _get_revision_or_404(revision_id)
    try:
        img, _ = imaging.render_page(_source(), rev["rotation"], rev["cuts"], page_no)
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _png_response(img)


# ---------------------------------------------------------------- 引文（读者）

@app.post(
    "/api/citations",
    tags=["reader"],
    status_code=201,
    summary="读者：按打开时的版次/页号/页内框取固定引文号",
)
def create_citation(payload: CitationCreate, request: Request):
    rev = _get_revision_or_404(payload.revision_id)
    src = _source()
    width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
    regions = geometry.cuts_to_regions(width, rev["cuts"])
    if not 0 <= payload.page_no < len(regions):
        raise HTTPException(
            status_code=400,
            detail=f"页号 {payload.page_no} 越界：该版次共 {len(regions)} 页",
        )
    page_width = regions[payload.page_no][1] - regions[payload.page_no][0]
    try:
        geometry.validate_box(payload.box, page_width, height)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 页内半开框 -> 旋转后整图框 -> 原图框（持久化原图坐标）
    xs = regions[payload.page_no][0]
    lx0, ly0, lx1, ly1 = payload.box
    rotated_box = [xs + lx0, ly0, xs + lx1, ly1]
    orig_box = geometry.unrotate_box(rotated_box, src.width, src.height, rev["rotation"])

    citation = app.state.db.create_citation(
        orig_box=orig_box,
        revision_id=rev["id"],
        page_no=payload.page_no,
        page_box=payload.box,
    )
    return {
        **citation,
        "lookup_url": f"{_base_url(request)}/api/citations/{citation['citation_id']}",
    }


@app.get(
    "/api/citations/{citation_id}",
    tags=["reader"],
    summary="查号：按现行拆页返回页号/页图地址/页内框（跨页分开列）",
)
def lookup_citation(citation_id: str, request: Request):
    citation = app.state.db.get_citation_by_id(citation_id)
    if citation is None:
        raise HTTPException(status_code=404, detail=f"引文号 {citation_id} 不存在")
    latest = app.state.db.get_latest_revision()
    assert latest is not None
    mapping = _map_citation_to_current(citation["orig_box"], latest, _base_url(request))

    return {
        "citation_id": citation["citation_id"],
        "orig_box": citation["orig_box"],
        "current_revision_id": latest["id"],
        "current_revision_no": latest["revision_no"],
        "cross_page": len(mapping["pieces"]) > 1,
        "page_count": len(mapping["pieces"]),
        # 现行拆页上的整图框（旋转后坐标系），便于核对
        "current_rotated_box": mapping["cur_box"],
        "locations": mapping["pieces"],
        "taken_at": {
            "revision_id": citation["revision_id"],
            "page_no": citation["page_no"],
            "page_box": citation["page_box"],
        },
    }


@app.get(
    "/api/citations/{citation_id}/image",
    tags=["reader"],
    summary="便捷接口：该号在现行拆页下第一落点的页图",
)
def citation_image(citation_id: str):
    citation = app.state.db.get_citation_by_id(citation_id)
    if citation is None:
        raise HTTPException(status_code=404, detail=f"引文号 {citation_id} 不存在")
    latest = app.state.db.get_latest_revision()
    assert latest is not None
    mapping = _map_citation_to_current(citation["orig_box"], latest, "")
    first = mapping["pieces"][0]
    img, _ = imaging.render_page(
        _source(), latest["rotation"], latest["cuts"], first["page_no"]
    )
    return _png_response(img)


@app.get("/api/citations", tags=["reader"], summary="列出已取的全部引文号")
def list_citations():
    return app.state.db.list_citations()


# ---------------------------------------------------------------- 校对领区（校对员）

def _order_public(order: dict, base_url: str) -> dict:
    """工单序列化：补上本版页图地址与常用别名字段。"""
    rid = order["claim_revision_id"]
    pno = order["claim_page_no"]
    page_image_url = (
        f"{base_url}/api/revisions/{rid}/pages/{pno}/image"
        if base_url
        else f"/api/revisions/{rid}/pages/{pno}/image"
    )
    return {
        # 工单号（主字段 + 兼容别名）
        "order_id": order["order_id"],
        "work_order_id": order["order_id"],
        "order_no": order["seq"],
        "status": order["status"],  # active | completed | returned
        "assignee": order["assignee"],
        # 领单生效时的版次/页号（本版页图地址即按此渲染，永久可开）
        "revision_id": rid,
        "page_no": pno,
        "page_image_url": page_image_url,
        # 核发结果：互不重叠、恰好覆盖可领部分的页内框（请求所用版次坐标系）
        "page_boxes": order["page_boxes"],
        "boxes": order["page_boxes"],
        # 同一批像素的原图坐标框——跨版次分派避让的唯一依据
        "orig_regions": order["orig_regions"],
        "request_boxes": order["request_boxes"],
        # 提交框并集面积 vs 实际核发面积（差值即被已有占用切掉的像素）
        "requested_area": allocation.union_area(
            allocation.union_rects(order["request_boxes"])
        ),
        "claimed_area": order["claimed_area"],
        "note": order["note"],
        "close_note": order["close_note"],
        "created_at": order["created_at"],
        "completed_at": order["completed_at"],
        "returned_at": order["returned_at"],
        "complete_url": f"{base_url}/api/work-orders/{order['order_id']}/complete",
        "return_url": f"{base_url}/api/work-orders/{order['order_id']}/return",
    }


def _claim_rejection(status_code: int, code: str, message: str, **extra) -> JSONResponse:
    """领区退回：结构化错误体；调用方保证不写工单。"""
    content = {"error": {"code": code, "message": message}, "detail": {"code": code, "message": message}}
    content.update(extra)
    return JSONResponse(status_code=status_code, content=content)


@app.post(
    "/api/claims",
    tags=["claims"],
    status_code=201,
    summary="校对员：按现行版次/页号/页内框领区（并发像素互斥）",
)
def create_claim(payload: ClaimRequest, request: Request):
    """领走提交框内尚未被领（active）、也未核完（completed）的像素。

    处理顺序（整段在数据库写锁内，以领单生效瞬间的状态为准）：

    1. 版次必须存在且为**现行版次**，否则 409 ``stale_revision`` 退回；
    2. 页号/页内框必须合法，否则 400；
    3. 取所有 active/completed 工单的原图区域，映射到本版旋转整图坐标系；
    4. 请求框并集减去占用并集，切成互不重叠的页内框；
    5. 可领面积为 0 -> 409 ``nothing_claimable`` 退回，**不建工单、不占号**；
    6. 否则生成 ``WO-xxxxxx`` 工单并持久化原图区域，返回工单号、本版页图地址、
       互不重叠且恰好覆盖可领部分的页内框。
    """
    db: Database = app.state.db
    base_url = _base_url(request)

    rev = db.get_revision_by_id(payload.revision_id)
    if rev is None:
        raise HTTPException(status_code=404, detail=f"版次 {payload.revision_id} 不存在")
    latest = db.get_latest_revision()
    assert latest is not None

    # 临界区：与所有其他领区/改版写入互斥，保证“生效时状态”一致
    with db.claim_section():
        # 锁内再取一次现行版次（持锁期间不可能有新版次写入）
        latest = db.get_latest_revision()
        assert latest is not None
        if rev["id"] != latest["id"]:
            return _claim_rejection(
                409,
                "stale_revision",
                f"所据版次 {rev['id']} 已过时，现行版次为 {latest['id']}；"
                "请按现行版次重新打开页面后再领（本次退回，工单未入库）",
                current_revision_id=latest["id"],
                current_revision_no=latest["revision_no"],
            )

        src = _source()
        width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
        regions = geometry.cuts_to_regions(width, rev["cuts"])
        if not 0 <= payload.page_no < len(regions):
            raise HTTPException(
                status_code=400,
                detail=f"页号 {payload.page_no} 越界：版次 {rev['id']} 共 {len(regions)} 页",
            )
        page_xs, page_xe = regions[payload.page_no]
        page_width = page_xe - page_xs

        # 校验全部输入框（页内坐标）
        for box in payload.boxes:
            try:
                geometry.validate_box(box, page_width, height)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"页内框无效：{exc}") from exc

        # 1) 请求并集 -> 本版旋转整图坐标系（页内框加页区起点）
        request_rot = [
            [page_xs + x0, y0, page_xs + x1, y1]
            for (x0, y0, x1, y1) in payload.boxes
        ]
        request_union = allocation.union_rects(request_rot)

        # 2) 占用集（原图坐标）-> 本版旋转整图坐标系
        occupied_orders = db.list_occupied_work_orders()
        blocked_rot: List[List[int]] = []
        blocked_sources: List[dict] = []
        for order in occupied_orders:
            for orig_region in order["orig_regions"]:
                mapped = geometry.rotate_box(
                    orig_region, src.width, src.height, rev["rotation"]
                )
                # 防御性校验：映射结果必须落在本版画布内
                geometry.validate_box(mapped, width, height)
                blocked_rot.append(mapped)
            blocked_sources.append({
                "order_id": order["order_id"],
                "status": order["status"],
            })

        # 3) 求可领差集（旋转整图坐标系中的互不重叠矩形）
        grant_rot = allocation.difference(request_union, blocked_rot)

        # 4) 回到请求页的页内坐标（差集本就在该页列区间内，求交仅为兜底）
        page_boxes: List[List[int]] = []
        orig_regions: List[List[int]] = []
        covered = 0
        for rect in grant_rot:
            hit = geometry.intersect_box_with_region(rect, (page_xs, page_xe))
            if hit is None:
                continue
            page_boxes.append(hit)
            rotated_page_box = [page_xs + hit[0], hit[1], page_xs + hit[2], hit[3]]
            orig_region = geometry.unrotate_box(
                rotated_page_box, src.width, src.height, rev["rotation"]
            )
            geometry.validate_box(orig_region, src.width, src.height)
            orig_regions.append(orig_region)
            covered += geometry.pixel_area(hit)

        if not page_boxes or covered == 0:
            return _claim_rejection(
                409,
                "nothing_claimable",
                "提交的框内已全部被其他校对员领取或已核完，没有可领像素"
                "（本次退回，工单未入库、不占工单号）",
                revision_id=rev["id"],
                page_no=payload.page_no,
                requested_boxes=payload.boxes,
                occupied_by=blocked_sources,
            )

        # 运行时不变量：返回框互不重叠，且面积恰好等于差集面积
        if not allocation.rects_disjoint(page_boxes):
            raise HTTPException(status_code=500, detail="内部错误：核发页内框存在重叠")
        if covered != allocation.union_area(grant_rot):
            raise HTTPException(
                status_code=500,
                detail=(
                    f"覆盖校验失败：页内框合计 {covered} 像素，"
                    f"可领差集 {allocation.union_area(grant_rot)} 像素"
                ),
            )

        order = db.insert_work_order(
            status=ORDER_ACTIVE,
            assignee=(payload.assignee or "").strip(),
            claim_revision_id=rev["id"],
            claim_page_no=payload.page_no,
            request_boxes=payload.boxes,
            page_boxes=page_boxes,
            orig_regions=orig_regions,
            claimed_area=covered,
            note=payload.note,
        )

    return JSONResponse(status_code=201, content=_order_public(order, base_url))


@app.post(
    "/api/claim",
    tags=["claims"],
    status_code=201,
    summary="领区（/api/claims 的单数路径别名，请求体与返回完全相同）",
)
def create_claim_singular_alias(payload: ClaimRequest, request: Request):
    """兼容单数路径 ``POST /api/claim``；直接复用领区主逻辑。"""
    return create_claim(payload, request)


@app.get("/api/work-orders", tags=["claims"], summary="列出领区工单（可按状态过滤）")
def list_work_orders(request: Request, status: Optional[str] = None):
    if status is not None and status not in (ORDER_ACTIVE, ORDER_COMPLETED, ORDER_RETURNED):
        raise HTTPException(
            status_code=400,
            detail=f"status 只允许 active/completed/returned，收到 {status!r}",
        )
    base_url = _base_url(request)
    orders = app.state.db.list_work_orders(status)
    return {
        "count": len(orders),
        "status_filter": status,
        "orders": [_order_public(o, base_url) for o in orders],
    }


@app.get("/api/work-orders/{order_id}", tags=["claims"], summary="查询单个领区工单")
def get_work_order(order_id: str, request: Request):
    order = app.state.db.get_work_order_by_id(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"工单号 {order_id} 不存在")
    return _order_public(order, _base_url(request))


def _close_order(order_id: str, target: str, payload: Optional[OrderAction], request: Request):
    note = payload.note if payload is not None else ""
    try:
        order = app.state.db.transition_work_order(order_id, target, note)
    except WorkOrderNotFound as exc:
        raise HTTPException(status_code=404, detail=f"工单号 {order_id} 不存在") from exc
    except WorkOrderStateError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "order_already_closed",
                "message": str(exc),
                "order_id": order_id,
                "current_status": exc.status,
            },
        ) from exc
    return _order_public(order, _base_url(request))


@app.post(
    "/api/work-orders/{order_id}/complete",
    tags=["claims"],
    summary="工单完工（核完）：每单仅一次；完工后该处不再分派",
)
def complete_work_order(order_id: str, request: Request, payload: Optional[OrderAction] = None):
    return _close_order(order_id, ORDER_COMPLETED, payload, request)


@app.post(
    "/api/work-orders/{order_id}/return",
    tags=["claims"],
    summary="工单退回：每单仅一次；退回后框内像素释放、可再领",
)
def return_work_order(order_id: str, request: Request, payload: Optional[OrderAction] = None):
    return _close_order(order_id, ORDER_RETURNED, payload, request)


@app.get(
    "/api/revisions/{revision_id}/pages/{page_no}/occupancy",
    tags=["claims"],
    summary="某版次某页当前已被领取/已核完的页内框（只读投影）",
)
def page_occupancy(revision_id: int, page_no: int, request: Request):
    """把所有 active/completed 工单的原图区域投影到指定版次的指定页。

    返回的 ``occupied_boxes`` 是该页坐标系下互不重叠的占用框，
    与领区接口做差集时使用的占用集完全同源，便于 /docs 核对与前端着色。
    """
    rev = _get_revision_or_404(revision_id)
    src = _source()
    width, height = geometry.rotated_size(src.width, src.height, rev["rotation"])
    regions = geometry.cuts_to_regions(width, rev["cuts"])
    if not 0 <= page_no < len(regions):
        raise HTTPException(
            status_code=400,
            detail=f"页号 {page_no} 越界：版次 {revision_id} 共 {len(regions)} 页",
        )
    page_xs, page_xe = regions[page_no]

    occupied_boxes: List[List[int]] = []
    occupied_by: List[dict] = []
    for order in app.state.db.list_occupied_work_orders():
        hits_on_page = 0
        for orig_region in order["orig_regions"]:
            mapped = geometry.rotate_box(
                orig_region, src.width, src.height, rev["rotation"]
            )
            hit = geometry.intersect_box_with_region(mapped, (page_xs, page_xe))
            if hit is not None:
                occupied_boxes.append(hit)
                hits_on_page += 1
        if hits_on_page:
            occupied_by.append({
                "order_id": order["order_id"],
                "status": order["status"],
                "assignee": order["assignee"],
                "page_pieces": hits_on_page,
            })

    occupied_boxes = allocation.union_rects(occupied_boxes)
    return {
        "revision_id": revision_id,
        "page_no": page_no,
        "page_image_url": f"{_base_url(request)}/api/revisions/{revision_id}/pages/{page_no}/image",
        "occupied_boxes": occupied_boxes,
        "occupied_area": allocation.union_area(occupied_boxes),
        "occupied_by": occupied_by,
    }
