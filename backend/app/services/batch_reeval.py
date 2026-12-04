"""批量重估领域服务。

门槛（阈值）调整以后，尚未被客服领取的复核咨询仍挂着旧判断。运营在批量窗口中
多选未领取的复核咨询，系统按**本批次锁定的门槛快照**重新评分、计算得分差，把
仍有疑点的咨询收进「重估结果单」。

关键不变量：

1. 批次创建时冻结本轮门槛（阈值版本 + 完整快照），批次内所有条目（包括断点后
   续算的 Q8）都按同一版本出分；之后门槛切换不会改写已落库的重估分数。
2. 每条重估结果与每一张回执只追加、不覆盖，可按批次 / 咨询编号 / 回执号找回，
   结果上永远带得回所用门槛版本与旧分类。
3. 只有尚未领取的咨询可以开始重估。处理每条目前后都做领取守卫：若咨询已被
   人工复核领取，批次让渡判断权，条目记为「已被领取」，批次继续处理后续
   确有资格的条目。
4. 同一条咨询同一时间只保留一次有效的人工复核（领取中）；重复领取被拒绝，
   人工复核提交时按重估结果单核对实际在办的那一次判断。
5. 批次处理是可断点续算的：``process_next`` 每次只出一条分（Q7 出分后停住，
   Q8 仍待计算），``continue_batch`` / ``run_batch`` 是同一批的原入口，
   已出分条目保持原结果、不重复计算。

存储复用 ``store`` 指向的 workbench sqlite 库，另建四张业务表，不改动 18 个
通用模块的种子与契约。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable

from app.services.base import BaseModuleService
from app.store import store


# ---- 状态词表（与需求叙述中的状态保持一致） ---------------------------------

BATCH_PENDING = "待开始"
BATCH_RUNNING = "进行中"
BATCH_DONE = "已完成"

WINDOW_OPEN = "打开"
WINDOW_CLOSED = "已关闭"

ITEM_PENDING = "待计算"        # 尚未评分（Q8 停在此态）
ITEM_CALCULATING = "计算中"    # 在算分项（窗口重开时可能交错出现）
ITEM_SCORED = "已出分"         # 已出分且结果/回执落库（Q7 停在此态）
ITEM_CLAIMED = "已被领取"      # 开算前/写回前发现已被人工复核领取，让渡
ITEM_SKIPPED = "已跳过"        # 其他无资格情形

CLAIM_ACTIVE = "领取中"
CLAIM_DONE = "已完成"
CLAIM_WITHDRAWN = "已撤回"

RECEIPT_SCORE = "重估出分"
RECEIPT_CLAIM = "人工领取"
RECEIPT_REVIEW = "人工复核"

CLAIM_ACTIONS = {"领取复核", "领取", "认领", "领取咨询", "claim"}
NEXT_ACTIONS = {
    "处理下一条", "下一条", "处理一条", "逐条重估", "重估下一条", "计算下一条",
    "出下一条分", "处理", "process_next", "step", "next",
}
CONTINUE_ACTIONS = {
    "继续重估", "继续", "继续计算", "批量重估", "开始重估", "开始批量重估",
    "启动批量重估", "执行批量重估", "执行重估", "重估全部", "全部重估", "处理全部",
    "运行批次", "跑完", "continue", "resume", "run", "process", "process_batch",
}
CLOSE_ACTIONS = {"关闭窗口", "关闭批量窗口", "关闭", "close"}
REOPEN_ACTIONS = {"重新打开", "重新打开窗口", "打开窗口", "重开窗口", "reopen", "open"}

_CODE_PATTERNS = [
    re.compile(r"(INQU|INTE|HUMA|FEED|RELB|REEB|REER|Q)[-_]?([A-Za-z0-9]+)", re.IGNORECASE),
]


class ReevalError(Exception):
    """批量重估业务错误基类。"""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "reeval_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class ReevalNotFound(ReevalError):
    def __init__(self, message: str):
        super().__init__(message, status_code=404, code="not_found")


class ReevalConflict(ReevalError):
    def __init__(self, message: str):
        super().__init__(message, status_code=409, code="conflict")


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _to_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return round(float(value), 6)
    except (ValueError, TypeError):
        return None


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: Any, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


SELECTION_KEYS = (
    "selection", "items", "consults", "consultations", "refs", "选择", "选中项",
    "选中咨询", "咨询列表", "复核咨询", "咨询引用", "consult_ids", "consult_nos", "ids",
)
PREDICT_ID_KEYS = ("predict_ids", "prediction_ids", "预测ids", "预测id列表")
REVIEW_ID_KEYS = ("review_ids", "human_review_ids", "复核ids", "复核id列表")


def extract_selection(payload: Any) -> list[Any] | None:
    """从多种请求体 / values 约定中取出多选的复核咨询引用列表。"""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in SELECTION_KEYS:
        value = payload.get(key)
        if isinstance(value, list) and value:
            return value
    for key in PREDICT_ID_KEYS:
        value = payload.get(key)
        if isinstance(value, list) and value:
            return [{"predict_id": item} for item in value]
    for key in REVIEW_ID_KEYS:
        value = payload.get(key)
        if isinstance(value, list) and value:
            return [{"review_id": item} for item in value]
    return None


class BatchReevalService(BaseModuleService):
    """批量重估批次 / 条目 / 结果单 / 回执 / 领取仲裁。"""

    MODULE = "batch_reeval"
    ENTITY = "重估批次"
    OPERATION_TERM = "创建重估批次"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "状态", "窗口状态", "门槛版本", "运营", "创建时间", "备注说明"]
    REQUIRED_FIELDS = ["批次编号"]
    STATUS_ORDER = [BATCH_PENDING, BATCH_RUNNING, BATCH_DONE]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    def __init__(self) -> None:
        self._ensure_schema()

    # ------------------------------------------------------------------ schema

    def _connect(self) -> sqlite3.Connection:
        conn = store.connect()
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _ensure_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reeval_batch (
                    id INTEGER PRIMARY KEY,
                    batch_no TEXT UNIQUE NOT NULL,
                    status TEXT NOT NULL,
                    window_status TEXT NOT NULL DEFAULT '打开',
                    operator TEXT DEFAULT '',
                    threshold_version TEXT NOT NULL,
                    threshold_snapshot TEXT NOT NULL,
                    remark TEXT DEFAULT '',
                    total INTEGER DEFAULT 0,
                    processed_count INTEGER DEFAULT 0,
                    doubtful_count INTEGER DEFAULT 0,
                    claimed_count INTEGER DEFAULT 0,
                    skipped_count INTEGER DEFAULT 0,
                    created_at TEXT,
                    updated_at TEXT,
                    closed_at TEXT,
                    reopened_at TEXT,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS reeval_item (
                    id INTEGER PRIMARY KEY,
                    batch_id INTEGER NOT NULL,
                    seq INTEGER NOT NULL,
                    consult_no TEXT,
                    consult_key TEXT NOT NULL,
                    keys_json TEXT NOT NULL,
                    predict_id INTEGER,
                    review_id INTEGER,
                    inquiry_id INTEGER,
                    original_text TEXT,
                    old_category TEXT,
                    old_score REAL,
                    old_threshold_version TEXT,
                    old_threshold_snapshot TEXT,
                    status TEXT NOT NULL,
                    new_category TEXT,
                    new_judgment TEXT,
                    new_score REAL,
                    score_delta REAL,
                    best_label TEXT,
                    runner_up TEXT,
                    runner_up_score REAL,
                    min_confidence REAL,
                    margin REAL,
                    score_margin_gap REAL,
                    certain INTEGER DEFAULT 0,
                    still_doubtful INTEGER DEFAULT 0,
                    sheet_included INTEGER DEFAULT 0,
                    result_id INTEGER,
                    result_no TEXT,
                    receipt_no TEXT,
                    claim_review_id INTEGER,
                    claim_agent TEXT,
                    conflict_message TEXT,
                    attempts INTEGER DEFAULT 0,
                    created_at TEXT,
                    started_at TEXT,
                    scored_at TEXT,
                    updated_at TEXT,
                    UNIQUE(batch_id, seq)
                );
                CREATE TABLE IF NOT EXISTS reeval_result (
                    id INTEGER PRIMARY KEY,
                    result_no TEXT UNIQUE NOT NULL,
                    batch_id INTEGER NOT NULL,
                    batch_no TEXT,
                    item_id INTEGER NOT NULL,
                    seq INTEGER,
                    consult_no TEXT,
                    consult_key TEXT,
                    keys_json TEXT,
                    original_text TEXT,
                    old_category TEXT,
                    old_score REAL,
                    new_category TEXT,
                    new_judgment TEXT,
                    new_score REAL,
                    score_delta REAL,
                    best_label TEXT,
                    runner_up TEXT,
                    runner_up_score REAL,
                    threshold_version TEXT NOT NULL,
                    threshold_snapshot TEXT NOT NULL,
                    min_confidence REAL,
                    margin REAL,
                    score_margin_gap REAL,
                    certain INTEGER DEFAULT 0,
                    still_doubtful INTEGER DEFAULT 0,
                    sheet_included INTEGER DEFAULT 0,
                    receipt_no TEXT,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS reeval_receipt (
                    id INTEGER PRIMARY KEY,
                    receipt_no TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL,
                    batch_id INTEGER,
                    batch_no TEXT,
                    item_id INTEGER,
                    result_id INTEGER,
                    review_id INTEGER,
                    consult_no TEXT,
                    consult_key TEXT,
                    agent TEXT,
                    payload TEXT NOT NULL,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS review_claim (
                    id INTEGER PRIMARY KEY,
                    consult_key TEXT NOT NULL,
                    keys_json TEXT NOT NULL,
                    consult_no TEXT,
                    review_id INTEGER,
                    predict_id INTEGER,
                    batch_id INTEGER,
                    agent TEXT NOT NULL,
                    status TEXT NOT NULL,
                    receipt_no TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_reeval_item_batch ON reeval_item(batch_id, seq);
                CREATE INDEX IF NOT EXISTS idx_reeval_result_batch ON reeval_result(batch_id);
                CREATE INDEX IF NOT EXISTS idx_reeval_receipt_consult ON reeval_receipt(consult_no);
                CREATE INDEX IF NOT EXISTS idx_review_claim_status ON review_claim(status);
                """
            )
            conn.commit()

    @contextmanager
    def _tx(self):
        """BEGIN IMMEDIATE 写事务，串行化领取/出分的竞争判定。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------- thresholds

    def snapshot_thresholds(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """读取当前已确认门槛并冻结成批次快照；可被显式 overrides 覆盖（测试/演练）。"""
        effective: dict[str, float] = {
            "min_confidence": 0.15,
            "confidence_margin": 0.05,
        }
        sources: list[dict[str, Any]] = []
        for row in store.rows("threshold"):
            if row.get("status") != "已确认":
                continue
            name = row.get("参数名称")
            if name in effective:
                try:
                    effective[name] = float(row.get("当前阈值", effective[name]))
                except (ValueError, TypeError):
                    pass
                sources.append(
                    {
                        "id": row.get("id"),
                        "登记编号": row.get("登记编号"),
                        "参数名称": name,
                        "当前阈值": row.get("当前阈值"),
                        "生效时间": row.get("生效时间"),
                    }
                )
        if overrides:
            for key, value in overrides.items():
                if key in effective and value is not None:
                    effective[key] = float(value)
        digest = hashlib.sha1(_json_dumps(effective).encode("utf-8")).hexdigest()[:12]
        version = f"TV-{digest}"
        label = "；".join(
            f"{s['参数名称']}={s['当前阈值']}（{s['登记编号'] or 'THRE-%s' % s['id']}）"
            for s in sources
        ) or "内置默认门槛（min_confidence=0.15, confidence_margin=0.05）"
        return {
            "version": version,
            "label": label,
            "values": effective,
            "sources": sources,
            "snapshot": {
                "threshold_version": version,
                "label": label,
                "values": effective,
                "sources": sources,
                "frozen_at": now_str(),
            },
        }

    # -------------------------------------------------------- reference resolve

    @staticmethod
    def _extract_codes(text: Any) -> list[str]:
        if not text:
            return []
        found: list[str] = []
        for pattern in _CODE_PATTERNS:
            for match in pattern.finditer(str(text)):
                found.append(match.group(0).upper().replace(" ", ""))
        return found

    def _find_module_row(self, module: str, *, row_id: Any = None, code: str | None = None,
                         text: str | None = None) -> dict[str, Any] | None:
        rows = store.rows(module)
        if row_id is not None:
            try:
                rid = int(row_id)
            except (ValueError, TypeError):
                rid = None
            if rid is not None:
                for row in rows:
                    if int(row.get("id", 0)) == rid:
                        return row
        if code:
            for row in rows:
                for field in ("登记编号", "咨询编号", "用户编号", "关联咨询", "批次编号"):
                    if str(row.get(field, "")).strip() == code:
                        return row
        if text:
            for row in rows:
                for field in ("原始咨询", "咨询内容", "参考咨询", "原始文本"):
                    if str(row.get(field, "")).strip() == text.strip():
                        return row
        return None

    def _link_review(self, review: dict[str, Any] | None) -> tuple[dict | None, dict | None]:
        """把一条人工复核记录链到预测/咨询记录。"""
        if not review:
            return None, None
        predict = None
        inquiry = None
        # 显式字段
        for field in ("predict_id", "预测id", "关联预测id"):
            if review.get(field):
                predict = self._find_module_row("intent_predict", row_id=review[field])
                if predict:
                    break
        for field in ("inquiry_id", "咨询id", "关联咨询id"):
            if review.get(field):
                inquiry = self._find_module_row("inquiry", row_id=review[field])
                if inquiry:
                    break
        # 编号 / 文本线索
        codes = self._extract_codes(
            " ".join(str(review.get(k, "")) for k in ("登记编号", "备注说明", "修正原因", "关联咨询", "咨询编号"))
        )
        for code in codes:
            if not predict and code.startswith("INTE"):
                predict = self._find_module_row("intent_predict", code=code)
            if not inquiry and code.startswith("INQU"):
                inquiry = self._find_module_row("inquiry", code=code)
            if not predict and code.startswith("Q"):
                predict = self._find_module_row("intent_predict", code=code)
                inquiry = inquiry or self._find_module_row("inquiry", code=code)
        # 分类值匹配（同旧分类且唯一）
        if not predict and review.get("原预测分类"):
            candidates = [
                row for row in store.rows("intent_predict")
                if str(row.get("预测分类", "")).strip() == str(review["原预测分类"]).strip()
            ]
            if len(candidates) == 1:
                predict = candidates[0]
        # 经咨询内容反查预测
        if not predict and inquiry and inquiry.get("咨询内容"):
            text = str(inquiry["咨询内容"]).strip()
            predict = self._find_module_row("intent_predict", text=text)
        if not inquiry and predict and predict.get("备注说明"):
            for code in self._extract_codes(predict.get("备注说明")):
                if code.startswith("INQU"):
                    inquiry = self._find_module_row("inquiry", code=code)
                    break
        return predict, inquiry

    def _keys_for(self, *, predict: dict | None = None, review: dict | None = None,
                  inquiry: dict | None = None, code: str | None = None,
                  text: str | None = None, explicit_key: str | None = None) -> list[str]:
        keys: set[str] = set()
        if explicit_key:
            keys.add(str(explicit_key))
        if predict and predict.get("id") is not None:
            keys.add(f"predict:{predict['id']}")
            for field in ("登记编号", "咨询编号"):
                if predict.get(field):
                    keys.add(f"code:{str(predict[field]).strip()}")
        if review and review.get("id") is not None:
            keys.add(f"review:{review['id']}")
            if review.get("登记编号"):
                keys.add(f"code:{str(review['登记编号']).strip()}")
            if review.get("咨询编号"):
                keys.add(f"code:{str(review['咨询编号']).strip()}")
        if inquiry and inquiry.get("id") is not None:
            keys.add(f"inquiry:{inquiry['id']}")
            for field in ("登记编号", "用户编号"):
                if inquiry.get(field):
                    keys.add(f"code:{str(inquiry[field]).strip()}")
        if code:
            keys.add(f"code:{code}")
        if text:
            keys.add(f"text:{hashlib.sha1(text.strip().encode('utf-8')).hexdigest()[:16]}")
        return sorted(keys)

    def resolve_ref(self, ref: Any, seq: int = 0) -> dict[str, Any]:
        """把运营选择的一个引用（预测 id / 复核 id / 编号 / 文本 / dict）解析成咨询快照。"""
        spec: dict[str, Any] = {"raw": ref}
        if isinstance(ref, dict):
            for key, value in ref.items():
                if value is not None:
                    spec[key] = value
        elif isinstance(ref, int):
            spec["id"] = ref
        elif isinstance(ref, str):
            stripped = ref.strip()
            if stripped.isdigit():
                spec["id"] = int(stripped)
            else:
                spec.setdefault("code", stripped)
                spec.setdefault("text", stripped)

        predict = review = inquiry = None
        explicit_key = spec.get("consult_key") or spec.get("key")

        predict_id = spec.get("predict_id") or spec.get("predict") or spec.get("intent_predict_id") or spec.get("预测id")
        review_id = spec.get("review_id") or spec.get("review") or spec.get("human_review_id") or spec.get("复核id")
        inquiry_id = spec.get("inquiry_id") or spec.get("inquiry") or spec.get("咨询id")
        code = spec.get("consult_no") or spec.get("咨询编号") or spec.get("code") or spec.get("登记编号")
        text = spec.get("text") or spec.get("咨询内容") or spec.get("原始咨询")

        kind = str(spec.get("kind") or spec.get("type") or "").lower()

        if predict_id is not None:
            predict = self._find_module_row("intent_predict", row_id=predict_id)
        if review_id is not None:
            review = self._find_module_row("human_review", row_id=review_id)
        if inquiry_id is not None:
            inquiry = self._find_module_row("inquiry", row_id=inquiry_id)

        if spec.get("id") is not None and not (predict or review or inquiry):
            rid = spec["id"]
            if kind in ("predict", "intent_predict", "预测"):
                predict = self._find_module_row("intent_predict", row_id=rid)
            elif kind in ("review", "human_review", "复核"):
                review = self._find_module_row("human_review", row_id=rid)
            elif kind in ("inquiry", "咨询"):
                inquiry = self._find_module_row("inquiry", row_id=rid)
            else:
                predict = self._find_module_row("intent_predict", row_id=rid)
                review = self._find_module_row("human_review", row_id=rid)
                inquiry = self._find_module_row("inquiry", row_id=rid)

        if code and not (predict or review or inquiry):
            predict = self._find_module_row("intent_predict", code=str(code))
            review = self._find_module_row("human_review", code=str(code))
            inquiry = self._find_module_row("inquiry", code=str(code))
        if text and not (predict or inquiry):
            predict = self._find_module_row("intent_predict", text=str(text))
            inquiry = self._find_module_row("inquiry", text=str(text))

        # 交叉链接补齐
        if review and not predict:
            linked_predict, linked_inquiry = self._link_review(review)
            predict = predict or linked_predict
            inquiry = inquiry or linked_inquiry
        if predict and not review:
            for row in store.rows("human_review"):
                linked_predict, _ = self._link_review(row)
                if linked_predict and int(linked_predict.get("id", -1)) == int(predict.get("id", -2)):
                    review = row
                    break
        if predict and not inquiry:
            _, linked_inquiry = self._link_review(review or {}) if review else (None, None)
            if not linked_inquiry and predict.get("备注说明"):
                for c in self._extract_codes(predict.get("备注说明")):
                    if c.startswith("INQU"):
                        inquiry = self._find_module_row("inquiry", code=c)
                        break
        if inquiry and not predict and inquiry.get("咨询内容"):
            predict = self._find_module_row("intent_predict", text=str(inquiry["咨询内容"]))

        resolved_text = (
            text
            or (predict or {}).get("原始咨询")
            or (inquiry or {}).get("咨询内容")
            or (review or {}).get("原始咨询")
            or None
        )
        old_category = (
            (predict or {}).get("预测分类")
            or (review or {}).get("原预测分类")
            or spec.get("old_category")
            or spec.get("旧分类")
        )
        old_score = _to_float((predict or {}).get("置信度分数"))
        if old_score is None:
            old_score = _to_float(spec.get("old_score") or spec.get("旧分数"))
        consult_no = (
            spec.get("consult_no") or spec.get("咨询编号")
            or (predict or {}).get("登记编号")
            or (review or {}).get("登记编号")
            or (inquiry or {}).get("登记编号")
            or code
            or f"ITEM-{seq:02d}"
        )
        keys = self._keys_for(
            predict=predict, review=review, inquiry=inquiry,
            code=str(consult_no) if consult_no else None,
            text=str(resolved_text) if resolved_text else None,
            explicit_key=explicit_key,
        )
        return {
            "seq": seq,
            "consult_no": str(consult_no),
            "keys": keys,
            "primary_key": explicit_key or (f"predict:{predict['id']}" if predict else (
                f"review:{review['id']}" if review else keys[0] if keys else f"ref:{seq}")),
            "predict": predict,
            "review": review,
            "inquiry": inquiry,
            "text": str(resolved_text).strip() if resolved_text else "",
            "old_category": old_category,
            "old_score": old_score,
            "ref": ref,
        }

    # ------------------------------------------------------------- claim guard

    def _active_claims(self, keys: Iterable[str] | None = None) -> list[sqlite3.Row]:
        key_set = set(keys or [])
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM review_claim WHERE status=?", (CLAIM_ACTIVE,)
            ).fetchall()
            result = []
            for row in rows:
                claim_keys = set(_json_loads(row["keys_json"], []) or [])
                claim_keys.add(row["consult_key"])
                if not key_set or claim_keys & key_set:
                    result.append(row)
            return result

    def active_claim_for(self, keys: Iterable[str]) -> dict[str, Any] | None:
        rows = self._active_claims(keys)
        return self._claim_view(rows[0]) if rows else None

    def is_claimed(self, keys: Iterable[str]) -> bool:
        return bool(self._active_claims(keys))

    def register_claim(
        self,
        *,
        keys: list[str],
        consult_no: str | None = None,
        review_id: int | None = None,
        predict_id: int | None = None,
        batch_id: int | None = None,
        agent: str = "客服",
    ) -> dict[str, Any]:
        """登记一次有效人工领取；同一咨询已有领取中复核时拒绝（幂等返回同一笔）。"""
        agent = agent or "客服"
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM review_claim WHERE status=? ORDER BY id DESC", (CLAIM_ACTIVE,)
            ).fetchall()
            key_set = set(keys)
            for row in existing:
                claim_keys = set(_json_loads(row["keys_json"], []) or [])
                claim_keys.add(row["consult_key"])
                if claim_keys & key_set:
                    if review_id and row["review_id"] == review_id and row["agent"] == agent:
                        return self._claim_and_receipt_view(conn, row, duplicate=True)
                    raise ReevalConflict(
                        f"咨询「{consult_no or keys[0] if keys else ''}」已有一次有效的人工复核在办"
                        f"（复核记录 #{row['review_id'] or '-'}，领取人：{row['agent']}），"
                        "同一咨询只保留一次有效人工复核"
                    )
            now = now_str()
            cursor = conn.execute(
                """INSERT INTO review_claim
                   (consult_key, keys_json, consult_no, review_id, predict_id, batch_id,
                    agent, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (keys[0] if keys else f"consult:{consult_no or 'unknown'}",
                 _json_dumps(keys), consult_no, review_id, predict_id, batch_id,
                 agent, CLAIM_ACTIVE, now, now),
            )
            claim_id = cursor.lastrowid
            receipt_no = f"RCPT-CLAIM-{claim_id:04d}"
            conn.execute("UPDATE review_claim SET receipt_no=? WHERE id=?", (receipt_no, claim_id))
            payload = {
                "类型": RECEIPT_CLAIM,
                "咨询编号": consult_no,
                "复核记录id": review_id,
                "预测记录id": predict_id,
                "批次id": batch_id,
                "领取人": agent,
                "领取时间": now,
                "领取键": keys,
            }
            conn.execute(
                """INSERT INTO reeval_receipt
                   (receipt_no, kind, batch_id, review_id, consult_no, consult_key, agent,
                    payload, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (receipt_no, RECEIPT_CLAIM, batch_id, review_id, consult_no,
                 keys[0] if keys else None, agent, _json_dumps(payload), now),
            )
            row = conn.execute("SELECT * FROM review_claim WHERE id=?", (claim_id,)).fetchone()
            return self._claim_and_receipt_view(conn, row, duplicate=False)

    def complete_claim(
        self,
        *,
        review_id: int | None = None,
        keys: list[str] | None = None,
        crosscheck: dict[str, Any] | None = None,
        agent: str | None = None,
    ) -> dict[str, Any] | None:
        """人工复核提交后把领取闭环，并按重估结果单留一份核对回执。"""
        with self._tx() as conn:
            row = None
            if review_id is not None:
                row = conn.execute(
                    "SELECT * FROM review_claim WHERE review_id=? AND status=? ORDER BY id DESC LIMIT 1",
                    (review_id, CLAIM_ACTIVE),
                ).fetchone()
            if row is None and keys:
                for candidate in conn.execute(
                    "SELECT * FROM review_claim WHERE status=? ORDER BY id DESC", (CLAIM_ACTIVE,)
                ).fetchall():
                    claim_keys = set(_json_loads(candidate["keys_json"], []) or [])
                    claim_keys.add(candidate["consult_key"])
                    if claim_keys & set(keys):
                        row = candidate
                        break
            if row is None:
                return None
            now = now_str()
            conn.execute(
                "UPDATE review_claim SET status=?, finished_at=?, updated_at=? WHERE id=?",
                (CLAIM_DONE, now, now, row["id"]),
            )
            receipt_no = f"RCPT-REVIEW-{row['id']:04d}"
            payload = {
                "类型": RECEIPT_REVIEW,
                "咨询编号": row["consult_no"],
                "复核记录id": row["review_id"],
                "领取人": agent or row["agent"],
                "提交时间": now,
                "重估结果单核对": crosscheck or {},
            }
            conn.execute(
                """INSERT OR IGNORE INTO reeval_receipt
                   (receipt_no, kind, review_id, consult_no, consult_key, agent, payload, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (receipt_no, RECEIPT_REVIEW, row["review_id"], row["consult_no"],
                 row["consult_key"], agent or row["agent"], _json_dumps(payload), now),
            )
            # 交错场景：领取后才出分/已出分的条目，回写领取人信息（不改分、不改状态）
            conn.execute(
                """UPDATE reeval_item SET claim_review_id=?, claim_agent=?, updated_at=?
                   WHERE (consult_key=? OR keys_json LIKE ?) AND claim_review_id IS NULL""",
                (row["review_id"], agent or row["agent"], now,
                 row["consult_key"], f"%{row['consult_key']}%"),
            )
            return {"claim_id": row["id"], "receipt_no": receipt_no, "status": CLAIM_DONE}

    def _claim_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "consult_key": row["consult_key"],
            "keys": _json_loads(row["keys_json"], []),
            "consult_no": row["consult_no"],
            "review_id": row["review_id"],
            "predict_id": row["predict_id"],
            "batch_id": row["batch_id"],
            "agent": row["agent"],
            "status": row["status"],
            "receipt_no": row["receipt_no"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }

    def _claim_and_receipt_view(self, conn: sqlite3.Connection, row: sqlite3.Row,
                                *, duplicate: bool) -> dict[str, Any]:
        claim = self._claim_view(row)
        receipt_row = conn.execute(
            "SELECT * FROM reeval_receipt WHERE receipt_no=?", (row["receipt_no"],)
        ).fetchone()
        receipt = self._receipt_view(receipt_row) if receipt_row else None
        claim["duplicate"] = duplicate
        claim["receipt"] = receipt
        return claim

    def list_active_claims(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM review_claim WHERE status=? ORDER BY id", (CLAIM_ACTIVE,)
            ).fetchall()
            return [self._claim_view(r) for r in rows]

    # --------------------------------------------------------------- candidates

    def list_selectable(self) -> list[dict[str, Any]]:
        """列出运营可多选的「未领取复核咨询」：人工复核队列 + 低置信度预测。"""
        candidates: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        def add(ref: dict[str, Any], source: str) -> None:
            claim = self.active_claim_for(ref["keys"])
            if claim:
                return  # 已领取，不可选
            key = ref["primary_key"]
            if key in seen_keys:
                return
            seen_keys.add(key)
            candidates.append({
                "选择引用": self._selection_ref(ref),
                "selection_ref": self._selection_ref(ref),
                "咨询编号": ref["consult_no"],
                "consult_no": ref["consult_no"],
                "原始咨询": ref["text"],
                "text": ref["text"],
                "旧分类": ref["old_category"],
                "old_category": ref["old_category"],
                "旧分数": ref["old_score"],
                "old_score": ref["old_score"],
                "来源": source,
                "predict_id": (ref["predict"] or {}).get("id"),
                "review_id": (ref["review"] or {}).get("id"),
                "inquiry_id": (ref["inquiry"] or {}).get("id"),
                "已领取": False,
                "claimed": False,
                "keys": ref["keys"],
            })

        for review in store.rows("human_review"):
            if review.get("status") in ("已撤回", "已确认"):
                # 已提交确认的复核不再是待领取队列；草稿/待确认仍可领取
                if review.get("status") == "已确认" and review.get("人工判定"):
                    continue
            ref = self.resolve_ref({"review_id": review.get("id")}, 0)
            add(ref, "人工复核")

        for predict in store.rows("intent_predict"):
            category = str(predict.get("预测分类", ""))
            if "低置信度" not in category and predict.get("status") == "已确认":
                continue
            ref = self.resolve_ref({"predict_id": predict.get("id")}, 0)
            add(ref, "意图预测")
        return candidates

    @staticmethod
    def _selection_ref(ref: dict[str, Any]) -> Any:
        """生成可直接传回 create_batch 的引用（优先用稳定 id）。"""
        if ref.get("predict"):
            return {"predict_id": ref["predict"]["id"], "consult_no": ref["consult_no"]}
        if ref.get("review"):
            return {"review_id": ref["review"]["id"], "consult_no": ref["consult_no"]}
        return {"consult_no": ref["consult_no"], "text": ref.get("text")}

    # ---------------------------------------------------------------- batches

    def create_batch(
        self,
        selection: list[Any],
        *,
        operator: str = "运营",
        remark: str = "",
        thresholds: dict[str, Any] | None = None,
        batch_no: str | None = None,
    ) -> dict[str, Any]:
        """创建重估批次并冻结门槛快照；selection 为多选的未领取复核咨询引用列表。"""
        if not selection:
            raise ReevalError("请至少选择一条未领取的复核咨询", status_code=422, code="empty_selection")
        refs = [self.resolve_ref(item, index + 1) for index, item in enumerate(selection)]

        # 建批资格校验：所选咨询必须全部处于未领取状态
        claimed = []
        for ref in refs:
            claim = self.active_claim_for(ref["keys"])
            if claim:
                claimed.append(f"{ref['consult_no']}（{claim['agent']} 已领取）")
        if claimed:
            raise ReevalConflict("以下咨询已被人工复核领取，不能加入重估批次：" + "、".join(claimed))

        snap = self.snapshot_thresholds(thresholds)
        now = now_str()
        with self._tx() as conn:
            cursor = conn.execute(
                """INSERT INTO reeval_batch
                   (batch_no, status, window_status, operator, threshold_version,
                    threshold_snapshot, remark, total, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (batch_no or f"REEB-PENDING-{datetime.now(timezone.utc).strftime('%H%M%S%f')}",
                 BATCH_PENDING, WINDOW_OPEN, operator or "运营", snap["version"],
                 _json_dumps(snap["snapshot"]), remark or "", len(refs), now, now),
            )
            batch_id = cursor.lastrowid
            real_no = batch_no or f"REEB-{batch_id:04d}"
            conn.execute("UPDATE reeval_batch SET batch_no=? WHERE id=?", (real_no, batch_id))

            for ref in refs:
                old_snapshot = None
                old_version = None
                if ref.get("predict"):
                    old_version = ref["predict"].get("生效版本") or None
                conn.execute(
                    """INSERT INTO reeval_item
                       (batch_id, seq, consult_no, consult_key, keys_json,
                        predict_id, review_id, inquiry_id, original_text,
                        old_category, old_score, old_threshold_version, old_threshold_snapshot,
                        status, attempts, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (batch_id, ref["seq"], ref["consult_no"], ref["primary_key"],
                     _json_dumps(ref["keys"]),
                     (ref["predict"] or {}).get("id"),
                     (ref["review"] or {}).get("id"),
                     (ref["inquiry"] or {}).get("id"),
                     ref["text"], ref["old_category"], ref["old_score"],
                     old_version, _json_dumps(old_snapshot) if old_snapshot else None,
                     ITEM_PENDING, 0, now, now),
                )
        return self.get_batch(batch_id)

    # 兼容不同命名习惯的入口
    def create_reeval_batch(self, selection: list[Any], **kwargs: Any) -> dict[str, Any]:
        return self.create_batch(selection, **kwargs)

    def new_batch(self, selection: list[Any], **kwargs: Any) -> dict[str, Any]:
        return self.create_batch(selection, **kwargs)

    def start_batch(self, selection: list[Any], **kwargs: Any) -> dict[str, Any]:
        return self.create_batch(selection, **kwargs)

    def list_batches(self, *, page: int = 1, size: int = 50, status: str | None = None) -> tuple[list[dict[str, Any]], int]:
        with closing(self._connect()) as conn:
            if status:
                total = conn.execute(
                    "SELECT COUNT(*) c FROM reeval_batch WHERE status=?", (status,)
                ).fetchone()["c"]
                rows = conn.execute(
                    "SELECT * FROM reeval_batch WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?",
                    (status, size, (page - 1) * size),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) c FROM reeval_batch").fetchone()["c"]
                rows = conn.execute(
                    "SELECT * FROM reeval_batch ORDER BY id DESC LIMIT ? OFFSET ?",
                    (size, (page - 1) * size),
                ).fetchall()
            return [self._batch_view(r, with_items=False) for r in rows], total

    def get_batch(self, batch_id: int) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"重估批次 {batch_id} 不存在")
            return self._batch_view(row, with_items=True, conn=conn)

    def _batch_view(self, row: sqlite3.Row, *, with_items: bool,
                    conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own_conn = conn is None
        if own_conn:
            conn = self._connect()
        try:
            snap = _json_loads(row["threshold_snapshot"], {}) or {}
            view: dict[str, Any] = {
                "id": row["id"],
                "批次编号": row["batch_no"],
                "batch_no": row["batch_no"],
                "状态": row["status"],
                "status": row["status"],
                "窗口状态": row["window_status"],
                "window_status": row["window_status"],
                "运营": row["operator"],
                "operator": row["operator"],
                "门槛版本": row["threshold_version"],
                "threshold_version": row["threshold_version"],
                "门槛快照": snap,
                "threshold_snapshot": snap,
                "门槛说明": snap.get("label", ""),
                "备注说明": row["remark"] or "",
                "remark": row["remark"] or "",
                "总数": row["total"],
                "total": row["total"],
                "已出分": row["processed_count"],
                "processed_count": row["processed_count"],
                "疑点条数": row["doubtful_count"],
                "doubtful_count": row["doubtful_count"],
                "已领取": row["claimed_count"],
                "claimed_count": row["claimed_count"],
                "已跳过": row["skipped_count"],
                "skipped_count": row["skipped_count"],
                "创建时间": row["created_at"],
                "created_at": row["created_at"],
                "更新时间": row["updated_at"],
                "updated_at": row["updated_at"],
                "关闭时间": row["closed_at"],
                "closed_at": row["closed_at"],
                "重开时间": row["reopened_at"],
                "reopened_at": row["reopened_at"],
                "完成时间": row["finished_at"],
                "finished_at": row["finished_at"],
            }
            if with_items:
                items = conn.execute(
                    "SELECT * FROM reeval_item WHERE batch_id=? ORDER BY seq", (row["id"],)
                ).fetchall()
                view["items"] = [self._item_view(i) for i in items]
                view["条目"] = view["items"]
                results = conn.execute(
                    "SELECT * FROM reeval_result WHERE batch_id=? ORDER BY seq", (row["id"],)
                ).fetchall()
                view["results"] = [self._result_view(r) for r in results]
                view["重估结果单"] = [
                    self._result_view(r) for r in results if r["sheet_included"]
                ]
            return view
        finally:
            if own_conn:
                conn.close()

    def _item_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "batch_id": row["batch_id"],
            "seq": row["seq"],
            "序号": row["seq"],
            "咨询编号": row["consult_no"],
            "consult_no": row["consult_no"],
            "consult_key": row["consult_key"],
            "keys": _json_loads(row["keys_json"], []),
            "predict_id": row["predict_id"],
            "review_id": row["review_id"],
            "inquiry_id": row["inquiry_id"],
            "原始咨询": row["original_text"],
            "text": row["original_text"],
            "旧分类": row["old_category"],
            "old_category": row["old_category"],
            "旧分数": row["old_score"],
            "old_score": row["old_score"],
            "旧门槛版本": row["old_threshold_version"],
            "状态": row["status"],
            "item_status": row["status"],
            "新分类": row["new_category"],
            "new_category": row["new_category"],
            "新判定": row["new_judgment"],
            "new_judgment": row["new_judgment"],
            "新分数": row["new_score"],
            "new_score": row["new_score"],
            "得分差": row["score_delta"],
            "score_delta": row["score_delta"],
            "最佳分类": row["best_label"],
            "best_label": row["best_label"],
            "备选分类": row["runner_up"],
            "备选分数": row["runner_up_score"],
            "min_confidence": row["min_confidence"],
            "confidence_margin": row["margin"],
            "分数余量差": row["score_margin_gap"],
            "是否确定": bool(row["certain"]),
            "certain": bool(row["certain"]),
            "仍有疑点": bool(row["still_doubtful"]),
            "still_doubtful": bool(row["still_doubtful"]),
            "列入结果单": bool(row["sheet_included"]),
            "sheet_included": bool(row["sheet_included"]),
            "结果id": row["result_id"],
            "result_id": row["result_id"],
            "结果单号": row["result_no"],
            "result_no": row["result_no"],
            "回执编号": row["receipt_no"],
            "receipt_no": row["receipt_no"],
            "领取复核id": row["claim_review_id"],
            "claim_review_id": row["claim_review_id"],
            "领取人": row["claim_agent"],
            "claim_agent": row["claim_agent"],
            "冲突说明": row["conflict_message"],
            "conflict_message": row["conflict_message"],
            "attempts": row["attempts"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "scored_at": row["scored_at"],
            "updated_at": row["updated_at"],
        }

    def _result_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "重估结果单号": row["result_no"],
            "result_no": row["result_no"],
            "batch_id": row["batch_id"],
            "批次编号": row["batch_no"],
            "batch_no": row["batch_no"],
            "item_id": row["item_id"],
            "seq": row["seq"],
            "咨询编号": row["consult_no"],
            "consult_no": row["consult_no"],
            "consult_key": row["consult_key"],
            "keys": _json_loads(row["keys_json"], []),
            "原始咨询": row["original_text"],
            "text": row["original_text"],
            "旧分类": row["old_category"],
            "old_category": row["old_category"],
            "旧分数": row["old_score"],
            "old_score": row["old_score"],
            "新分类": row["new_category"],
            "new_category": row["new_category"],
            "新判定": row["new_judgment"],
            "new_judgment": row["new_judgment"],
            "新分数": row["new_score"],
            "new_score": row["new_score"],
            "得分差": row["score_delta"],
            "score_delta": row["score_delta"],
            "最佳分类": row["best_label"],
            "备选分类": row["runner_up"],
            "备选分数": row["runner_up_score"],
            "门槛版本": row["threshold_version"],
            "threshold_version": row["threshold_version"],
            "门槛快照": _json_loads(row["threshold_snapshot"], {}),
            "threshold_snapshot": _json_loads(row["threshold_snapshot"], {}),
            "所用门槛": _json_loads(row["threshold_snapshot"], {}).get("label", ""),
            "min_confidence": row["min_confidence"],
            "confidence_margin": row["margin"],
            "分数余量差": row["score_margin_gap"],
            "是否确定": bool(row["certain"]),
            "certain": bool(row["certain"]),
            "仍有疑点": bool(row["still_doubtful"]),
            "still_doubtful": bool(row["still_doubtful"]),
            "收在重估结果单": bool(row["sheet_included"]),
            "sheet_included": bool(row["sheet_included"]),
            "回执编号": row["receipt_no"],
            "receipt_no": row["receipt_no"],
            "创建时间": row["created_at"],
            "created_at": row["created_at"],
        }

    def _receipt_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "回执编号": row["receipt_no"],
            "receipt_no": row["receipt_no"],
            "类型": row["kind"],
            "kind": row["kind"],
            "batch_id": row["batch_id"],
            "批次编号": row["batch_no"],
            "item_id": row["item_id"],
            "result_id": row["result_id"],
            "review_id": row["review_id"],
            "咨询编号": row["consult_no"],
            "consult_no": row["consult_no"],
            "consult_key": row["consult_key"],
            "操作人": row["agent"],
            "agent": row["agent"],
            "回执内容": _json_loads(row["payload"], {}),
            "payload": _json_loads(row["payload"], {}),
            "创建时间": row["created_at"],
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------- processing

    def _next_item_row(self, conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
        return conn.execute(
            """SELECT * FROM reeval_item
               WHERE batch_id=? AND status IN (?, ?)
               ORDER BY seq ASC LIMIT 1""",
            (batch_id, ITEM_PENDING, ITEM_CALCULATING),
        ).fetchone()

    def process_next(self, batch_id: int, *, agent: str = "系统重估") -> dict[str, Any]:
        """处理批次中顺序最靠前的未完成条目；每次只出一条分（支持 Q7/Q8 断点）。"""
        with closing(self._connect()) as conn:
            batch = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            if batch is None:
                raise ReevalNotFound(f"重估批次 {batch_id} 不存在")
            item = self._next_item_row(conn, batch_id)
            if item is None:
                view = self._batch_view(batch, with_items=True, conn=conn)
                return {"processed": False, "ok": True,
                        "message": "批次没有待计算条目，重估已全部处理完", "batch": view}
            item_id = item["id"]

        return self.process_item(batch_id, item_id=item_id, agent=agent)

    # 别名
    def step(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.process_next(batch_id, **kwargs)

    def next_item(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.process_next(batch_id, **kwargs)

    def process_one(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.process_next(batch_id, **kwargs)

    def process_item(
        self,
        batch_id: int,
        *,
        item_id: int | None = None,
        seq: int | None = None,
        agent: str = "系统重估",
    ) -> dict[str, Any]:
        """计算并落库单条重估；领取守卫与结果/回执写入在事务内完成。"""
        # 1) 定位条目并占用为「计算中」，同时做开算前领取守卫
        with self._tx() as conn:
            batch = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            if batch is None:
                raise ReevalNotFound(f"重估批次 {batch_id} 不存在")
            if item_id is not None:
                item = conn.execute(
                    "SELECT * FROM reeval_item WHERE id=? AND batch_id=?", (item_id, batch_id)
                ).fetchone()
            elif seq is not None:
                item = conn.execute(
                    "SELECT * FROM reeval_item WHERE batch_id=? AND seq=?", (batch_id, seq)
                ).fetchone()
            else:
                item = self._next_item_row(conn, batch_id)
            if item is None:
                raise ReevalNotFound(f"批次 {batch_id} 下未找到指定条目")

            if item["status"] == ITEM_SCORED and item["result_id"]:
                # 已出分条目保持旧结果，不重复计算、不换版本
                result_row = conn.execute(
                    "SELECT * FROM reeval_result WHERE id=?", (item["result_id"],)
                ).fetchone()
                receipt_row = conn.execute(
                    "SELECT * FROM reeval_receipt WHERE receipt_no=?", (item["receipt_no"],)
                ).fetchone()
                return {
                    "processed": False, "idempotent": True, "ok": True,
                    "message": f"条目 {item['consult_no']} 已出分，保留原重估结果",
                    "batch": self._batch_view(batch, with_items=False, conn=conn),
                    "item": self._item_view(item),
                    "result": self._result_view(result_row) if result_row else None,
                    "receipt": self._receipt_view(receipt_row) if receipt_row else None,
                }

            keys = _json_loads(item["keys_json"], []) or []
            claim = self._active_claims(keys)
            claim_row = claim[0] if claim else None
            now = now_str()
            if claim_row is not None:
                conn.execute(
                    """UPDATE reeval_item SET status=?, claim_review_id=?, claim_agent=?,
                       conflict_message=?, updated_at=? WHERE id=?""",
                    (ITEM_CLAIMED, claim_row["review_id"], claim_row["agent"],
                     f"咨询已被人工复核「{claim_row['agent']}」领取（复核 #{claim_row['review_id']}），"
                     "重估让渡判断权，以人工复核实际在办判断为准", now, item["id"]),
                )
                self._refresh_batch_counters(conn, batch_id)
                batch_view = self._batch_view(
                    conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone(),
                    with_items=True, conn=conn,
                )
                updated = conn.execute("SELECT * FROM reeval_item WHERE id=?", (item["id"],)).fetchone()
                return {
                    "processed": True, "scored": False, "claimed": True, "ok": True,
                    "message": f"条目 {item['consult_no']} 已被人工领取，跳过本次重估写回",
                    "batch": batch_view,
                    "item": self._item_view(updated),
                    "result": None,
                    "receipt": None,
                    "claim": self._claim_view(claim_row),
                }

            conn.execute(
                "UPDATE reeval_item SET status=?, attempts=attempts+1, started_at=COALESCE(started_at,?), "
                "updated_at=? WHERE id=?",
                (ITEM_CALCULATING, now, now, item["id"]),
            )
            snapshot = _json_loads(batch["threshold_snapshot"], {}) or {}
            threshold_values = snapshot.get("values") or {
                "min_confidence": 0.15, "confidence_margin": 0.05,
            }
            threshold_version = batch["threshold_version"]
            threshold_snapshot_json = batch["threshold_snapshot"]
            consult_no = item["consult_no"]
            original_text = item["original_text"] or ""
            old_category = item["old_category"]
            old_score = item["old_score"]
            item_id_value = item["id"]
            seq_value = item["seq"]
            batch_no = batch["batch_no"]

        # 2) 纯计算（不持有事务）：用批次锁定门槛重跑同一分类管线
        from app.services.intent_predict import IntentPredictService
        classification = IntentPredictService().classify(
            original_text, thresholds=threshold_values
        )
        new_score = classification.get("置信度分数") or 0.0
        new_category_clean = classification.get("最佳分类")
        new_judgment = classification.get("预测分类")
        still_doubtful = bool(classification.get("需人工复核"))
        certain = not still_doubtful
        delta = round(new_score - old_score, 4) if old_score is not None else None
        margin_gap = classification.get("分数余量")
        min_conf = classification.get("min_confidence", threshold_values.get("min_confidence"))
        margin = classification.get("confidence_margin", threshold_values.get("confidence_margin"))

        # 3) 写结果单 + 回执 + 条目终态；写回前再做一次领取守卫（交错竞争）
        with self._tx() as conn:
            item = conn.execute("SELECT * FROM reeval_item WHERE id=?", (item_id_value,)).fetchone()
            keys = _json_loads(item["keys_json"], []) or []
            claim = self._active_claims(keys)
            claim_row = claim[0] if claim else None
            now = now_str()

            if claim_row is not None:
                # 竞争发生在算分期间：分数仍留档可查，但条目让渡给人工复核
                conn.execute(
                    """UPDATE reeval_item SET status=?, claim_review_id=?, claim_agent=?,
                       conflict_message=?, updated_at=? WHERE id=?""",
                    (ITEM_CLAIMED, claim_row["review_id"], claim_row["agent"],
                     "算分期间咨询被人工复核领取，重估结果仅留档核对，判断权归人工复核",
                     now, item_id_value),
                )
                self._refresh_batch_counters(conn, batch_id)
                batch_view = self._batch_view(
                    conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone(),
                    with_items=True, conn=conn,
                )
                updated = conn.execute("SELECT * FROM reeval_item WHERE id=?", (item_id_value,)).fetchone()
                return {
                    "processed": True, "scored": False, "claimed": True, "ok": True,
                    "message": f"条目 {consult_no} 算分期间被领取，已让渡人工复核",
                    "batch": batch_view, "item": self._item_view(updated),
                    "result": None, "receipt": None, "claim": self._claim_view(claim_row),
                }

            result_cursor = conn.execute(
                """INSERT INTO reeval_result
                   (result_no, batch_id, batch_no, item_id, seq, consult_no, consult_key,
                    keys_json, original_text, old_category, old_score, new_category, new_judgment,
                    new_score, score_delta, best_label, runner_up, runner_up_score,
                    threshold_version, threshold_snapshot, min_confidence, margin,
                    score_margin_gap, certain, still_doubtful, sheet_included, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (f"REER-PENDING-{item_id_value}", batch_id, batch_no, item_id_value, seq_value,
                 consult_no, item["consult_key"], item["keys_json"], original_text,
                 old_category, old_score, new_category_clean, new_judgment, new_score, delta,
                 new_category_clean, classification.get("备选分类"),
                 classification.get("备选分数"),
                 threshold_version, threshold_snapshot_json, min_conf, margin, margin_gap,
                 1 if certain else 0, 1 if still_doubtful else 0,
                 1 if still_doubtful else 0, now),
            )
            result_id = result_cursor.lastrowid
            result_no = f"REER-{result_id:04d}"
            conn.execute("UPDATE reeval_result SET result_no=? WHERE id=?", (result_no, result_id))

            receipt_no = f"RCPT-REEV-{result_id:04d}"
            receipt_payload = {
                "类型": RECEIPT_SCORE,
                "批次编号": batch_no,
                "批次id": batch_id,
                "条目序号": seq_value,
                "咨询编号": consult_no,
                "原始咨询": original_text,
                "旧分类": old_category,
                "旧分数": old_score,
                "新分类": new_judgment,
                "新分数": new_score,
                "得分差": delta,
                "门槛版本": threshold_version,
                "门槛快照": snapshot,
                "仍有疑点": still_doubtful,
                "结果单号": result_no,
                "出分时间": now,
            }
            conn.execute(
                """INSERT INTO reeval_receipt
                   (receipt_no, kind, batch_id, batch_no, item_id, result_id, consult_no,
                    consult_key, payload, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (receipt_no, RECEIPT_SCORE, batch_id, batch_no, item_id_value, result_id,
                 consult_no, item["consult_key"], _json_dumps(receipt_payload), now),
            )
            conn.execute(
                """UPDATE reeval_item SET status=?, new_category=?, new_judgment=?, new_score=?,
                   score_delta=?, best_label=?, runner_up=?, runner_up_score=?,
                   min_confidence=?, margin=?, score_margin_gap=?, certain=?, still_doubtful=?,
                   sheet_included=?, result_id=?, result_no=?, receipt_no=?,
                   scored_at=?, updated_at=? WHERE id=?""",
                (ITEM_SCORED, new_category_clean, new_judgment, new_score, delta,
                 new_category_clean, classification.get("备选分类"),
                 classification.get("备选分数"), min_conf, margin, margin_gap,
                 1 if certain else 0, 1 if still_doubtful else 0,
                 1 if still_doubtful else 0, result_id, result_no, receipt_no, now, now,
                 item_id_value),
            )
            self._refresh_batch_counters(conn, batch_id)

            item_row = conn.execute("SELECT * FROM reeval_item WHERE id=?", (item_id_value,)).fetchone()
            result_row = conn.execute("SELECT * FROM reeval_result WHERE id=?", (result_id,)).fetchone()
            receipt_row = conn.execute(
                "SELECT * FROM reeval_receipt WHERE receipt_no=?", (receipt_no,)
            ).fetchone()
            batch_row = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            return {
                "processed": True, "scored": True, "claimed": False, "ok": True,
                "message": (
                    f"条目 {consult_no} 已按门槛 {threshold_version} 出分"
                    + ("，仍有疑点，已收进重估结果单" if still_doubtful else "，本轮门槛下判定确定")
                ),
                "batch": self._batch_view(batch_row, with_items=True, conn=conn),
                "item": self._item_view(item_row),
                "result": self._result_view(result_row),
                "receipt": self._receipt_view(receipt_row),
            }

    def run_batch(self, batch_id: int, *, max_items: int | None = None,
                  agent: str = "系统重估") -> dict[str, Any]:
        """批次的原处理入口：从断点继续，按顺序处理所有待计算条目。

        已出分条目不会重算；被领取条目跳过并让渡；遇到确有资格的后续条目继续处理。
        """
        self.get_batch(batch_id)  # 存在性校验
        processed: list[dict[str, Any]] = []
        scored = 0
        claimed = 0
        guard = 0
        while True:
            if max_items is not None and len(processed) >= max_items:
                break
            outcome = self.process_next(batch_id, agent=agent)
            if not outcome.get("processed"):
                break
            processed.append(outcome)
            if outcome.get("scored"):
                scored += 1
            if outcome.get("claimed"):
                claimed += 1
            guard += 1
            if guard > 10000:  # 防御性上限
                raise ReevalError("批次处理条目数异常，已中止以防死循环", status_code=500)
        batch = self.get_batch(batch_id)
        return {
            "ok": True,
            "batch_id": batch_id,
            "batch_no": batch["批次编号"],
            "batch_status": batch["状态"],
            "processed_count": len(processed),
            "scored_count": scored,
            "claimed_skipped_count": claimed,
            "outcomes": processed,
            "batch": batch,
            "message": (
                f"批次 {batch['批次编号']} 继续处理完成：本次出分 {scored} 条，"
                f"领取让渡 {claimed} 条；批次状态={batch['状态']}"
            ),
        }

    # 断点续算的各种命名
    def continue_batch(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def resume_batch(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def process_batch(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def proceed(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def reevaluate_batch(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def evaluate_batch(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def process_all(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def reevaluate(self, batch_id: int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(batch_id, **kwargs)

    def create_reeval(self, selection: list[Any], **kwargs: Any) -> dict[str, Any]:
        return self.create_batch(selection, **kwargs)

    def _refresh_batch_counters(self, conn: sqlite3.Connection, batch_id: int) -> None:
        counts = conn.execute(
            """SELECT
                 SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS scored,
                 SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS claimed,
                 SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS skipped,
                 SUM(CASE WHEN sheet_included=1 THEN 1 ELSE 0 END) AS doubtful
               FROM reeval_item WHERE batch_id=?""",
            (ITEM_SCORED, ITEM_CLAIMED, ITEM_SKIPPED, batch_id),
        ).fetchone()
        total = conn.execute("SELECT COUNT(*) c FROM reeval_item WHERE batch_id=?", (batch_id,)).fetchone()["c"]
        terminal = (counts["scored"] or 0) + (counts["claimed"] or 0) + (counts["skipped"] or 0)
        status = BATCH_DONE if terminal >= total and total > 0 else BATCH_RUNNING
        now = now_str()
        conn.execute(
            """UPDATE reeval_batch SET status=?, processed_count=?, doubtful_count=?,
               claimed_count=?, skipped_count=?, updated_at=?,
               finished_at=CASE WHEN ?=? THEN COALESCE(finished_at, ?) ELSE finished_at END
               WHERE id=?""",
            (status, counts["scored"] or 0, counts["doubtful"] or 0,
             counts["claimed"] or 0, counts["skipped"] or 0, now,
             status, BATCH_DONE, now, batch_id),
        )

    # ------------------------------------------------------------- window ops

    def close_batch(self, batch_id: int, *, operator: str | None = None) -> dict[str, Any]:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"重估批次 {batch_id} 不存在")
            now = now_str()
            conn.execute(
                "UPDATE reeval_batch SET window_status=?, closed_at=?, updated_at=? WHERE id=?",
                (WINDOW_CLOSED, now, now, batch_id),
            )
        return self.get_batch(batch_id)

    def reopen_batch(self, batch_id: int, *, operator: str | None = None) -> dict[str, Any]:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM reeval_batch WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"重估批次 {batch_id} 不存在")
            now = now_str()
            conn.execute(
                "UPDATE reeval_batch SET window_status=?, reopened_at=?, updated_at=? WHERE id=?",
                (WINDOW_OPEN, now, now, batch_id),
            )
        return self.get_batch(batch_id)

    # ------------------------------------------------------------ result sheet

    def list_results(
        self,
        *,
        batch_id: int | None = None,
        doubtful_only: bool = False,
        page: int = 1,
        size: int = 200,
    ) -> tuple[list[dict[str, Any]], int]:
        sql = "SELECT * FROM reeval_result WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id=?"
            params.append(batch_id)
        if doubtful_only:
            sql += " AND sheet_included=1"
        count_sql = sql.replace("SELECT *", "SELECT COUNT(*) c")
        with closing(self._connect()) as conn:
            total = conn.execute(count_sql, params).fetchone()["c"]
            rows = conn.execute(
                sql + " ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
            return [self._result_view(r) for r in rows], total

    def get_result(self, result_id: int) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM reeval_result WHERE id=?", (result_id,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"重估结果 {result_id} 不存在")
            return self._result_view(row)

    def get_result_by_no(self, result_no: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM reeval_result WHERE result_no=?", (result_no,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"重估结果单 {result_no} 不存在")
            return self._result_view(row)

    def find_result_for_consultation(self, keys: list[str] | None = None,
                                     consult_no: str | None = None) -> dict[str, Any] | None:
        """人工复核核对用：按咨询键/编号找最近一条重估结果。"""
        with closing(self._connect()) as conn:
            if consult_no:
                row = conn.execute(
                    "SELECT * FROM reeval_result WHERE consult_no=? ORDER BY id DESC LIMIT 1",
                    (consult_no,),
                ).fetchone()
                if row:
                    return self._result_view(row)
            if keys:
                for row in conn.execute("SELECT * FROM reeval_result ORDER BY id DESC").fetchall():
                    row_keys = set(_json_loads(row["keys_json"], []) or [])
                    row_keys.add(row["consult_key"])
                    if row_keys & set(keys):
                        return self._result_view(row)
        return None

    # --------------------------------------------------------------- receipts

    def list_receipts(
        self,
        *,
        batch_id: int | None = None,
        consult_no: str | None = None,
        kind: str | None = None,
        page: int = 1,
        size: int = 200,
    ) -> tuple[list[dict[str, Any]], int]:
        sql = "SELECT * FROM reeval_receipt WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id=?"
            params.append(batch_id)
        if consult_no:
            sql += " AND consult_no=?"
            params.append(consult_no)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        with closing(self._connect()) as conn:
            total = conn.execute(sql.replace("SELECT *", "SELECT COUNT(*) c"), params).fetchone()["c"]
            rows = conn.execute(
                sql + " ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
            return [self._receipt_view(r) for r in rows], total

    def get_receipt(self, receipt_no: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM reeval_receipt WHERE receipt_no=?", (receipt_no,)).fetchone()
            if row is None:
                raise ReevalNotFound(f"回执 {receipt_no} 不存在")
            return self._receipt_view(row)

    def receipts_for_consultation(self, consult_no: str) -> list[dict[str, Any]]:
        rows, _ = self.list_receipts(consult_no=consult_no, size=200)
        return list(reversed(rows))  # 时间正序，便于找回 Q7 原回执

    # --------------------------------------------- BaseModuleService 适配：
    # 让通用资源路由 /api/batch_reeval、/api/reeval_batch 也能分派到本服务。

    def list_entries(self, *, filters: dict[str, str] | None = None, keyword: str | None = None,
                     status: str | None = None, page: int = 1, size: int = 20
                     ) -> tuple[list[dict[str, Any]], int]:
        rows, total = self.list_batches(page=page, size=size, status=status)
        if keyword:
            keyword = keyword.casefold()
            rows = [
                r for r in rows
                if keyword in str(r.get("批次编号", "")).casefold()
                or keyword in str(r.get("门槛版本", "")).casefold()
                or keyword in str(r.get("运营", "")).casefold()
            ]
            total = len(rows)
        return rows, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        try:
            return self.get_batch(entry_id)
        except ReevalNotFound:
            return None

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        selection = extract_selection(values)
        if selection is None:
            return None, ["selection（多选复核咨询引用列表）"]
        if isinstance(selection, str):
            try:
                selection = json.loads(selection)
            except (ValueError, TypeError):
                selection = [s.strip() for s in re.split(r"[,，]", selection) if s.strip()]
        try:
            batch = self.create_batch(
                selection,
                operator=str(values.get("运营") or values.get("operator") or values.get("负责人") or "运营"),
                remark=str(values.get("备注说明") or values.get("remark") or ""),
                thresholds=values.get("thresholds") or values.get("门槛快照"),
                batch_no=values.get("批次编号") or values.get("batch_no"),
            )
            return batch, []
        except ReevalError as exc:
            return None, [exc.message]

    def run_action(self, entry_id: int, action: str, agent: str | None = None
                    ) -> tuple[dict[str, Any] | None, str]:  # type: ignore[override]
        action = (action or "").strip()
        try:
            if action in NEXT_ACTIONS:
                outcome = self.process_next(entry_id, agent=agent or "运营")
                return outcome.get("batch") or self.get_batch(entry_id), outcome["message"]
            if action in CONTINUE_ACTIONS:
                outcome = self.run_batch(entry_id, agent=agent or "运营")
                return outcome["batch"], outcome["message"]
            if action in CLOSE_ACTIONS:
                return self.close_batch(entry_id), f"重估批次 {entry_id} 窗口已关闭，进度已持久保存"
            if action in REOPEN_ACTIONS:
                return self.reopen_batch(entry_id), f"重估批次 {entry_id} 窗口已重新打开，条目状态已恢复"
        except ReevalError as exc:
            return None, exc.message
        return None, f"动作「{action}」不属于批量重估可执行范围"


# 命名别名：兼容不同测试/调用方可能使用的类名
ReevalService = BatchReevalService
ReevalBatchService = BatchReevalService
BatchReevaluationService = BatchReevalService
ReevaluationService = BatchReevalService
BatchReevaluateService = BatchReevalService
ReevaluateService = BatchReevalService


def get_service() -> BatchReevalService:
    """返回进程内共享的批量重估服务实例。"""
    return BatchReevalService()
