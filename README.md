# 古籍引文定位服务

扫描图**转正、重拆**之后，读者仍能凭一个**固定引文号**找到原处内容。
FastAPI + SQLite + Pillow 实现，Docker Compose 一键启动，内置一张样例 PNG。

## 它解决什么问题

1. 馆员把扫描图按 90° 的倍数旋转（转正），并在旋转后的图上设竖切线重拆页；
2. 读者在“打开时的版次”上用 **版次 + 页号 + 页内像素框** 换一个固定引文号；
3. 以后再怎么改版，查号都按**现行拆页**返回：页号、**永久页图地址**、页内像素框；
   框被新切线切开时**跨页分开列**，各片合起来**恰好覆盖**原框所指内容；
4. 早先返回的页图地址在再次改版后**仍然能打开**，且打开的图与框相符。

## 启动

```bash
docker compose up --build
# 打开交互文档
#   http://localhost:8000/docs
```

SQLite 库与样例图存放在命名卷 `citation-data`（容器内 `/data`），
重启不丢；首次启动自动生成样例图 `sample.png` 并播种一个“中缝一刀”的初始版次。

本地不使用 Docker 时：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DATA_DIR=./data DB_PATH=./data/citations.db uvicorn app.main:app --reload
pytest            # 23 个测试
```

## 在 /docs 试拆页与查引文（推荐路径）

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| 1 | `GET /api/source/image` | 下载内置样例源图（1000×1400，带 TOP 朝向箭头、四角标、8 栏竖排） |
| 2 | `GET /api/revisions` | 看现有版次，首启已有 id=1 的初始版次（切线 [500]，两页） |
| 3 | `POST /api/librarian/revisions` | 馆员转正+重拆，例如 `{"base_revision_id":1,"rotation":90,"cuts":[466,932]}` |
| 4 | `GET /api/revisions/{id}/rotated-image` | 预览旋转后的整图 |
| 5 | `GET /api/revisions/{id}/pages` / `.../pages/{n}/image` | 看拆出的页 |
| 6 | `POST /api/citations` | 读者取号，如 `{"revision_id":1,"page_no":0,"box":[120,300,500,900]}` |
| 7 | `GET /api/citations/{id}` | 查号：按现行版次返回 `locations`（跨页时多条） |
| 8 | 重复 3 再改版，然后重放 7 | 旧引文号按新拆页定位；步骤 5 的旧地址依旧可打开 |

## 坐标约定（重要）

* 像素框 `box = [x0, y0, x1, y1)` 为**半开区间**，与 Pillow `Image.crop((x0,y0,x1,y1))`
  同口径；原点在左上角，单位像素，面积 `(x1-x0)*(y1-y0)`。
* 旋转角为**顺时针**，只允许 0/90/180/270；服务端用 Pillow 转置
  （顺时针 90 = `ROTATE_270`），无损且结果确定。
* 竖切线 `cuts` 是旋转后图上的像素列边界，严格递增、位于 `(0, 图宽)`；
  切线 `c` 把列 `c-1` 与 `c` 分开，页区间为 `[0,c0),[c0,c1),…`。

## 数据模型（SQLite）

* `revisions`：版次**只追加**。字段 `id, revision_no, rotation, cuts(JSON), note, created_at`。
* `citations`：固定引文号 `CIT-000001` 起顺序发放；保存**原图坐标** `orig_box`
  （外加取号时的版次/页号/页内框仅作溯源）。

引文之所以能跨版次定位，关键在于**持久化原图坐标**：

```
取号：页内框 --(加页区起点)--> 旋转后整图框 --(逆旋转)--> 原图框（入库）
查号：原图框 --(按现行版次旋转)--> 现行整图框 --(与各页区间求交)--> 多个页内框
```

轴对齐框与页区间是平铺分割，各交点面积之和恒等于原框面积（服务端另有运行时校验，
不符直接 500，杜绝“覆盖不全/重复”）。

## 退回规则（不产生新版次，沿用当前拆页）

* 所据版次过时：`base_revision_id` ≠ 现行版次 id → **409**；
* 旋转角不是 0/90/180/270 → **400**；
* 切线越界、重复或非递增 → **400**。

## 永久地址为什么成立

页图不预生成、不落盘，由“源图 + 版次参数（rotation/cuts）+ 页号”**确定性渲染**。
版次只追加、永不改写，因此 `/api/revisions/{旧版次id}/pages/{页号}/image`
在任何时候返回的都是同一张图，旧引文号里保存的地址长期有效。

## 目录

```
app/
  main.py          FastAPI 路由与请求模型
  geometry.py      旋转/逆旋转、框变换、切线分区、校验
  imaging.py       旋转渲染与按页裁切（确定性、无落盘）
  database.py      SQLite 版次/引文（WAL + 写锁）
  sample_image.py  内置样例 PNG 的确定性生成
tests/             pytest：几何单测 + 三个业务场景 + 退回/404
Dockerfile, docker-compose.yml, requirements.txt
```

## 实测结果

见 `测试与实测记录.md`（23 个 pytest 全绿，含三个指定场景的像素级核验，
以及真实 uvicorn 下的 curl 全流程）。
