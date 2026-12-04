"""批量重估（batch re-evaluation）规格测试。

逐条覆盖需求叙述中的不变量：
- 门槛切换后旧咨询仍挂原判断；批次按本轮门槛冻结快照、算得分差、收疑点入结果单；
- 只有未领取咨询可开算；领取与重估交错时领取优先、批次继续处理后续合格项；
- 关窗/重开后已处理、在算分、已领取条目状态交错可恢复；
- Q7 已出分、Q8 未评分时从批次原入口续算 Q8；Q7 原回执可找回；
- 同一咨询只保留一次有效人工复核；提交复核按重估结果单核对；
- 已重估分数与门槛版本不可被后续门槛切换改写。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


@pytest.fixture
def isolated_store():
    """与 test_services 相同的临时库隔离：每个用例一套全新数据。"""
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name
    os.environ["WORKBENCH_DB"] = db_path
    for mod in [k for k in list(sys.modules) if k.startswith("app")]:
        del sys.modules[mod]
    yield db_path
    try:
        os.unlink(db_path)
    except OSError:
        pass
    triage = os.path.join(os.path.dirname(db_path), "triage.sqlite3")
    try:
        os.unlink(triage)
    except OSError:
        pass


def _seed_row(module: str, **fields):
    from app.store import store
    with store.edit(module):
        rows = store.rows(module)
        nid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {"id": nid, "pending": False, "abnormal": False}
        entry.update(fields)
        rows.append(entry)
    return nid


PLAY_TEXTS = {
    "Q1": "视频播放时画面卡顿没有声音",
    "Q2": "暂停后重新播放音频会断断续续",
    "Q3": "调整播放速度以后字幕不同步",
    "Q4": "播放器一直缓冲，进度条无法拖动",
    "Q5": "视频播放卡顿而且画面花屏",
    "Q6": "音频播放断断续续怎么处理",
    "Q7": "播放视频时缓冲转圈很久",
    "Q8": "字幕和声音不同步需要调整",
    "Q9": "今天心情不好怎么办",
}


def _seed_world(*, min_conf="0.05", margin="0.01", codes=("Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8")):
    """播种分类语料、本轮门槛与挂着旧判断的复核咨询（预测 + 待领取复核）。"""
    _seed_row("category", 类别名称="播放体验", 关键词集="播放,视频,音频,卡顿,缓冲,字幕",
              优先级="1", 启用状态="已启用", status="已确认", 登记编号="CATE-PLAY",
              负责人="t", 生效版本="v1", 备注说明="")
    for kw in ["视频播放卡顿", "音频断断续续", "字幕不同步", "视频缓冲", "播放器一直缓冲"]:
        _seed_row("keyword_lib", 关键词=kw, 所属类别="播放体验", 匹配权重="1.0",
                  status="已确认", 登记编号=f"KW-{kw}", 添加日期="2026-12-01",
                  负责人="t", 生效版本="v1", 备注说明="")
    _seed_row("threshold", 参数名称="min_confidence", 当前阈值=min_conf, status="已确认",
               生效时间="2026-12-01 09:00", 调整原因="本轮门槛", 登记编号="THRE-ROUND-MIN",
               负责人="ops", 生效版本="v2", 备注说明="")
    _seed_row("threshold", 参数名称="confidence_margin", 当前阈值=margin, status="已确认",
              生效时间="2026-12-01 09:00", 调整原因="本轮门槛", 登记编号="THRE-ROUND-MAR",
              负责人="ops", 生效版本="v2", 备注说明="")
    for code in codes:
        _seed_row("intent_predict", 原始咨询=PLAY_TEXTS.get(code, f"咨询{code}内容"),
                  预测分类="播放体验(低置信度)", 置信度分数="0.12",
                  预测时间="2026-11-30 10:00", 登记编号=code, 负责人="系统",
                  生效版本="v1-old", 备注说明="旧门槛下的原判断",
                  status="草稿", pending=True, abnormal=True)
        _seed_row("human_review", 原预测分类="播放体验(低置信度)", 人工判定="",
                  修正原因="低置信度自动转复核", 复核人="", 登记编号=f"HUMA-{code}",
                  负责人="系统", 生效版本="v1-old", 备注说明=f"咨询{code}待领取",
                  status="草稿", pending=True, abnormal=False)


class TestQ7Q8CheckpointResume:
    """停在 Q7 已出分、Q8 尚未评分时，从这批的原入口继续 Q8；Q7 回执可找回。"""

    def test_q7_receipt_and_q8_resume_with_pinned_threshold(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService
        from app.services.threshold import ThresholdService

        _seed_world()
        svc = BatchReevalService()
        codes = [f"Q{i}" for i in range(1, 9)]
        batch = svc.create_batch([{"consult_no": c} for c in codes], operator="运营小张")
        bid = batch["id"]
        tv = batch["门槛版本"]
        assert batch["状态"] == "待开始"
        assert batch["门槛快照"]["values"] == {"min_confidence": 0.05, "confidence_margin": 0.01}
        assert batch["总数"] == 8

        # 逐条出分：Q1..Q7 完成，Q8 保持未评分
        for _ in range(7):
            out = svc.process_next(bid)
            assert out["processed"] is True and out["scored"] is True
        detail = svc.get_batch(bid)
        items = {i["咨询编号"]: i for i in detail["items"]}
        assert items["Q7"]["状态"] == "已出分"
        assert items["Q7"]["结果单号"] and items["Q7"]["回执编号"]
        assert items["Q8"]["状态"] == "待计算"
        assert items["Q8"]["新分数"] is None

        # Q7 的原回执能按咨询编号 / 回执号找回，且带得回旧分类与所用门槛
        receipts = svc.receipts_for_consultation("Q7")
        score_receipts = [r for r in receipts if r["类型"] == "重估出分"]
        assert len(score_receipts) == 1
        receipt = score_receipts[0]
        assert receipt["回执编号"] == items["Q7"]["回执编号"]
        payload = receipt["回执内容"]
        assert payload["旧分类"] == "播放体验(低置信度)"
        assert payload["门槛版本"] == tv
        assert payload["新分数"] == items["Q7"]["新分数"]
        assert svc.get_receipt(receipt["回执编号"])["咨询编号"] == "Q7"

        q7_score_before_switch = items["Q7"]["新分数"]

        # 门槛后续切换到更严版本
        tsvc = ThresholdService()
        e1, _ = tsvc.create_entry({
            "参数名称": "min_confidence", "当前阈值": "0.90",
            "生效时间": "2026-12-04 10:00",
        })
        tsvc.run_action(e1["id"], "更新阈值")
        e2, _ = tsvc.create_entry({
            "参数名称": "confidence_margin", "当前阈值": "0.90",
            "生效时间": "2026-12-04 10:00",
        })
        tsvc.run_action(e2["id"], "更新阈值")
        assert tsvc.get_all_thresholds()["min_confidence"] == 0.9

        # 从这批的原入口（continue/run 同一入口）继续计算 Q8
        resumed = svc.continue_batch(bid)
        assert resumed["ok"] is True
        assert resumed["scored_count"] == 1
        assert resumed["claimed_skipped_count"] == 0

        final = svc.get_batch(bid)
        final_items = {i["咨询编号"]: i for i in final["items"]}
        assert final_items["Q8"]["状态"] == "已出分"
        # Q8 沿用批次冻结的本轮门槛，而不是切换后的 0.9
        assert final_items["Q8"]["min_confidence"] == 0.05
        assert final_items["Q8"]["confidence_margin"] == 0.01
        assert final["状态"] == "已完成"

        q7_result = svc.get_result(final_items["Q7"]["结果id"])
        q8_result = svc.get_result(final_items["Q8"]["结果id"])
        assert q7_result["门槛版本"] == tv == q8_result["门槛版本"]
        assert q7_result["门槛快照"]["values"]["min_confidence"] == 0.05
        assert q8_result["门槛快照"]["values"]["min_confidence"] == 0.05
        # 门槛切换没有改写 Q7 已重估的分数与版本
        assert q7_result["新分数"] == q7_score_before_switch
        assert q7_result["旧分类"] == "播放体验(低置信度)"

        # 再次从原入口继续是幂等的，不重复出分、不产生新回执
        again = svc.run_batch(bid)
        assert again["scored_count"] == 0
        # 本用例未发生领取/复核，Q7 只有最初那张重估出分回执
        assert len(svc.receipts_for_consultation("Q7")) == 1


class TestClaimInterleaving:
    """客服领取与重估交错：领取优先且唯一，原批继续处理确有资格的一项。"""

    def test_claim_q2_then_batch_skips_it_and_continues_q3(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService, ReevalConflict
        from app.services.human_review import HumanReviewService
        from app.store import store

        _seed_world(codes=("Q1", "Q2", "Q3", "Q4"))
        svc = BatchReevalService()
        hsvc = HumanReviewService()

        batch = svc.create_batch(
            [{"consult_no": "Q1"}, {"consult_no": "Q2"}, {"consult_no": "Q3"}],
            operator="运营",
        )
        bid = batch["id"]
        first = svc.process_next(bid)
        assert first["item"]["咨询编号"] == "Q1" and first["item"]["状态"] == "已出分"

        q2_review = next(r for r in store.rows("human_review") if r.get("登记编号") == "HUMA-Q2")
        entry, msg = hsvc.claim(q2_review["id"], agent="客服小李")
        assert entry is not None, msg
        assert "客服小李" in msg
        assert entry["领取回执号"].startswith("RCPT-CLAIM-")

        # 同一领取人重复领取：幂等
        same, same_msg = hsvc.claim(q2_review["id"], agent="客服小李")
        assert same is not None
        # 另一客服领取同一笔复核：冲突
        other, other_msg = hsvc.claim(q2_review["id"], agent="客服小王")
        assert other is None and "只保留一次有效人工复核" in other_msg

        # 另建一条指向 Q2 的重复复核任务，也不能形成第二笔有效领取
        dup_id = _seed_row(
            "human_review", 原预测分类="播放体验(低置信度)", 人工判定="",
            修正原因="重复复核任务", 复核人="", 登记编号="HUMA-Q2-DUP",
            负责人="系统", 生效版本="v1", 备注说明="咨询Q2重复",
            status="草稿", pending=True, abnormal=False,
        )
        dup_entry, dup_msg = hsvc.claim(dup_id, agent="客服小王")
        assert dup_entry is None and "只保留一次有效人工复核" in dup_msg

        active = svc.list_active_claims()
        assert len(active) == 1
        assert active[0]["consult_no"] == "Q2" and active[0]["agent"] == "客服小李"

        # 原批继续：Q2 让渡跳过，Q3 确有资格继续出分
        result = svc.run_batch(bid)
        items = {i["咨询编号"]: i for i in result["batch"]["items"]}
        assert items["Q2"]["状态"] == "已被领取"
        assert items["Q2"]["领取人"] == "客服小李"
        assert items["Q2"]["结果id"] is None
        assert "人工复核" in items["Q2"]["冲突说明"]
        assert items["Q3"]["状态"] == "已出分"
        assert items["Q1"]["状态"] == "已出分"
        assert result["scored_count"] == 1
        assert result["claimed_skipped_count"] == 1
        assert result["batch"]["状态"] == "已完成"

        # 已被领取的咨询不能再加入新批次
        with pytest.raises(ReevalConflict):
            svc.create_batch([{"consult_no": "Q2"}])

        # 未选入的 Q4 状态不变；已完成的预测保持旧结果，不被重估写回
        q4_pred = next(r for r in store.rows("intent_predict") if r.get("登记编号") == "Q4")
        assert q4_pred["预测分类"] == "播放体验(低置信度)"
        assert str(q4_pred["置信度分数"]) == "0.12"
        q1_pred = next(r for r in store.rows("intent_predict") if r.get("登记编号") == "Q1")
        assert q1_pred["预测分类"] == "播放体验(低置信度)"
        assert str(q1_pred["置信度分数"]) == "0.12"

    def test_selectable_excludes_claimed_consultations(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService
        from app.services.human_review import HumanReviewService
        from app.store import store

        _seed_world(codes=("Q1", "Q2"))
        svc = BatchReevalService()
        codes = {c["咨询编号"] for c in svc.list_selectable()}
        assert "Q1" in codes and "Q2" in codes
        q2_review = next(r for r in store.rows("human_review") if r.get("登记编号") == "HUMA-Q2")
        entry, _ = HumanReviewService().claim(q2_review["id"], agent="客服小李")
        assert entry is not None
        codes_after = {c["咨询编号"] for c in svc.list_selectable()}
        assert "Q2" not in codes_after
        assert "Q1" in codes_after


class TestResultSheetAndTraceability:
    """仍有疑点的咨询收在重估结果单；每条结果带得回门槛与旧分类。"""

    def test_doubtful_items_collected_to_sheet_with_version(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService

        _seed_world(min_conf="0.20", margin="0.02",
                    codes=("Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8", "Q9"))
        svc = BatchReevalService()
        batch = svc.create_batch(
            [{"consult_no": f"Q{i}"} for i in range(1, 10)], operator="运营"
        )
        svc.run_batch(batch["id"])

        sheet, sheet_total = svc.list_results(batch_id=batch["id"], doubtful_only=True)
        assert sheet_total == 1
        assert sheet[0]["咨询编号"] == "Q9"
        assert sheet[0]["仍有疑点"] is True
        assert sheet[0]["收在重估结果单"] is True
        assert sheet[0]["旧分类"] == "播放体验(低置信度)"
        assert sheet[0]["门槛版本"].startswith("TV-")
        assert sheet[0]["门槛快照"]["values"]["min_confidence"] == 0.20
        assert sheet[0]["得分差"] is not None

        all_results, all_total = svc.list_results(batch_id=batch["id"], doubtful_only=False)
        assert all_total == 9
        for row in all_results:
            assert row["门槛版本"] and row["旧分类"] is not None
            assert row["门槛快照"]["values"]
        # 确定项不在结果单（疑点单）里，但完整结果可查
        confident = {r["咨询编号"]: r for r in all_results if not r["仍有疑点"]}
        assert "Q1" in confident and confident["Q1"]["收在重估结果单"] is False

    def test_threshold_switch_does_not_rewrite_history(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService
        from app.services.threshold import ThresholdService

        _seed_world(codes=("Q1",))
        svc = BatchReevalService()
        batch = svc.create_batch([{"consult_no": "Q1"}])
        out = svc.process_next(batch["id"])
        result_id = out["result"]["id"]
        original_score = out["result"]["新分数"]
        original_tv = out["result"]["门槛版本"]

        tsvc = ThresholdService()
        e, _ = tsvc.create_entry({"参数名称": "min_confidence", "当前阈值": "0.99",
                                   "生效时间": "2026-12-05"})
        tsvc.run_action(e["id"], "更新阈值")
        e2, _ = tsvc.create_entry({"参数名称": "confidence_margin", "当前阈值": "0.99",
                                   "生效时间": "2026-12-05"})
        tsvc.run_action(e2["id"], "更新阈值")

        again = svc.get_result(result_id)
        assert again["新分数"] == original_score
        assert again["门槛版本"] == original_tv
        assert again["门槛快照"]["values"]["min_confidence"] == 0.05


class TestWindowReopen:
    """关掉批量窗口再打开：已处理、在算分、已领取条目交错状态都能从持久库恢复。"""

    def test_reopen_shows_interleaved_states_and_recovers_calculating(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService
        from app.store import store

        _seed_world(codes=("Q1", "Q2", "Q3", "Q4"))
        svc = BatchReevalService()
        batch = svc.create_batch([{"consult_no": f"Q{i}"} for i in range(1, 5)])
        bid = batch["id"]
        svc.process_next(bid)  # Q1 已出分
        svc.process_next(bid)  # Q2 已出分
        svc.close_batch(bid)

        # 模拟关掉窗口后重新打开（新服务实例，读同一持久库）
        reopened_reader = BatchReevalService()
        closed = reopened_reader.get_batch(bid)
        assert closed["窗口状态"] == "已关闭"
        states = {i["咨询编号"]: i["状态"] for i in closed["items"]}
        assert states == {"Q1": "已出分", "Q2": "已出分", "Q3": "待计算", "Q4": "待计算"}

        # Q3 停在「计算中」（如进程在出分前中断），重开后从原入口可续算
        conn = store.connect()
        conn.execute("UPDATE reeval_item SET status=? WHERE batch_id=? AND seq=3",
                     ("计算中", bid))
        conn.commit()
        conn.close()

        opened = reopened_reader.reopen_batch(bid)
        assert opened["窗口状态"] == "打开"
        out = reopened_reader.process_next(bid)
        assert out["item"]["咨询编号"] == "Q3"
        assert out["item"]["状态"] == "已出分"
        reopened_reader.run_batch(bid)  # Q4
        final = reopened_reader.get_batch(bid)
        assert {i["咨询编号"]: i["状态"] for i in final["items"]} == {
            "Q1": "已出分", "Q2": "已出分", "Q3": "已出分", "Q4": "已出分",
        }


class TestHumanReviewCrosscheck:
    """人工复核按重估结果单核对实际在办的那一次判断，并闭环唯一领取。"""

    def test_submit_review_attaches_sheet_crosscheck_and_receipt(self, isolated_store):
        from app.services.batch_reeval import BatchReevalService
        from app.services.human_review import HumanReviewService
        from app.store import store

        _seed_world(codes=("Q2",))
        # 让复核记录带上客服已给出的人工判定（与重估最佳分类一致）
        with store.edit("human_review"):
            rows = store.rows("human_review")
            for row in rows:
                if row.get("登记编号") == "HUMA-Q2":
                    row["人工判定"] = "播放体验"

        svc = BatchReevalService()
        hsvc = HumanReviewService()
        batch = svc.create_batch([{"consult_no": "Q2"}])
        svc.run_batch(batch["id"])
        result = svc.list_results(batch_id=batch["id"])[0][0]
        assert result["最佳分类"] == "播放体验"

        q2_review = next(r for r in store.rows("human_review") if r.get("登记编号") == "HUMA-Q2")
        entry, msg = hsvc.claim(q2_review["id"], agent="客服小李")
        assert entry is not None
        submitted, sub_msg = hsvc.run_action(q2_review["id"], "提交复核")
        assert submitted["status"] == "已确认", sub_msg
        assert submitted.get("重估结果单号") == result["result_no"]
        assert submitted.get("重估门槛版本") == result["threshold_version"]
        assert "一致" in submitted.get("复核核对结论", "")
        # 核对信息已持久化，重新读取仍可查回
        from app.store import store as _store
        reloaded = _store.find("human_review", q2_review["id"])
        assert reloaded["重估结果单号"] == result["result_no"]
        assert "一致" in reloaded["复核核对结论"]
        # 领取闭环，不再有领取中的有效复核
        assert svc.list_active_claims() == []
        kinds = {r["类型"] for r in svc.receipts_for_consultation("Q2")}
        assert "重估出分" in kinds and "人工领取" in kinds and "人工复核" in kinds


class TestHTTPAPI:
    """通过 FastAPI 路由与别名路径验证端到端契约。"""

    def test_http_flow_aliases_claim_conflict_and_generic_module(self, isolated_store):
        from fastapi.testclient import TestClient
        from app.main import app
        from app.store import store

        _seed_world(codes=("Q7", "Q8"))
        client = TestClient(app)

        r = client.get("/api/health")
        assert r.status_code == 200 and r.json()["modules"] == 18

        r = client.post("/api/reeval-batches",
                        json={"selection": [{"consult_no": "Q7"}, {"consult_no": "Q8"}],
                              "operator": "运营"})
        assert r.status_code == 200, r.text
        bid = r.json()["batch"]["id"]

        r = client.post(f"/api/reeval-batches/{bid}/process-next")
        assert r.status_code == 200
        assert r.json()["item"]["咨询编号"] == "Q7"
        assert r.json()["item"]["状态"] == "已出分"

        r = client.get("/api/reeval-receipts/consult/Q7")
        assert r.status_code == 200
        assert any(x["回执编号"].startswith("RCPT-REEV") for x in r.json()["items"])

        # 别名路径 + 原入口续算 Q8
        r = client.post(f"/api/batch-reeval/{bid}/continue")
        assert r.status_code == 200, r.text
        assert r.json()["scored_count"] == 1

        detail = client.get(f"/api/reeval-batches/{bid}").json()
        states = {i["咨询编号"]: i["状态"] for i in detail["items"]}
        assert states == {"Q7": "已出分", "Q8": "已出分"}

        # 领取 Q8 人工复核：首次成功，他人重复领取 409
        q8_review = next(r for r in store.rows("human_review") if r.get("登记编号") == "HUMA-Q8")
        r = client.post(f"/api/human_review/{q8_review['id']}/claim", json={"agent": "客服A"})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/human_review/{q8_review['id']}/claim", json={"agent": "客服B"})
        assert r.status_code == 409

        # 通用资源模块契约 /api/batch_reeval
        r = client.get("/api/batch_reeval")
        assert r.status_code == 200 and r.json()["total"] >= 1
        r = client.post("/api/batch_reeval",
                        json={"values": {"selection": [{"consult_no": "Q7"}], "运营": "运营2"}})
        assert r.status_code == 200 and r.json()["ok"] is True
        new_bid = r.json()["entry"]["id"]
        r = client.post(f"/api/batch_reeval/{new_bid}/actions", json={"action": "继续重估"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["entry"]["状态"] == "已完成"

        # 窗口开关
        r = client.post(f"/api/reeval-batches/{bid}/close")
        assert r.status_code == 200 and r.json()["batch"]["窗口状态"] == "已关闭"
        r = client.post(f"/api/reeval-batches/{bid}/reopen")
        assert r.status_code == 200 and r.json()["batch"]["窗口状态"] == "打开"

        # 错误契约
        assert client.get("/api/reeval-batches/99999").status_code == 404
        assert client.post("/api/reeval-batches", json={"selection": []}).status_code == 422
