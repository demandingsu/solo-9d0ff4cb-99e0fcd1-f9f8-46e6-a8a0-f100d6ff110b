# 古籍扫描图：引文定位 + 校对领区服务

扫描图**转正、重拆**之后，读者仍能凭一个**固定引文号**找到原处内容；
多位校对员还能在同一张扫描图上**按像素领区**：提交现行版次/页号/页内框，
领走框内尚无人领、也未核完的部分，拿到**工单号 + 本版页图地址 + 互不重叠、
恰好覆盖可领部分的页内框**；完工/退回每单一次，并发抢领像素互斥，
转正重拆后旧单仍可结单、新页自动避让，重启不丢。
FastAPI + SQLite + Pillow 实现，Docker Compose 一键启动，内置一张样例 PNG。

## 它解决什么问题

1. 馆员把扫描图按 90° 的倍数旋转（转正），并在旋转后的图上设竖切线重拆页；
2. 读者在“打开时的版次”上用 **版次 + 页号 + 页内像素框** 换一个固定引文号；
3. 以后再怎么改版，查号都按**现行拆页**返回：页号、**永久页图地址**、页内像素框；
   框被新切线切开时**跨页分开列**，各片合起来**恰好覆盖**原框所指内容；
4. 早先返回的页图地址在再次改版后**仍然能打开**，且打开的图与框相符；
5. 多位校对员分头核读同一张图：`POST /api/claims` 以**原图像素**为最小分派单位，
   已领（active）与已核完（completed）的区域不再分派；两人并发领同一区域也不会
   分到同一像素；工单可完工或退回（各一次），退回后像素释放、可再领；
   转正/重拆后旧工单照常结单，新页领区按原图坐标避开所有在派区域。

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
pytest            # 66 个测试（几何 14 + 集合运算 29 + 引文 9 + 领区 14）
```

真实 uvicorn 进程下的领区全流程 / 并发抢领 / 重启自测（见
`scripts/run_live_checks.sh`，会自建临时数据目录与端口）：

```bash
bash scripts/run_live_checks.sh        # 领区冒烟 46 项 + 重启 seed/verify 12 项断言全过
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

## 校对员领区 API（v1.1，在 /docs 的 `claims` 分组演示）

核心诉求：几位校对员分头核读同一张图，领走提交框内**尚无人领、也未核完**的
像素；服务端返回工单号、**本版页图地址**和一组**互不重叠、合起来恰好覆盖可领
部分**的页内框。

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| 1 | `GET /api/revisions` | 确认当前现行版次 id（首启为 id=1） |
| 2 | `GET /api/revisions/{id}/pages` | 看现行版次的页号与每页宽高 |
| 3 | `POST /api/claims` | 领区：`{"revision_id":1,"page_no":0,"box":[100,200,400,800],"assignee":"校对甲"}`；多框用 `boxes:[[...],[...]]`（按并集）。单数路径 `POST /api/claim` 同义 |
| 4 | 响应 | `order_id`=`WO-000001`（工单号）、`page_image_url`（本版页图永久地址）、`page_boxes`（互不重叠的核发页内框）、`orig_regions`（同批像素的原图坐标）、`claimed_area`/`requested_area` |
| 5 | `GET /api/work-orders/{WO-...}` | 查工单状态与核发框；`GET /api/work-orders?status=active|completed|returned` 列表 |
| 6 | `GET /api/revisions/{rid}/pages/{n}/occupancy` | 只读看该页当前被占（已领/已核完）的页内框，便于前端着色 |
| 7 | `POST /api/work-orders/{WO-...}/complete` | 完工（可带 `{"note":"..."}` 或空体）；每单一次，重复 -> 409 |
| 8 | `POST /api/work-orders/{WO-...}/return` | 退回；每单一次，重复 -> 409；退回后像素释放可再领 |

### 领区的精确语义

* **退回（不入库、不占工单号）**：
  * 所据版次不是现行版次 -> `409 {"detail":{"code":"stale_revision",...}}`；
  * 提交框内扣除占用后无可领像素 -> `409 {"detail":{"code":"nothing_claimable",...}}`；
  * 版次/页号/框本身非法 -> 404（版次不存在）/ 400（页号越界、框越界或退化）/ 422（请求体缺框）。
* **占用模型（原图坐标）**：每张工单保存核发区域的原图框 `orig_regions`。
  占用集 = 所有 `status IN ('active','completed')` 工单的原图区域并集；
  `returned` 工单的区域立即释放。完工后该区域永远不再分派（除非……不会，终态不可逆），
  退回后可被任意新单重新领取。
