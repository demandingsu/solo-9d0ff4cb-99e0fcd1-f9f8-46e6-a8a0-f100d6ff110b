"""SQLite 持久层：拆页版次、引文与校对领区工单。

设计要点
--------
* 版次（revision）只追加不改写：每次馆员重拆都新增一行，旧版次原样保留，
  因此旧版次上发出去的页图地址永远可打开。
* 引文（citation）保存**原图坐标**（orig_box），并记录取号时的版次与页内
  框，仅作溯源；查号一律按现行版次重新映射。
* 领区工单（work_order）同样以**原图坐标** ``orig_regions`` 记录核发像素，
  并保存领单生效时的版次/页号/页内框作溯源。占用集 = 状态为
  ``active``（已领未完工）与 ``completed``（已核完）的工单区域；
  ``returned``（已退回）的区域释放、可被再次领取。
* 领区的“读占用 -> 求差 -> 写工单”在进程内写锁 + 单个 SQLite 事务内
  完成，两个并发领区请求不可能分到同一像素；写操作串行化（RLock + WAL），
  重启后数据仍在同一库文件中。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_no  INTEGER NOT NULL UNIQUE,
    rotation     INTEGER NOT NULL,
    cuts         TEXT NOT NULL,           -- JSON 数组，旋转后图上的竖切线
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS citations (
    id              TEXT PRIMARY KEY,     -- 固定引文号，如 CIT-000001
    seq             INTEGER NOT NULL UNIQUE,
    orig_box        TEXT NOT NULL,        -- JSON [x0,y0,x1,y1]，原图坐标
    revision_id     INTEGER NOT NULL,     -- 取号时的版次（溯源用）
    page_no         INTEGER NOT NULL,     -- 取号时的页号
    page_box        TEXT NOT NULL,        -- 取号时的页内像素框
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (revision_id) REFERENCES revisions (id)
);

CREATE TABLE IF NOT EXISTS work_orders (
    id                 TEXT PRIMARY KEY,  -- 工单号，如 WO-000001
    seq                INTEGER NOT NULL UNIQUE,
    status             TEXT NOT NULL,     -- active 已领 | completed 已完工 | returned 已退回
    assignee           TEXT NOT NULL DEFAULT '',
    claim_revision_id  INTEGER NOT NULL,  -- 领单生效时的现行版次 id
    claim_page_no      INTEGER NOT NULL,  -- 领单所在页号
    request_boxes      TEXT NOT NULL,     -- 提交的页内框（JSON 列表，输入并集溯源）
    page_boxes         TEXT NOT NULL,     -- 核发的互不重叠页内框（领单版次页坐标）
    orig_regions       TEXT NOT NULL,     -- 核发区域的原图坐标框列表（分派占用依据）
    claimed_area       INTEGER NOT NULL,  -- 核发像素总数
    note               TEXT NOT NULL DEFAULT '',
    close_note         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at        TEXT,
    returned_at        TEXT,
    FOREIGN KEY (claim_revision_id) REFERENCES revisions (id)
);
CREATE INDEX IF NOT EXISTS idx_work_orders_status ON work_orders (status);
"""

# 工单状态机：active 只能迁移到 completed / returned，且各一次；终态不可再变。
ORDER_ACTIVE = "active"
ORDER_COMPLETED = "completed"
ORDER_RETURNED = "returned"
ORDER_TERMINAL = (ORDER_COMPLETED, ORDER_RETURNED)


class WorkOrderNotFound(KeyError):
    """工单号不存在。"""


