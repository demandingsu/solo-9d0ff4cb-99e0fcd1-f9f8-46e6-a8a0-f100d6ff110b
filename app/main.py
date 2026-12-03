"""引文定位服务 FastAPI 应用。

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
页图：
  GET  /api/revisions/{rid}/pages/{p}/image   版次固定的永久页图地址
"""
from __future__ import annotations

import io
import os
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field

from . import geometry, imaging
from .database import Database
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
    title="古籍引文定位服务",
    description=(
        "扫描图转正、重拆之后，读者凭固定引文号仍能定位原处。\n\n"
        "- 馆员按 90° 倍数旋转原图并设竖切线，生成只追加的拆页版次；\n"
        "- 读者用打开时的版次/页号/页内像素框取固定引文号；\n"
        "- 查号按**现行拆页**返回页号、永久页图地址和页内框，"
        "跨页分开列且恰好覆盖原框；\n"
        "- 旧版次页图地址永久有效（版次只追加）。"
    ),
    version="1.0.0",
    lifespan=lifespan,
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
        "service": "古籍引文定位服务",
        "source_image": {
            "url": f"{_base_url(request)}/api/source/image",
            "width": src.width,
            "height": src.height,
        },
        "latest_revision_id": latest["id"] if latest else None,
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
