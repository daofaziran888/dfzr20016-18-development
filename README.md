# 客服意图自动分拣台

客服人员将用户咨询文本输入分拣台，系统基于本地规则匹配和文本相似度计算自动预测意图分类，低置信度转人工复核，复核结果回流参与下一次匹配优化。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 咨询登记 | `inquiry` | 咨询记录 | 用户编号、咨询内容、咨询渠道 |
| 意图预测 | `intent_predict` | 预测结果 | 原始咨询、预测分类、置信度分数 |
| 人工复核 | `human_review` | 复核记录 | 原预测分类、人工判定、修正原因 |
| 意图分类 | `category` | 意图类别 | 类别名称、关键词集、优先级 |
| 关键词库 | `keyword_lib` | 关键词 | 关键词、所属类别、匹配权重 |
| 相似案例 | `similar_case` | 历史案例 | 参考咨询、参考分类、相似度分值 |
| 用户反馈 | `feedback` | 反馈记录 | 关联咨询、反馈类型、反馈日期 |
| 转接路由 | `routing` | 路由规则 | 意图类别、目标坐席、转接条件 |
| 模型统计 | `model_stats` | 统计指标 | 统计日期、总预测量、准确率 |
| 批量导入 | `batch_load` | 导入批次 | 数据来源、导入数量、导入日期 |
| 坐席管理 | `agent` | 坐席信息 | 坐席姓名、技能组、在线状态 |
| 升级报送 | `escalation` | 升级记录 | 咨询编号、升级原因、当前处理 |
| 应答模板 | `template_reply` | 话术模板 | 模板名称、适用类别、话术内容 |
| 响应时效 | `sla` | 时效记录 | 咨询编号、首次响应、解决时长 |
| 质检抽样 | `quality` | 质检记录 | 被检咨询、质检标准、抽检评分 |
| 知识条目 | `knowledge` | 知识库 | 条目标题、所属分类、内容摘要 |
| 标注工具 | `label_tool` | 标注数据 | 原始文本、标注类别、标注人员 |
| 阈值配置 | `threshold` | 配置参数 | 参数名称、当前阈值、生效时间 |

## 批量重估（门槛变更后的复核重算）

阈值门槛调整后，尚未被客服领取的复核咨询仍挂着旧判断。系统新增独立的批量重估链路
（`backend/app/services/batch_reeval.py`、`backend/app/routers/reeval.py`，
前端 `frontend/src/views/ReevalView.vue`，导航「批量重估」 `/reeval`）：

- 运营在批量窗口多选**未领取**的复核咨询创建批次；批次创建时冻结本轮门槛
  （`threshold_version` + `min_confidence/confidence_margin` 完整快照与来源配置），
  批次内所有条目——包括断点后续算的条目——始终按同一版本出分。
- 每条条目重算 TF-IDF 分数并计算 `得分差 = 新分数 - 旧分数`；本轮门槛下仍不确定的
  咨询自动收进「重估结果单」。每条结果与每张回执只追加、不覆盖，永久带得回所用门槛
  版本与旧分类；之后切换阈值不会改写已重估的分数。
- 处理是可断点续算的：`POST /api/reeval-batches/{id}/process-next` 每次只出一条分
  （Q7 出分后 Q8 仍为 `待计算`），`POST /api/reeval-batches/{id}/continue`
  （别名 `resume/run/process`，服务方法 `continue_batch/run_batch`）是同一批的原入口，
  已出分条目幂等保留旧结果。
- 领取与重估交错时以人工复核为准：客服通过 `POST /api/human_review/{id}/claim`
  或人工复核模块的「领取复核」动作领取，领取登记（`review_claim`）按咨询键保证
  同一咨询只有一次有效的在办人工复核（同一领取人幂等，他人领取返回 409）；
  批次处理到已领取条目时记为 `已被领取` 并让渡写回，随后继续处理后续确有资格的条目。
  提交复核时会按重估结果单核对实际在办判断，把结果单号/门槛版本/核对结论回写复核记录，
  并留下「人工领取」「人工复核」回执。
- 关闭/重开批量窗口只切换窗口状态，批次、条目（`待计算/计算中/已出分/已被领取`）、
  结果单与回执均在持久化库中，重开后交错状态原样恢复；中断在 `计算中` 的条目可由
  原入口重新计算。
- 回执可按咨询编号找回：`GET /api/reeval-receipts/consult/{consult_no}`
  （如 Q7 的原出分回执），也可按回执号 `GET /api/reeval-receipts/{receipt_no}` 查询。

主要接口前缀：`/api/reeval-batches`（同时暴露 `/api/batch-reeval`、
`/api/reeval/batches`、`/api/feature/reeval-batches` 别名）；
通用资源路由也以模块 key `batch_reeval` / `reeval_batch` 分派到同一服务。
规格测试见 `backend/tests/test_batch_reeval_spec.py`（8 个场景，含 Q7/Q8 断点、
门槛版本不可变、领取冲突、窗口重开与 HTTP 契约）。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。
