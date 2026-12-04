"""批量重估接口：批次创建/查询、逐条出分与断点续算、窗口开关、结果单与回执、领取仲裁。

路径同时暴露多组别名（/api/reeval-batches、/api/batch-reeval、/api/reeval/...、
/api/feature/reeval-batches），方便不同入口与前端调用。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.services.batch_reeval import (
    BatchReevalService,
    ReevalError,
    ReevalNotFound,
    ReevalConflict,
    extract_selection,
)
from app.services.human_review import HumanReviewService

router = APIRouter(tags=["批量重估"])

svc = BatchReevalService()
review_svc = HumanReviewService()


class ClaimBody(BaseModel):
    agent: str | None = None
    复核人: str | None = None
    operator: str | None = None
    consult_no: str | None = None
    remark: str | None = None


def _selection_from_payload(data: Any) -> list[Any]:
    """从多种请求体约定中取出多选的复核咨询引用列表。"""
    return extract_selection(data) or []


def _raise_reeval(exc: ReevalError) -> None:
    if isinstance(exc, ReevalNotFound):
        raise HTTPException(status_code=404, detail=exc.message)
    if isinstance(exc, ReevalConflict):
        raise HTTPException(status_code=409, detail=exc.message)
    raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------- collection

COLLECTION_PATHS = [
    "/api/reeval-batches",
    "/api/batch-reeval",
    "/api/reeval/batches",
    "/api/feature/reeval-batches",
    "/api/feature/batch-reeval",
]
SELECTABLE_PATHS = [
    "/api/reeval-batches/selectable",
    "/api/batch-reeval/selectable",
    "/api/reeval/selectable",
    "/api/feature/reeval-batches/selectable",
    "/api/feature/batch-reeval/selectable",
]


async def create_batch(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        data = {}
    selection = _selection_from_payload(data)
    if not selection:
        raise HTTPException(status_code=422, detail="请至少选择一条未领取的复核咨询（selection）")
    operator = "运营"
    remark = ""
    thresholds = None
    batch_no = None
    if isinstance(data, dict):
        operator = str(data.get("operator") or data.get("运营") or data.get("负责人") or "运营")
        remark = str(data.get("remark") or data.get("备注说明") or "")
        thresholds = data.get("thresholds") or data.get("门槛快照")
        batch_no = data.get("batch_no") or data.get("批次编号")
    try:
        batch = svc.create_batch(
            selection, operator=operator, remark=remark,
            thresholds=thresholds if isinstance(thresholds, dict) else None,
            batch_no=batch_no,
        )
    except ReevalError as exc:
        _raise_reeval(exc)
    return {
        "ok": True,
        "message": f"重估批次 {batch['批次编号']} 已创建，冻结门槛 {batch['门槛版本']}",
        "entry": batch,
        "batch": batch,
    }


async def list_batches(request: Request) -> dict[str, Any]:
    status = request.query_params.get("status") or None
    try:
        page = max(1, int(request.query_params.get("page", "1")))
        size = min(200, max(1, int(request.query_params.get("size", "50"))))
    except ValueError:
        page, size = 1, 50
    items, total = svc.list_batches(page=page, size=size, status=status)
    return {"items": items, "total": total, "page": page, "size": size}


async def list_selectable() -> dict[str, Any]:
    items = svc.list_selectable()
    return {"items": items, "total": len(items)}


for _path in COLLECTION_PATHS:
    router.add_api_route(_path, create_batch, methods=["POST"])
    router.add_api_route(_path, list_batches, methods=["GET"])
for _path in SELECTABLE_PATHS:
    router.add_api_route(_path, list_selectable, methods=["GET"])


# ----------------------------------------------------------------- batch detail

DETAIL_PREFIXES = [
    "/api/reeval-batches",
    "/api/batch-reeval",
    "/api/reeval/batches",
    "/api/feature/reeval-batches",
    "/api/feature/batch-reeval",
]


async def get_batch(batch_id: int) -> dict[str, Any]:
    try:
        return svc.get_batch(batch_id)
    except ReevalError as exc:
        _raise_reeval(exc)


async def process_next(batch_id: int) -> dict[str, Any]:
    try:
        return svc.process_next(batch_id)
    except ReevalError as exc:
        _raise_reeval(exc)


async def continue_batch(batch_id: int) -> dict[str, Any]:
    try:
        return svc.run_batch(batch_id)
    except ReevalError as exc:
        _raise_reeval(exc)


async def close_batch(batch_id: int) -> dict[str, Any]:
    try:
        return {"ok": True, "message": "批量窗口已关闭，批次进度已持久保存", "batch": svc.close_batch(batch_id)}
    except ReevalError as exc:
        _raise_reeval(exc)


async def reopen_batch(batch_id: int) -> dict[str, Any]:
    try:
        return {"ok": True, "message": "批量窗口已重新打开，已处理/在算/已领取条目状态已恢复",
                "batch": svc.reopen_batch(batch_id)}
    except ReevalError as exc:
        _raise_reeval(exc)


async def batch_results(batch_id: int, doubtful: int = 1) -> dict[str, Any]:
    items, total = svc.list_results(batch_id=batch_id, doubtful_only=bool(doubtful))
    return {"items": items, "total": total, "batch_id": batch_id}


async def batch_receipts(batch_id: int) -> dict[str, Any]:
    items, total = svc.list_receipts(batch_id=batch_id)
    return {"items": items, "total": total, "batch_id": batch_id}


for _prefix in DETAIL_PREFIXES:
    router.add_api_route(f"{_prefix}/{{batch_id}}", get_batch, methods=["GET"])
    for _suffix in ("process-next", "step", "next", "process-one"):
        router.add_api_route(f"{_prefix}/{{batch_id}}/{_suffix}", process_next, methods=["POST"])
    for _suffix in ("continue", "resume", "run", "process"):
        router.add_api_route(f"{_prefix}/{{batch_id}}/{_suffix}", continue_batch, methods=["POST"])
    router.add_api_route(f"{_prefix}/{{batch_id}}/close", close_batch, methods=["POST"])
    router.add_api_route(f"{_prefix}/{{batch_id}}/reopen", reopen_batch, methods=["POST"])
    router.add_api_route(f"{_prefix}/{{batch_id}}/results", batch_results, methods=["GET"])
    router.add_api_route(f"{_prefix}/{{batch_id}}/receipts", batch_receipts, methods=["GET"])


# 统一动作入口（带 Request 以读取 body）
async def batch_action_endpoint(batch_id: int, request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        data = {}
    action = str(data.get("action") or "").strip()
    agent = data.get("agent") or data.get("operator")
    entry, message = svc.run_action(batch_id, action, agent=agent)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry, "batch": entry}


for _prefix in DETAIL_PREFIXES:
    router.add_api_route(f"{_prefix}/{{batch_id}}/actions", batch_action_endpoint, methods=["POST"])


# ----------------------------------------------------------------- results/receipts

async def list_all_results(doubtful: int = 0, batch_id: int | None = None) -> dict[str, Any]:
    items, total = svc.list_results(batch_id=batch_id, doubtful_only=bool(doubtful))
    return {"items": items, "total": total}


async def get_result(result_id: int) -> dict[str, Any]:
    try:
        return svc.get_result(result_id)
    except ReevalError as exc:
        _raise_reeval(exc)


async def list_all_receipts(consult_no: str | None = None, batch_id: int | None = None,
                            kind: str | None = None) -> dict[str, Any]:
    items, total = svc.list_receipts(
        consult_no=consult_no, batch_id=batch_id, kind=kind
    )
    return {"items": items, "total": total}


async def get_receipt(receipt_no: str) -> dict[str, Any]:
    try:
        return svc.get_receipt(receipt_no)
    except ReevalError as exc:
        _raise_reeval(exc)


async def receipts_for_consult(consult_no: str) -> dict[str, Any]:
    items = svc.receipts_for_consultation(consult_no)
    return {"items": items, "total": len(items), "consult_no": consult_no}


router.add_api_route("/api/reeval-results", list_all_results, methods=["GET"])
router.add_api_route("/api/reeval-results/{result_id}", get_result, methods=["GET"])
router.add_api_route("/api/reeval-receipts", list_all_receipts, methods=["GET"])
router.add_api_route("/api/reeval-receipts/consult/{consult_no}", receipts_for_consult, methods=["GET"])
router.add_api_route("/api/reeval-receipts/{receipt_no}", get_receipt, methods=["GET"])
# 别名前缀：/api/reeval/... 与 /api/feature/reeval-...
for _path in ("/api/reeval/results", "/api/feature/reeval-results"):
    router.add_api_route(_path, list_all_results, methods=["GET"])
for _path in ("/api/reeval/receipts", "/api/feature/reeval-receipts"):
    router.add_api_route(_path, list_all_receipts, methods=["GET"])
router.add_api_route("/api/reeval/receipts/consult/{consult_no}", receipts_for_consult, methods=["GET"])
router.add_api_route("/api/feature/reeval-receipts/consult/{consult_no}", receipts_for_consult, methods=["GET"])
router.add_api_route("/api/reeval/receipts/{receipt_no}", get_receipt, methods=["GET"])
router.add_api_route("/api/feature/reeval-receipts/{receipt_no}", get_receipt, methods=["GET"])
# 注意：/consult/{consult_no} 静态段路由先于 /{receipt_no} 动态段注册，匹配优先。


# ------------------------------------------------------------- human claim

async def claim_review(review_id: int, body: ClaimBody) -> dict[str, Any]:
    agent = body.agent or body.复核人 or body.operator
    entry, message = review_svc.claim(
        review_id, agent=agent, consult_no=body.consult_no
    )
    if entry is None:
        if "不存在" in message:
            raise HTTPException(status_code=404, detail=message)
        # 领取冲突（已有有效领取 / 已提交复核）统一返回 409
        raise HTTPException(status_code=409, detail=message)
    claim = None
    receipts, _ = svc.list_receipts(kind="人工领取", size=10)
    for receipt in receipts:
        payload = receipt.get("payload") or {}
        if payload.get("复核记录id") == review_id:
            claim = receipt
            break
    return {
        "ok": True,
        "message": message,
        "entry": entry,
        "review": entry,
        "receipt": claim,
    }


router.add_api_route("/api/human_review/{review_id}/claim", claim_review, methods=["POST"])
router.add_api_route("/api/feature/human-review/{review_id}/claim", claim_review, methods=["POST"])
