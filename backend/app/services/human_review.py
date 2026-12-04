"""人工复核领域服务：低置信度预测转人工判定，修正结果回流到分类反馈训练。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 客服领取人工复核咨询的动作别名
CLAIM_ACTIONS = {"领取复核", "领取", "认领", "领取咨询", "claim"}


class HumanReviewService(BaseModuleService):
    MODULE = "human_review"
    ENTITY = "复核记录"
    OPERATION_TERM = "提交复核"
    ACTION_HOLD = None
    LIST_FIELDS = ["原预测分类", "人工判定", "修正原因", "复核人", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原预测分类", "人工判定", "修正原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交复核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str, agent: str | None = None):
        """重写 run_action：领取动作走交错仲裁，提交复核后做结果单核对与反馈回流。"""
        action = (action or "").strip()
        if action in CLAIM_ACTIONS:
            return self.claim(entry_id, agent=agent)

        with store.edit(self.MODULE):
            entry, msg = self._run_action_core(entry_id, action)
        if entry and action == "提交复核":
            crosscheck = self._complete_claim_and_crosscheck(entry)
            if crosscheck:
                conclusion = (
                    "人工判定与重估结果单一致"
                    if entry.get("人工判定") == crosscheck.get("best_label")
                    or entry.get("人工判定") == str(crosscheck.get("new_category") or "")
                    else "人工判定与重估建议不一致，以人工复核为准"
                )
                # 核对信息回写到复核记录并持久化（领取登记表是独立事务，已在 edit 外闭环）
                with store.edit(self.MODULE):
                    target = store.find(self.MODULE, entry_id)
                    if target is not None:
                        target["重估结果单号"] = crosscheck.get("result_no")
                        target["重估门槛版本"] = crosscheck.get("threshold_version")
                        target["重估新分类"] = crosscheck.get("new_judgment")
                        target["重估得分差"] = crosscheck.get("score_delta")
                        target["复核核对结论"] = conclusion
                fresh = store.find(self.MODULE, entry_id)
                if fresh is not None:
                    entry = fresh
            if entry.get("人工判定") != entry.get("原预测分类"):
                self._feedback_to_label_training(entry)
        return entry, msg

    def claim(
        self,
        entry_id: int,
        agent: str | None = None,
        *,
        consult_no: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """客服领取一条人工复核咨询。

        领取即在领取登记表中为该咨询建立唯一的有效人工复核；与批量重估交错时，
        批次处理条目会通过同一套咨询键发现领取并让渡判断权。先提交领取登记
        （独立事务），再回写复核记录，避免跨连接写锁嵌套。
        """
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        claimant = (agent or entry.get("复核人") or entry.get("负责人") or "客服").strip()

        # 已提交判定的复核就是那一次有效人工复核，不允许再领取出第二笔
        if entry.get("status") == "已确认" and str(entry.get("人工判定") or "").strip():
            return None, f"复核记录 {entry_id} 已提交人工判定，同一咨询只保留一次有效人工复核"

        from app.services.batch_reeval import BatchReevalService, ReevalConflict
        registry = BatchReevalService()
        ref = registry.resolve_ref({"review_id": entry_id}, 0)
        keys = ref["keys"]
        code = consult_no or ref["consult_no"] or entry.get("登记编号")
        predict_id = (ref.get("predict") or {}).get("id")

        # 同一笔复核已在领取中：同一领取人幂等返回原回执；他人领取按冲突拒绝
        existing = registry.active_claim_for(keys)
        if existing and existing.get("review_id") == entry_id:
            if existing.get("agent") == claimant:
                return entry, f"复核记录 {entry_id} 已由 {claimant} 领取（回执 {existing.get('receipt_no')}）"
            return None, (
                f"复核记录 {entry_id} 已由 {existing.get('agent')} 领取并在办，"
                "同一咨询只保留一次有效人工复核"
            )

        try:
            claim = registry.register_claim(
                keys=keys,
                consult_no=str(code) if code else None,
                review_id=entry_id,
                predict_id=predict_id,
                agent=claimant,
            )
        except ReevalConflict as exc:
            return None, exc.message

        # 领取时若该咨询已有重估结果（先出分后领取），取出结果单核对信息一并挂到复核记录
        crosscheck = registry.find_result_for_consultation(
            keys=keys, consult_no=str(code) if code else None
        )
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry_id)
            if target is None:
                return None, f"{self.ENTITY} {entry_id} 不存在"
            target["复核人"] = claimant
            target["负责人"] = target.get("负责人") or claimant
            target["领取状态"] = "领取中"
            target["领取时间"] = now
            target["领取人"] = claimant
            target["领取回执号"] = claim.get("receipt_no")
            target["consult_key"] = claim.get("consult_key")
            target["pending"] = True
            if crosscheck:
                target["重估结果单号"] = crosscheck.get("result_no")
                target["重估门槛版本"] = crosscheck.get("threshold_version")
                target["重估新分类"] = crosscheck.get("new_judgment")
                target["重估得分差"] = crosscheck.get("score_delta")
                target["疑点状态"] = "仍有疑点" if crosscheck.get("still_doubtful") else "本轮已确定"

        fresh = store.find(self.MODULE, entry_id)
        if claim.get("duplicate"):
            msg = f"复核记录 {entry_id} 的有效领取已存在（回执 {claim.get('receipt_no')}）"
        else:
            msg = f"复核记录 {entry_id} 已由 {claimant} 领取，同一咨询仅保留这一次有效人工复核"
        return fresh or entry, msg

    @staticmethod
    def _review_keys(entry: dict[str, Any], consult_no: str | None = None) -> list[str]:
        from app.services.batch_reeval import BatchReevalService
        registry = BatchReevalService()
        ref = registry.resolve_ref({"review_id": entry.get("id")}, 0)
        keys = list(ref["keys"])
        if consult_no:
            keys.append(f"code:{consult_no}")
        if entry.get("consult_key"):
            keys.append(str(entry["consult_key"]))
        return sorted(set(keys))

    def _complete_claim_and_crosscheck(self, review: dict[str, Any]) -> dict[str, Any] | None:
        """提交复核时闭环领取，并按重估结果单核对实际在办的判断，留核对回执。

        返回匹配到的重估结果（供调用方回写复核记录）；任何增强链路异常都不阻断
        复核主流程。
        """
        try:
            from app.services.batch_reeval import BatchReevalService
            registry = BatchReevalService()
            keys = self._review_keys(review)
            consult_no = review.get("咨询编号") or review.get("登记编号")
            crosscheck = registry.find_result_for_consultation(
                keys=keys, consult_no=str(consult_no) if consult_no else None
            )
            registry.complete_claim(
                review_id=review.get("id"),
                keys=keys,
                crosscheck=crosscheck,
                agent=review.get("复核人") or review.get("领取人"),
            )
            return crosscheck
        except Exception:
            return None

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return self._run_action_core(entry_id, action)

    def _run_action_core(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不在可执行范围内"

        if action == "提交复核":
            if entry.get("人工判定") != entry.get("原预测分类"):
                entry["abnormal"] = True
            else:
                entry["abnormal"] = False
            entry["复核人"] = entry.get("复核人") or entry.get("负责人", "系统")
            entry["status"] = "已确认"
            entry["pending"] = False
            return entry, f"{self.ENTITY}已{action}"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def _feedback_to_label_training(self, review: dict[str, Any]) -> None:
        """复核修正结果回流到标注工具（在 edit 上下文外）。"""
        with store.edit("label_tool"):
            label_rows = store.rows("label_tool")
            label_id = max((int(row.get("id", 0)) for row in label_rows), default=0) + 1
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            label_rows.append({
                "id": label_id,
                "原始文本": review.get("修正原因", ""),
                "标注类别": review.get("人工判定", ""),
                "标注人员": review.get("复核人", "系统反馈"),
                "标注日期": now,
                "登记编号": f"LABE-{label_id:04d}",
                "负责人": review.get("负责人", ""),
                "生效版本": review.get("生效版本", "v1.0"),
                "备注说明": f"来源：复核修正 HUMA-{review['id']:04d}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            })