class WorkOrderStateError(RuntimeError):
    """工单已处于终态，不能再次完工/退回。"""

    def __init__(self, order_id: str, status: str):
        super().__init__(f"工单 {order_id} 当前状态为 {status}，每单只能完工或退回一次")
        self.order_id = order_id
        self.status = status


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # RLock：领区事务在端点持有同一把锁期间，内部 insert 方法可重入获取。
        self.write_lock = threading.RLock()
        self._write_lock = self.write_lock  # 兼容旧命名
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def claim_section(self) -> Iterator[None]:
        """领区临界区：串行化“读占用 → 算可领 → 写工单”整段。

        所有领区请求（含多线程并发）与版次写入都经此锁，保证领单生效
        瞬间的占用状态在计算与入库之间不被其他请求改变。
        """
        with self.write_lock:
            yield

    def _init_schema(self) -> None:
        with self.write_lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    # ---------------- 版次 ----------------

    def create_revision(self, rotation: int, cuts: List[int], note: str) -> Dict[str, Any]:
        with self.write_lock, self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(revision_no), 0) AS m FROM revisions").fetchone()
            next_no = row["m"] + 1
            cur = conn.execute(
                "INSERT INTO revisions (revision_no, rotation, cuts, note) VALUES (?, ?, ?, ?)",
                (next_no, rotation, json.dumps(cuts), note),
            )
            return self.get_revision(conn, cur.lastrowid)  # type: ignore[arg-type]

    @staticmethod
    def get_revision(conn: sqlite3.Connection, revision_id: int) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT * FROM revisions WHERE id = ?", (revision_id,)
        ).fetchone()
        return _revision_row_to_dict(row) if row else None

    def get_revision_by_id(self, revision_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return self.get_revision(conn, revision_id)

    def list_revisions(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM revisions ORDER BY revision_no").fetchall()
            return [_revision_row_to_dict(r) for r in rows]

    def get_latest_revision(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM revisions ORDER BY revision_no DESC LIMIT 1"
            ).fetchone()
            return _revision_row_to_dict(row) if row else None

    # ---------------- 引文 ----------------

    def create_citation(
        self,
        orig_box: List[int],
        revision_id: int,
        page_no: int,
        page_box: List[int],
    ) -> Dict[str, Any]:
        with self.write_lock, self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM citations").fetchone()
            next_seq = row["m"] + 1
            citation_id = f"CIT-{next_seq:06d}"
            conn.execute(
                """INSERT INTO citations
                   (id, seq, orig_box, revision_id, page_no, page_box)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    citation_id,
                    next_seq,
                    json.dumps(orig_box),
                    revision_id,
                    page_no,
                    json.dumps(page_box),
                ),
            )
            return self.get_citation(conn, citation_id)  # type: ignore[arg-type]

    @staticmethod
    def get_citation(conn: sqlite3.Connection, citation_id: str) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT * FROM citations WHERE id = ?", (citation_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "citation_id": row["id"],
            "orig_box": json.loads(row["orig_box"]),
            "revision_id": row["revision_id"],
            "page_no": row["page_no"],
            "page_box": json.loads(row["page_box"]),
            "created_at": row["created_at"],
        }

    def get_citation_by_id(self, citation_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return self.get_citation(conn, citation_id)

    def list_citations(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, revision_id, page_no FROM citations ORDER BY seq"
            ).fetchall()
            return [
                {
                    "citation_id": r["id"],
                    "taken_at_revision_id": r["revision_id"],
                    "taken_at_page_no": r["page_no"],
                }
                for r in rows
            ]

    # ---------------- 领区工单 ----------------

    def insert_work_order(
        self,
        *,
        status: str,
        assignee: str,
        claim_revision_id: int,
        claim_page_no: int,
        request_boxes: List[List[int]],
        page_boxes: List[List[int]],
        orig_regions: List[List[int]],
        claimed_area: int,
        note: str,
    ) -> Dict[str, Any]:
        """写入一张已生效的领区工单并返回完整行（调用方须已持有 claim_section）。

        工单号 ``WO-000001`` 起顺序发放；被退回的领区请求在调用本方法之前
        就已抛错返回，因此**不会**占用工单号、也不会入库。
        """
        with self.write_lock, self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM work_orders").fetchone()
            next_seq = row["m"] + 1
            order_id = f"WO-{next_seq:06d}"
            conn.execute(
                """INSERT INTO work_orders
                   (id, seq, status, assignee, claim_revision_id, claim_page_no,
                    request_boxes, page_boxes, orig_regions, claimed_area, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order_id,
                    next_seq,
                    status,
                    assignee or "",
                    claim_revision_id,
                    claim_page_no,
                    json.dumps(request_boxes),
                    json.dumps(page_boxes),
                    json.dumps(orig_regions),
                    claimed_area,
                    note or "",
                ),
            )
            return self.get_work_order(conn, order_id)  # type: ignore[arg-type]

    @staticmethod
    def get_work_order(conn: sqlite3.Connection, order_id: str) -> Optional[Dict[str, Any]]:
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        return _work_order_row_to_dict(row) if row else None

    def get_work_order_by_id(self, order_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return self.get_work_order(conn, order_id)

    def list_work_orders(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if status is None:
                rows = conn.execute("SELECT * FROM work_orders ORDER BY seq").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM work_orders WHERE status = ? ORDER BY seq", (status,)
                ).fetchall()
            return [_work_order_row_to_dict(r) for r in rows]

    def list_occupied_work_orders(self) -> List[Dict[str, Any]]:
        """当前占用像素的工单：active（已领未完工）+ completed（已核完）。

        returned 工单的区域已释放，不参与占用计算，因而退回后可再领。
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM work_orders WHERE status IN (?, ?) ORDER BY seq",
                (ORDER_ACTIVE, ORDER_COMPLETED),
            ).fetchall()
            return [_work_order_row_to_dict(r) for r in rows]

    def work_order_counts(self) -> Dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM work_orders GROUP BY status"
            ).fetchall()
            counts = {ORDER_ACTIVE: 0, ORDER_COMPLETED: 0, ORDER_RETURNED: 0}
            for r in rows:
                counts[r["status"]] = r["n"]
            counts["total"] = sum(counts.values())
            return counts

    def transition_work_order(
        self, order_id: str, target: str, close_note: str = ""
    ) -> Dict[str, Any]:
        """把工单从 active 迁移到 completed/returned（每单仅可一次）。

        不存在抛 ``WorkOrderNotFound``；已处于终态抛 ``WorkOrderStateError``。
        条件 UPDATE 带 ``status='active'`` 兜底，即使并发重复结单也只有一次生效。
        """
        if target not in ORDER_TERMINAL:
            raise ValueError(f"非法工单目标状态 {target}")
        timestamp_col = "completed_at" if target == ORDER_COMPLETED else "returned_at"
        with self.write_lock, self._connect() as conn:
            order = self.get_work_order(conn, order_id)
            if order is None:
                raise WorkOrderNotFound(order_id)
            if order["status"] != ORDER_ACTIVE:
                raise WorkOrderStateError(order_id, order["status"])
            cur = conn.execute(
                f"""UPDATE work_orders
                    SET status = ?, close_note = ?, {timestamp_col} = datetime('now')
                    WHERE id = ? AND status = ?""",
                (target, close_note or "", order_id, ORDER_ACTIVE),
            )
            if cur.rowcount != 1:  # 并发下被别的请求抢先结单
                fresh = self.get_work_order(conn, order_id)
                assert fresh is not None
                raise WorkOrderStateError(order_id, fresh["status"])
            return self.get_work_order(conn, order_id)  # type: ignore[return-value]


def _work_order_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "order_id": row["id"],
        "seq": row["seq"],
        "status": row["status"],
        "assignee": row["assignee"],
        "claim_revision_id": row["claim_revision_id"],
        "claim_page_no": row["claim_page_no"],
        "request_boxes": json.loads(row["request_boxes"]),
        "page_boxes": json.loads(row["page_boxes"]),
        "orig_regions": json.loads(row["orig_regions"]),
        "claimed_area": row["claimed_area"],
        "note": row["note"],
        "close_note": row["close_note"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "returned_at": row["returned_at"],
    }


def _revision_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "revision_no": row["revision_no"],
        "rotation": row["rotation"],
        "cuts": json.loads(row["cuts"]),
        "note": row["note"],
        "created_at": row["created_at"],
    }