* **跨版次避让**：领区求差在“请求版次的旋转整图坐标系”中进行——
  请求页内框加页区起点得到整图框；占用原图框经 `rotate_box` 映射到同一坐标系；
  轴对齐矩形差集切成互不重叠片，再平移回页内坐标，并逆变换回原图入库。
  因此转正（90/180/270）或重拆（新切线）之后，新页天然按**原图像素**避开旧单。
* **并发互斥**：`POST /api/claims` 的“读占用 → 矩形求差 → 写工单”整段在
  进程内可重入写锁 + 单个 SQLite 连接事务中完成；工单号 `WO-xxxxxx` 顺序发放，
  被退回的请求在插入前返回，不消耗序号。单进程 uvicorn（Compose 默认）下，
  两人并发领同一像素集合，只有一个请求能拿到该像素，其余收到 `nothing_claimable`；
  混合重叠抢领时所有在派工单的原图区域两两交集面积为 0（有自动化与真实 HTTP 双自测）。
* **旧单结单不受改版影响**：完工/退回只按工单号改状态，不校验版次；
  工单里保存的 `revision_id/page_no/page_boxes/page_image_url` 指向只追加的旧版次，
  地址永久可开、框与图相符。
* **恰好覆盖的运行时校验**：返回框必须两两不重叠，且页内框面积和等于差集面积，
  不符直接 500（与引文链路同一套几何口径与断言）。

### /docs 上手建议（约 2 分钟）

1. 打开 `http://localhost:8000/docs`，先 `GET /` 看 `latest_revision_id` 与工单计数；
2. 展开 **claims → POST /api/claims**，点 “Try it out”，用默认示例（r1 第 0 页
   `[120,300,460,900]`）Execute，复制返回的 `order_id` 与 `page_image_url`；
3. 用 `GET .../pages/0/image`（或直接开 `page_image_url`）看图，用
   `GET /api/revisions/1/pages/0/occupancy` 看刚领走的框；
4. 再对同一框 POST 一次 `/api/claims`，观察 `409 nothing_claimable`（工单不增加）；
5. 调 `POST /api/work-orders/{order_id}/complete` 完工，再重复一次看 409；
6. 到 **librarian → POST /api/librarian/revisions** 建一个转正+重拆新版次
   （如 `{"base_revision_id":1,"rotation":90,"cuts":[466,932]}`），
   然后用新 `revision_id=2` 在新页领区，观察返回框自动绕开旧单区域；
   对之前的旧工单调 `/return`，再领同区域即可整框拿回。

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
* `work_orders`：领区工单 `WO-000001` 起顺序发放。字段 `id, seq, status
  (active/completed/returned), assignee, claim_revision_id, claim_page_no,
  request_boxes(JSON 提交框), page_boxes(JSON 核发页内框), orig_regions(JSON
  核发原图区域), claimed_area, note, close_note, created_at, completed_at,
  returned_at`。占用计算只认 `active+completed` 的 `orig_regions`；
  退回行保留作历史但释放像素。新表由 `CREATE TABLE IF NOT EXISTS` 自动建立，
  旧卷升级无需迁移脚本。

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
  main.py          FastAPI 路由与请求模型（引文 + 领区工单 + 占用投影）
  geometry.py      旋转/逆旋转、框变换、切线分区、校验
  allocation.py    矩形并集/差集/相邻合并：领区“恰好覆盖”的纯集合运算
  imaging.py       旋转渲染与按页裁切（确定性、无落盘）
  database.py      SQLite 版次/引文/工单（WAL + 可重入写锁 + 状态机）
  sample_image.py  内置样例 PNG 的确定性生成
tests/
  test_geometry.py      几何单测（14）
  test_allocation.py     矩形集合运算单测（29，含 20 组随机压力）
  test_api.py            引文三个指定场景 + 退回/404（9）
  test_claims.py         领区生命周期/切割/并发抢领/重拆退单/重启（14）
scripts/
  claim_smoke.py          真实 HTTP 全流程 + 16/24 线程并发抢领自测
  claim_restart_check.py  重启持久化 seed/verify 两阶段
  run_live_checks.sh      起 uvicorn、跑冒烟、停服同库重启、跑重启核验
Dockerfile, docker-compose.yml, requirements.txt
```

## 实测结果

见 `测试与实测记录.md`：基线 23 个引文测试 + 新增 43 个领区/集合测试，
`pytest` 共 **66 项全绿**；另在真实 uvicorn 进程下跑通
`scripts/run_live_checks.sh`（领区冒烟 46 项断言、重启 seed/verify 共 12 项
断言全过，含 16 线程同框抢领恰一赢家、24 任务混合重叠抢领在派区域两两零像素
交集、转正重拆后旧单退回/完工与退回区域再领、杀进程同卷重启后领区与结单恢复）。
沙箱无 docker 守护进程，Docker Compose 配置已做结构校验，容器内行为与本地
uvicorn 一致（详见记录“余项”）。
