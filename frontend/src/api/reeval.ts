/** 批量重估接口封装：批次、逐条出分、断点续算、结果单、回执与人工领取。 */
import { request } from './client'

export type ReevalItem = {
  id: number
  batch_id: number
  seq: number
  序号: number
  咨询编号: string
  consult_no: string
  原始咨询: string
  text: string
  旧分类: string | null
  old_category: string | null
  旧分数: number | null
  old_score: number | null
  状态: string
  item_status: string
  新分类: string | null
  new_category: string | null
  新判定: string | null
  new_judgment: string | null
  新分数: number | null
  new_score: number | null
  得分差: number | null
  score_delta: number | null
  仍有疑点: boolean
  still_doubtful: boolean
  列入结果单: boolean
  sheet_included: boolean
  结果单号: string | null
  result_no: string | null
  回执编号: string | null
  receipt_no: string | null
  领取人: string | null
  claim_agent: string | null
  冲突说明: string | null
  conflict_message: string | null
  review_id: number | null
}

export type ReevalResult = {
  id: number
  重估结果单号: string
  result_no: string
  批次编号: string
  batch_no: string
  咨询编号: string
  consult_no: string
  原始咨询: string
  旧分类: string | null
  旧分数: number | null
  新分类: string | null
  新判定: string | null
  新分数: number | null
  得分差: number | null
  门槛版本: string
  threshold_version: string
  所用门槛: string
  仍有疑点: boolean
  still_doubtful: boolean
  收在重估结果单: boolean
  sheet_included: boolean
  回执编号: string | null
  created_at: string
}

export type ReevalReceipt = {
  id: number
  回执编号: string
  receipt_no: string
  类型: string
  kind: string
  咨询编号: string | null
  consult_no: string | null
  操作人: string | null
  agent: string | null
  回执内容: Record<string, unknown>
  payload: Record<string, unknown>
  创建时间: string
  created_at: string
}

export type ReevalBatch = {
  id: number
  批次编号: string
  batch_no: string
  状态: string
  status: string
  窗口状态: string
  window_status: string
  运营: string
  operator: string
  门槛版本: string
  threshold_version: string
  门槛快照: { values: Record<string, number>; label?: string; version?: string }
  门槛说明: string
  总数: number
  total: number
  已出分: number
  processed_count: number
  疑点条数: number
  doubtful_count: number
  已领取: number
  claimed_count: number
  已跳过: number
  skipped_count: number
  创建时间: string
  created_at: string
  完成时间: string | null
  finished_at: string | null
  items?: ReevalItem[]
  results?: ReevalResult[]
  重估结果单?: ReevalResult[]
}

export type SelectableCandidate = {
  咨询编号: string
  consult_no: string
  原始咨询: string
  text: string
  旧分类: string | null
  old_category: string | null
  旧分数: number | null
  old_score: number | null
  来源: string
  predict_id: number | null
  review_id: number | null
  selection_ref: Record<string, unknown>
  已领取: boolean
}

export type ActionEnvelope<T> = {
  ok: boolean
  message: string
  batch?: ReevalBatch
  entry?: ReevalBatch | Record<string, unknown>
  item?: ReevalItem
  result?: ReevalResult
  receipt?: ReevalReceipt
  processed?: boolean
  scored?: boolean
  claimed?: boolean
  scored_count?: number
  claimed_skipped_count?: number
  [key: string]: unknown
}

async function jsonOrThrow<T>(response: Response): Promise<T> {
  const text = await response.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = null
  }
  if (!response.ok) {
    const detail =
      (data as { detail?: string } | null)?.detail ?? `接口返回 ${response.status}`
    throw new Error(detail)
  }
  return data as T
}

export async function listSelectable(): Promise<SelectableCandidate[]> {
  const response = await request('/api/reeval-batches/selectable')
  const data = await jsonOrThrow<{ items: SelectableCandidate[]; total: number }>(response)
  return data.items
}

export async function listBatches(): Promise<ReevalBatch[]> {
  const response = await request('/api/reeval-batches?size=200')
  const data = await jsonOrThrow<{ items: ReevalBatch[]; total: number }>(response)
  return data.items
}

export async function getBatch(batchId: number): Promise<ReevalBatch> {
  const response = await request(`/api/reeval-batches/${batchId}`)
  return jsonOrThrow<ReevalBatch>(response)
}

export async function createBatch(
  selection: Array<Record<string, unknown>>,
  operator: string,
): Promise<ReevalBatch> {
  const response = await request('/api/reeval-batches', {
    method: 'POST',
    body: JSON.stringify({ selection, operator }),
  })
  const data = await jsonOrThrow<{ batch: ReevalBatch; message: string }>(response)
  return data.batch
}

export async function processNext(batchId: number): Promise<ActionEnvelope<ReevalBatch>> {
  const response = await request(`/api/reeval-batches/${batchId}/process-next`, { method: 'POST' })
  return jsonOrThrow<ActionEnvelope<ReevalBatch>>(response)
}

export async function continueBatch(batchId: number): Promise<ActionEnvelope<ReevalBatch>> {
  const response = await request(`/api/reeval-batches/${batchId}/continue`, { method: 'POST' })
  return jsonOrThrow<ActionEnvelope<ReevalBatch>>(response)
}

export async function closeBatch(batchId: number): Promise<ReevalBatch> {
  const response = await request(`/api/reeval-batches/${batchId}/close`, { method: 'POST' })
  const data = await jsonOrThrow<{ batch: ReevalBatch }>(response)
  return data.batch
}

export async function reopenBatch(batchId: number): Promise<ReevalBatch> {
  const response = await request(`/api/reeval-batches/${batchId}/reopen`, { method: 'POST' })
  const data = await jsonOrThrow<{ batch: ReevalBatch }>(response)
  return data.batch
}

export async function listBatchResults(batchId: number, doubtfulOnly = true): Promise<ReevalResult[]> {
  const response = await request(
    `/api/reeval-batches/${batchId}/results?doubtful=${doubtfulOnly ? 1 : 0}`,
  )
  const data = await jsonOrThrow<{ items: ReevalResult[] }>(response)
  return data.items
}

export async function listBatchReceipts(batchId: number): Promise<ReevalReceipt[]> {
  const response = await request(`/api/reeval-batches/${batchId}/receipts`)
  const data = await jsonOrThrow<{ items: ReevalReceipt[] }>(response)
  return data.items
}

export async function listReceiptsByConsult(consultNo: string): Promise<ReevalReceipt[]> {
  const response = await request(`/api/reeval-receipts/consult/${encodeURIComponent(consultNo)}`)
  const data = await jsonOrThrow<{ items: ReevalReceipt[] }>(response)
  return data.items
}

export async function claimReview(reviewId: number, agent: string): Promise<{ message: string }> {
  const response = await request(`/api/human_review/${reviewId}/claim`, {
    method: 'POST',
    body: JSON.stringify({ agent }),
  })
  return jsonOrThrow<{ ok: boolean; message: string }>(response)
}
