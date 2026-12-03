"""端到端业务测试（FastAPI TestClient + 真实 PNG 像素核验）。

覆盖题目要求的三个自测：
1. 转正后从旧页取号；
2. 跨页查号；
3. 再次改版后，用已返回的旧地址取图，且与框相符。
另含：切线无效退回、所据版次过时退回、旧版次永久可访问。
"""
import io

from PIL import Image

from app import geometry


def _png(client, url: str) -> Image.Image:
    resp = client.get(url)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "image/png"
    return Image.open(io.BytesIO(resp.content)).convert("RGB")


def _orig_content(client, orig_box: list[int]) -> bytes:
    """原图半开坐标框对应的原始像素内容。"""
    src = _png(client, "/api/source/image")
    x0, y0, x1, y1 = orig_box
    crop = src.crop((x0, y0, x1, y1))
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    return buf.getvalue()


def _new_revision(client, base_id, rotation, cuts, note=""):
    resp = client.post("/api/librarian/revisions", json={
        "base_revision_id": base_id, "rotation": rotation,
        "cuts": cuts, "note": note,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------- 基础行为

def test_root_and_seeded_first_revision(client):
    root = client.get("/").json()
    assert root["source_image"]["width"] == 1000
    assert root["source_image"]["height"] == 1400
    revs = client.get("/api/revisions").json()
    assert len(revs) == 1
    assert revs[0]["rotation"] == 0
    assert revs[0]["page_count"] == 2  # 中缝默认一刀


def test_page_image_urls_match_declared_sizes(client):
    rev = client.get("/api/revisions").json()[0]
    pages = client.get(rev["pages_url"]).json()["pages"]
    assert [p["width"] for p in pages] == [500, 500]
    for p in pages:
        img = _png(client, p["page_image_url"])
        assert img.size == (p["width"], p["height"])


def test_invalid_cut_rejected_and_current_split_kept(client):
    before = client.get("/api/revisions").json()
    # 切线越界
    resp = client.post("/api/librarian/revisions", json={
        "base_revision_id": before[-1]["id"], "rotation": 0, "cuts": [1000],
    })
    assert resp.status_code == 400
    # 非递增
    resp = client.post("/api/librarian/revisions", json={
        "base_revision_id": before[-1]["id"], "rotation": 0, "cuts": [700, 400],
    })
    assert resp.status_code == 400
    # 非法旋转角
    resp = client.post("/api/librarian/revisions", json={
        "base_revision_id": before[-1]["id"], "rotation": 45, "cuts": [500],
    })
    assert resp.status_code == 400
    # 退回：没有产生新版次，沿用当前拆页
    after = client.get("/api/revisions").json()
    assert after == before


def test_stale_base_revision_rejected(client):
    revs = client.get("/api/revisions").json()
    r1 = revs[0]["id"]
    r2 = _new_revision(client, r1, 0, [250, 500, 750], "三拆")["id"]
    # 仍以 r1 为所据版次提交 -> 409 退回
    resp = client.post("/api/librarian/revisions", json={
        "base_revision_id": r1, "rotation": 0, "cuts": [300],
    })
    assert resp.status_code == 409
    # 未新增版次，现行仍是 r2
    assert client.get("/").json()["latest_revision_id"] == r2
    # 以现行 r2 提交则成功
    r3 = _new_revision(client, r2, 0, [400, 800], "再拆")
    assert client.get("/").json()["latest_revision_id"] == r3["id"]


def test_citation_box_validation(client):
    rev = client.get("/api/revisions").json()[0]
    # 页宽 500，x1=501 越界
    resp = client.post("/api/citations", json={
        "revision_id": rev["id"], "page_no": 0, "box": [10, 10, 501, 20],
    })
    assert resp.status_code == 400
    # 页号越界
    resp = client.post("/api/citations", json={
        "revision_id": rev["id"], "page_no": 9, "box": [10, 10, 20, 20],
    })
    assert resp.status_code == 400


# ---------------------------------------------------------------- 场景一

def test_scenario_1_cite_from_old_page_after_rotation(client):
    """转正（顺时针 90°）后，读者在旧版次页面上取号，再按现行版次查回。"""
    r1 = client.get("/api/revisions").json()[0]

    # 馆员把扫描图顺时针转正 90°，旋转后图宽 1400，按新宽设两条切线
    r2 = _new_revision(client, r1["id"], 90, [466, 932], "转正 90° 后重拆")
    assert (r2["rotated_width"], r2["rotated_height"]) == (1400, 1000)
    assert r2["page_count"] == 3

    # 读者仍打开旧版次 r1 的第 0 页（宽 500），在页内选一个框取号
    page_box = [120, 300, 360, 720]
    resp = client.post("/api/citations", json={
        "revision_id": r1["id"], "page_no": 0, "box": page_box,
    })
    assert resp.status_code == 201, resp.text
    citation = resp.json()
    cid = citation["citation_id"]
    assert cid.startswith("CIT-")

    # 取号时的原图坐标：页内框先平移回 r1 整图（r1 无旋转）
    expected_orig = [120, 300, 360, 720]
    assert citation["orig_box"] == expected_orig

    # 查号：按现行版次 r2 返回
    lookup = client.get(f"/api/citations/{cid}").json()
    assert lookup["current_revision_id"] == r2["id"]
    assert lookup["taken_at"]["revision_id"] == r1["id"]

    # 现行版次上的整图框 = 原图框旋转 90°
    expected_cur = geometry.rotate_box(expected_orig, 1000, 1400, 90)
    assert lookup["current_rotated_box"] == expected_cur

    # 像素一致性（整图层面，几何上严格）：
    # 先把旋转整图逆旋转回原图方向，再按每个落点逆变换得到的原图框裁切，
    # 必须与直接从原图对应区域裁出的像素逐点相同。
    rot_img = _png(client, f"/api/revisions/{r2['id']}/rotated-image")
    whole_back = rot_img.transpose(Image.Transpose.ROTATE_90)
    src = _png(client, "/api/source/image")
    pages_meta = {
        p["page_no"]: p
        for p in client.get(f"/api/revisions/{r2['id']}/pages").json()["pages"]
    }
    covered_orig = []
    for loc in lookup["locations"]:
        xs = pages_meta[loc["page_no"]]["region"][0]
        lx0, ly0, lx1, ly1 = loc["page_box"]
        rotated_box = [xs + lx0, ly0, xs + lx1, ly1]
        ob = geometry.unrotate_box(rotated_box, 1000, 1400, 90)
        covered_orig.append(ob)
        assert whole_back.crop(tuple(ob)).tobytes() == src.crop(tuple(ob)).tobytes()

    # 各落点逆变换后的并集恰好等于原框（无缝无叠）
    assert [
        min(b[0] for b in covered_orig), min(b[1] for b in covered_orig),
        max(b[2] for b in covered_orig), max(b[3] for b in covered_orig),
    ] == expected_orig

    # 整框再复核一次：逆旋转整图按原框裁，与原图直接裁出的 PNG 字节一致
    buf = io.BytesIO()
    whole_back.crop(tuple(expected_orig)).save(buf, format="PNG")
    assert buf.getvalue() == _orig_content(client, expected_orig)


# ---------------------------------------------------------------- 场景二

def test_scenario_2_cross_page_lookup_splits_and_covers_exactly(client):
    """新切线切过引文框 -> 查号跨两页分开列，合起来恰好覆盖原框。"""
    r1 = client.get("/api/revisions").json()[0]

    # 取号框落在 r1 第 0 页右缘（半开框 [430,500)，右端正好贴中缝切线）
    box_p0 = [430, 400, 500, 900]
    c1 = client.post("/api/citations", json={
        "revision_id": r1["id"], "page_no": 0, "box": box_p0,
    }).json()
    # 该框原图坐标即 [430,500)；再在页 1 取靠左的框（原图 [500,620)），
    # 让新切线 540 落在其中以保证跨页（见下）。
    box_p1 = [0, 400, 120, 900]
    c2 = client.post("/api/citations", json={
        "revision_id": r1["id"], "page_no": 1, "box": box_p1,
    }).json()

    # 馆员重拆：
    # - 切线 460 落在 c1 的框 [430,500) 内；
    # - 切线 540 落在 c2 的框 [500,620) 内。两者都会跨页。
    r2 = _new_revision(client, r1["id"], 0, [460, 540], "重拆为三页")

    lookup1 = client.get(f"/api/citations/{c1['citation_id']}").json()
    assert lookup1["cross_page"] is True
    assert lookup1["page_count"] == 2
    assert [loc["page_no"] for loc in lookup1["locations"]] == [0, 1]
    # 页内框（半开口径）：原框 [430, 500) 被切线 460 切成
    # 页0 的 [430,460) 与页1 区域 [460,540) 内的 [460,500) -> 页内 [0,40)
    assert lookup1["locations"][0]["page_box"] == [430, 400, 460, 900]
    assert lookup1["locations"][1]["page_box"] == [0, 400, 40, 900]
    # 面积之和恰好等于原框面积
    total = sum(geometry.pixel_area(loc["page_box"]) for loc in lookup1["locations"])
    assert total == geometry.pixel_area(c1["orig_box"])

    lookup2 = client.get(f"/api/citations/{c2['citation_id']}").json()
    assert lookup2["cross_page"] is True
    # 原框 [500,620) 被切线 540 切：
    # 页1 区域 [460,540) 内的 [500,540) -> 页内 [40,80)
    # 页2 区域 [540,1000) 内的 [540,620) -> 页内 [0,80)
    assert lookup2["locations"][0]["page_box"] == [40, 400, 80, 900]
    assert lookup2["locations"][1]["page_box"] == [0, 400, 80, 900]

    # 像素核验：跨页两片各自裁出来，按现行整图坐标拼回后等于原图框
    for lookup, orig_box in [(lookup1, c1["orig_box"]), (lookup2, c2["orig_box"])]:
        expected = _orig_content(client, orig_box)
        rot_img = _png(client, f"/api/revisions/{r2['id']}/rotated-image")
        x0, y0, x1, y1 = lookup["current_rotated_box"]
        buf = io.BytesIO()
        rot_img.crop((x0, y0, x1, y1)).save(buf, format="PNG")
        assert buf.getvalue() == expected  # rotation=0，整图即原图


# ---------------------------------------------------------------- 场景三

def test_scenario_3_old_urls_still_open_after_another_revision(client):
    """再次改版后，读者用早先返回的地址仍能打开与框相符的页图。"""
    r1 = client.get("/api/revisions").json()[0]
    citation = client.post("/api/citations", json={
        "revision_id": r1["id"], "page_no": 0, "box": [80, 250, 300, 640],
    }).json()
    cid = citation["citation_id"]

    # 第一次查号，保存返回的地址与框（此时现行 = r2）
    r2 = _new_revision(client, r1["id"], 0, [350, 700], "第二次拆页")
    lookup_r2 = client.get(f"/api/citations/{cid}").json()
    saved = [
        (loc["page_image_url"], list(loc["page_box"]))
        for loc in lookup_r2["locations"]
    ]
    assert lookup_r2["current_revision_id"] == r2["id"]

    # 再次改版：转正 180° 且换切线（r3）
    r3 = _new_revision(client, r2["id"], 180, [500], "第三次拆页：180°")
    assert client.get("/").json()["latest_revision_id"] == r3["id"]

    # 早先保存的 r2 地址依旧可打开，尺寸与 r2 页面元信息一致
    for url, box in saved:
        img = _png(client, url)
        assert img.width > box[2] and img.height > box[3]
    # 旧版次元信息、整图、页图全部仍可访问
    assert client.get(f"/api/revisions/{r1['id']}").status_code == 200
    assert client.get(f"/api/revisions/{r2['id']}/rotated-image").status_code == 200

    # 关键：旧地址 + 旧框裁出的内容，与引文号原图框对应区域像素逐点相同
    # （r2 的 rotation=0，页图方向与原图一致，可直接比较）
    src = _png(client, "/api/source/image")
    pages_r2 = {
        p["page_no"]: p
        for p in client.get(f"/api/revisions/{r2['id']}/pages").json()["pages"]
    }
    for url, box in saved:
        page_no = int(url.rsplit("/", 2)[-2])
        xs = pages_r2[page_no]["region"][0]
        ob = [xs + box[0], box[1], xs + box[2], box[3]]
        assert _png(client, url).crop(tuple(box)).tobytes() == \
            src.crop(tuple(ob)).tobytes()

    # 现行 r3 查号同样能定位，且逆变换后覆盖原框
    lookup_r3 = client.get(f"/api/citations/{cid}").json()
    assert lookup_r3["current_revision_id"] == r3["id"]
    # 先整图逆旋转回原图方向，再按原框裁切（避免先裁后转的几何错位）
    rot_img = _png(client, f"/api/revisions/{r3['id']}/rotated-image")
    whole_back = rot_img.transpose(Image.Transpose.ROTATE_180)
    buf = io.BytesIO()
    whole_back.crop(tuple(citation["orig_box"])).save(buf, format="PNG")
    assert buf.getvalue() == _orig_content(client, citation["orig_box"])

    # 现行各落点面积之和 == 原框面积（恰好覆盖）
    total = sum(
        geometry.pixel_area(loc["page_box"]) for loc in lookup_r3["locations"]
    )
    assert total == geometry.pixel_area(citation["orig_box"])


def test_unknown_identifiers_return_404(client):
    assert client.get("/api/citations/CIT-999999").status_code == 404
    assert client.get("/api/revisions/999/pages/0/image").status_code == 404
    rev = client.get("/api/revisions").json()[0]
    assert client.get(f"/api/revisions/{rev['id']}/pages/7/image").status_code == 404
