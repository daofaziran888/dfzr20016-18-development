<template>
  <section class="page reeval-page" data-testid="reeval-page">
    <header class="page-head">
      <div>
        <h2>批量重估</h2>
        <p class="page-desc">
          门槛调整后，尚未领取的复核咨询仍挂着旧判断。多选未领取咨询，按本批次冻结的门槛重算得分差，
          仍有疑点的咨询收进重估结果单；Q7 出分后可随时从原入口续算 Q8，已领取条目自动让渡人工复核。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="reeval-refresh" type="button" :disabled="loading" @click="reloadAll">
          {{ loading ? '加载中…' : '刷新' }}
        </button>
      </div>
    </header>

    <p v-if="notice" class="reeval-notice" :class="noticeKind" data-testid="reeval-notice">
      {{ notice }}
    </p>

    <div class="reeval-layout">
      <!-- 左：新建批次 + 待领取候选 -->
      <aside class="reeval-panel" data-testid="create-panel">
        <h3>新建重估批次</h3>
        <label class="reeval-field">
          <span>运营人</span>
          <input v-model="operator" data-testid="reeval-operator" placeholder="运营" />
        </label>
        <div class="reeval-candidate-head">
          <span>未领取的复核咨询（{{ candidates.length }}）</span>
          <div>
            <button class="link" type="button" @click="selectAll">全选</button>
            <span class="reeval-sep">·</span>
            <button class="link" type="button" @click="clearSelection">清空</button>
          </div>
        </div>
        <div class="table-scroll reeval-candidate-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>选</th>
                <th>咨询编号</th>
                <th>咨询内容</th>
                <th>旧分类 / 旧分</th>
                <th>来源</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in candidates" :key="c.consult_no + c.来源">
                <td>
                  <input
                    type="checkbox"
                    :data-testid="`candidate-${c.consult_no}`"
                    :value="c.consult_no"
                    v-model="selected[c.consult_no]"
                  />
                </td>
                <td>{{ c.consult_no }}</td>
                <td class="reeval-text-cell" :title="c.text">{{ c.text || '—' }}</td>
                <td>
                  <div>{{ c.old_category || '—' }}</div>
                  <div class="reeval-muted">{{ c.old_score ?? '—' }}</div>
                </td>
                <td>{{ c.来源 }}</td>
              </tr>
              <tr v-if="!candidates.length">
                <td colspan="5" class="empty-state">暂无未领取的复核咨询</td>
              </tr>
            </tbody>
          </table>
        </div>
        <button
          class="btn primary reeval-create-btn"
          data-testid="reeval-create"
          type="button"
          :disabled="creating || selectedCount === 0"
          @click="submitCreate"
        >
          {{ creating ? '创建中…' : `创建批次（已选 ${selectedCount} 条）` }}
        </button>
      </aside>

      <!-- 右：批次列表 + 批次工作窗 -->
      <main class="reeval-main">
        <section class="reeval-panel" data-testid="batch-list-panel">
          <h3>重估批次</h3>
          <div class="reeval-batch-cards">
            <article
              v-for="b in batches"
              :key="b.id"
              class="reeval-batch-card"
              :class="{ active: currentId === b.id }"
              :data-testid="`batch-card-${b.id}`"
            >
              <div class="reeval-batch-card-top">
                <strong>{{ b.批次编号 }}</strong>
                <span class="reeval-badge" :class="badgeClass(b.状态)">{{ b.状态 }}</span>
                <span class="reeval-badge" :class="b.窗口状态 === '打开' ? 'badge-open' : 'badge-closed'">
                  窗口{{ b.窗口状态 }}
                </span>
              </div>
              <div class="reeval-batch-meta">
                <span>门槛 {{ b.门槛版本 }}</span>
                <span>min={{ b.门槛快照?.values?.min_confidence ?? '—' }}</span>
                <span>margin={{ b.门槛快照?.values?.confidence_margin ?? '—' }}</span>
              </div>
              <div class="reeval-progress">
                <div class="reeval-progress-bar" :style="{ width: progressPercent(b) + '%' }"></div>
              </div>
              <div class="reeval-batch-counts">
                <span>共 {{ b.总数 }}</span>
                <span class="ok">已出分 {{ b.已出分 }}</span>
                <span class="warn">疑点 {{ b.疑点条数 }}</span>
                <span class="conflict">已领取 {{ b.已领取 }}</span>
              </div>
              <div class="row-actions">
                <button class="link" :data-testid="`open-batch-${b.id}`" type="button" @click="openBatch(b.id)">
                  打开批量窗口
                </button>
              </div>
            </article>
            <p v-if="!batches.length" class="empty-state">还没有重估批次，先在左侧多选咨询并创建。</p>
          </div>
        </section>

        <section v-if="current" class="reeval-panel reeval-workspace" data-testid="batch-workspace">
          <header class="reeval-workspace-head">
            <div>
              <h3>
                {{ current.批次编号 }}
                <span class="reeval-badge" :class="badgeClass(current.状态)">{{ current.状态 }}</span>
                <span class="reeval-badge" :class="current.窗口状态 === '打开' ? 'badge-open' : 'badge-closed'">
                  窗口{{ current.窗口状态 }}
                </span>
              </h3>
              <p class="reeval-muted">
                本轮门槛 {{ current.门槛版本 }}（{{ current.门槛说明 }}）；
                批次内条目始终按该版本出分，后续门槛切换不改写历史结果。
              </p>
            </div>
            <div class="page-actions">
              <input v-model="claimAgent" class="reeval-agent-input" data-testid="claim-agent" placeholder="领取客服" />
              <button class="btn primary" data-testid="step-next" type="button" :disabled="busy" @click="stepNext">
                {{ stepping ? '计算中…' : '处理下一条（出一条分）' }}
              </button>
              <button class="btn" data-testid="run-continue" type="button" :disabled="busy" @click="runAll">
                {{ continuing ? '续算中…' : '从原入口继续全部' }}
              </button>
              <button class="btn ghost" data-testid="toggle-window" type="button" @click="toggleWindow">
                {{ current.窗口状态 === '打开' ? '关闭批量窗口' : '重新打开窗口' }}
              </button>
            </div>
          </header>

          <div class="reeval-tabs">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              class="reeval-tab"
              :class="{ active: activeTab === tab.key }"
              :data-testid="`tab-${tab.key}`"
              type="button"
              @click="activeTab = tab.key"
            >
              {{ tab.label }}（{{ tab.count }}）
            </button>
          </div>

          <div v-if="activeTab === 'items'" class="table-scroll">
            <table class="data-table" data-testid="items-table">
              <thead>
                <tr>
                  <th>序号</th>
                  <th>咨询编号</th>
                  <th>原始咨询</th>
                  <th>旧分类</th>
                  <th>旧分</th>
                  <th>新分类</th>
                  <th>新分</th>
                  <th>得分差</th>
                  <th>条目状态</th>
                  <th>领取 / 冲突</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="it in current.items || []" :key="it.id" :data-testid="`item-row-${it.seq}`"
                    :data-status="it.状态">
                  <td>{{ it.seq }}</td>
                  <td>{{ it.咨询编号 }}</td>
                  <td class="reeval-text-cell" :title="it.原始咨询">{{ it.原始咨询 || '—' }}</td>
                  <td>{{ it.旧分类 || '—' }}</td>
                  <td>{{ it.旧分数 ?? '—' }}</td>
                  <td>{{ it.新判定 || it.新分类 || '—' }}</td>
                  <td>{{ it.新分数 ?? '—' }}</td>
                  <td :class="deltaClass(it.得分差)">{{ formatDelta(it.得分差) }}</td>
                  <td><span class="reeval-badge" :class="itemBadgeClass(it.状态)">{{ it.状态 }}</span></td>
                  <td>
                    <div v-if="it.领取人" class="conflict">领取人：{{ it.领取人 }}</div>
                    <div v-if="it.冲突说明" class="reeval-conflict-text" :title="it.冲突说明">{{ it.冲突说明 }}</div>
                    <span v-else class="reeval-muted">—</span>
                  </td>
                  <td class="row-actions">
                    <button
                      v-if="it.review_id && it.状态 !== '已被领取'"
                      class="link"
                      :data-testid="`claim-item-${it.咨询编号}`"
                      type="button"
                      @click="claimItem(it)"
                    >
                      人工领取
                    </button>
                    <span v-else-if="it.状态 === '已被领取'" class="reeval-muted">以人工复核为准</span>
                    <span v-else class="reeval-muted">—</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div v-else-if="activeTab === 'sheet'">
            <p class="reeval-muted">重估结果单只收本轮门槛下仍有疑点的咨询；每条结果都可查回所用门槛与旧分类。</p>
            <div class="table-scroll">
              <table class="data-table" data-testid="sheet-table">
                <thead>
                  <tr>
                    <th>结果单号</th>
                    <th>咨询编号</th>
                    <th>原始咨询</th>
                    <th>旧分类</th>
                    <th>新判定</th>
                    <th>新分</th>
                    <th>得分差</th>
                    <th>门槛版本</th>
                    <th>回执</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="r in sheet" :key="r.id" :data-testid="`sheet-row-${r.咨询编号}`">
                    <td>{{ r.重估结果单号 }}</td>
                    <td>{{ r.咨询编号 }}</td>
                    <td class="reeval-text-cell" :title="r.原始咨询">{{ r.原始咨询 }}</td>
                    <td>{{ r.旧分类 }}</td>
                    <td>{{ r.新判定 || r.新分类 }}</td>
                    <td>{{ r.新分数 }}</td>
                    <td :class="deltaClass(r.得分差)">{{ formatDelta(r.得分差) }}</td>
                    <td><code>{{ r.门槛版本 }}</code></td>
                    <td>{{ r.回执编号 || '—' }}</td>
                  </tr>
                  <tr v-if="!sheet.length">
                    <td colspan="9" class="empty-state">本批次没有仍有疑点的咨询，结果单为空</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div v-else>
            <div class="reeval-receipt-lookup">
              <input v-model="receiptQuery" data-testid="receipt-query" placeholder="按咨询编号找回原回执，如 Q7" />
              <button class="btn" data-testid="receipt-lookup" type="button" @click="lookupReceipts">找回回执</button>
            </div>
            <div class="table-scroll">
              <table class="data-table" data-testid="receipts-table">
                <thead>
                  <tr>
                    <th>回执编号</th>
                    <th>类型</th>
                    <th>咨询编号</th>
                    <th>操作人</th>
                    <th>时间</th>
                    <th>回执摘要</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="r in shownReceipts" :key="r.id">
                    <td><code>{{ r.回执编号 }}</code></td>
                    <td>{{ r.类型 }}</td>
                    <td>{{ r.咨询编号 || '—' }}</td>
                    <td>{{ r.操作人 || '—' }}</td>
                    <td>{{ r.创建时间 }}</td>
                    <td class="reeval-text-cell">{{ receiptSummary(r) }}</td>
                  </tr>
                  <tr v-if="!shownReceipts.length">
                    <td colspan="6" class="empty-state">暂无回执</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>

        <section v-else class="reeval-panel reeval-placeholder">
          <p>从上方批次卡片点击「打开批量窗口」，可逐条出分、断点续算、查看结果单与回执。</p>
        </section>
      </main>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import {
  claimReview,
  continueBatch,
  closeBatch,
  createBatch,
  getBatch,
  listBatchReceipts,
  listBatchResults,
  listBatches,
  listReceiptsByConsult,
  listSelectable,
  processNext,
  reopenBatch,
  type ReevalBatch,
  type ReevalItem,
  type ReevalReceipt,
  type ReevalResult,
  type SelectableCandidate,
} from '@/api/reeval'

const loading = ref(false)
const creating = ref(false)
const stepping = ref(false)
const continuing = ref(false)
const busy = computed(() => stepping.value || continuing.value)

const operator = ref('运营')
const claimAgent = ref('客服')
const candidates = ref<SelectableCandidate[]>([])
const selected = reactive<Record<string, boolean>>({})
const batches = ref<ReevalBatch[]>([])

const currentId = ref<number | null>(null)
const current = ref<ReevalBatch | null>(null)
const sheet = ref<ReevalResult[]>([])
const batchReceipts = ref<ReevalReceipt[]>([])
const consultReceipts = ref<ReevalReceipt[]>([])
const receiptQuery = ref('')
const activeTab = ref<'items' | 'sheet' | 'receipts'>('items')

const notice = ref('')
const noticeKind = ref<'ok' | 'error'>('ok')
let noticeTimer: ReturnType<typeof setTimeout> | undefined

const selectedCount = computed(() => Object.values(selected).filter(Boolean).length)

const tabs = computed(() => [
  { key: 'items' as const, label: '条目进度', count: current.value?.items?.length ?? 0 },
  { key: 'sheet' as const, label: '重估结果单', count: current.value?.重估结果单?.length ?? sheet.value.length },
  { key: 'receipts' as const, label: '回执', count: batchReceipts.value.length },
])

const shownReceipts = computed<ReevalReceipt[]>(() =>
  receiptQuery.value.trim() ? consultReceipts.value : batchReceipts.value,
)

function flash(message: string, kind: 'ok' | 'error' = 'ok') {
  notice.value = message
  noticeKind.value = kind
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => {
    notice.value = ''
  }, 6000)
}

async function loadCandidates() {
  try {
    candidates.value = await listSelectable()
  } catch (error) {
    flash(error instanceof Error ? error.message : '待领取咨询加载失败', 'error')
  }
}

async function loadBatches() {
  try {
    batches.value = await listBatches()
  } catch (error) {
    flash(error instanceof Error ? error.message : '批次列表加载失败', 'error')
  }
}

async function reloadAll() {
  loading.value = true
  try {
    await Promise.all([loadCandidates(), loadBatches()])
    if (currentId.value != null) await refreshCurrent()
  } finally {
    loading.value = false
  }
}

async function refreshCurrent() {
  if (currentId.value == null) return
  const [detail, results, receipts] = await Promise.all([
    getBatch(currentId.value),
    listBatchResults(currentId.value, true).catch(() => [] as ReevalResult[]),
    listBatchReceipts(currentId.value).catch(() => [] as ReevalReceipt[]),
  ])
  current.value = detail
  sheet.value = results
  batchReceipts.value = receipts
}

async function openBatch(batchId: number) {
  currentId.value = batchId
  activeTab.value = 'items'
  receiptQuery.value = ''
  consultReceipts.value = []
  try {
    await refreshCurrent()
  } catch (error) {
    flash(error instanceof Error ? error.message : '批次窗口打开失败', 'error')
  }
}

function selectAll() {
  for (const c of candidates.value) selected[c.consult_no] = true
}

function clearSelection() {
  for (const key of Object.keys(selected)) delete selected[key]
}

async function submitCreate() {
  const picked = candidates.value.filter((c) => selected[c.consult_no])
  if (!picked.length) {
    flash('请至少勾选一条未领取的复核咨询', 'error')
    return
  }
  creating.value = true
  try {
    const refs = picked.map((c) => c.selection_ref as Record<string, unknown>)
    const batch = await createBatch(refs, operator.value.trim() || '运营')
    flash(`批次 ${batch.批次编号} 已创建，冻结门槛 ${batch.门槛版本}`)
    clearSelection()
    await Promise.all([loadBatches(), loadCandidates()])
    await openBatch(batch.id)
  } catch (error) {
    flash(error instanceof Error ? error.message : '批次创建失败', 'error')
  } finally {
    creating.value = false
  }
}

async function stepNext() {
  if (currentId.value == null) return
  stepping.value = true
  try {
    const outcome = await processNext(currentId.value)
    flash(outcome.message || '已处理下一条')
    await Promise.all([refreshCurrent(), loadBatches(), loadCandidates()])
  } catch (error) {
    flash(error instanceof Error ? error.message : '出分失败', 'error')
  } finally {
    stepping.value = false
  }
}

async function runAll() {
  if (currentId.value == null) return
  continuing.value = true
  try {
    const outcome = await continueBatch(currentId.value)
    flash(outcome.message || '批次续算完成')
    await Promise.all([refreshCurrent(), loadBatches(), loadCandidates()])
  } catch (error) {
    flash(error instanceof Error ? error.message : '续算失败', 'error')
  } finally {
    continuing.value = false
  }
}

async function toggleWindow() {
  if (currentId.value == null || !current.value) return
  try {
    const next = current.value.窗口状态 === '打开'
      ? await closeBatch(currentId.value)
      : await reopenBatch(currentId.value)
    current.value = { ...current.value, ...next }
    await loadBatches()
    flash(next.窗口状态 === '已关闭' ? '批量窗口已关闭，进度已持久保存' : '批量窗口已重新打开，状态已恢复')
  } catch (error) {
    flash(error instanceof Error ? error.message : '窗口状态切换失败', 'error')
  }
}

async function claimItem(item: ReevalItem) {
  if (!item.review_id) {
    flash('该条目缺少人工复核记录，无法领取', 'error')
    return
  }
  try {
    const result = await claimReview(item.review_id, claimAgent.value.trim() || '客服')
    flash(result.message)
    await Promise.all([refreshCurrent(), loadBatches(), loadCandidates()])
  } catch (error) {
    flash(error instanceof Error ? error.message : '领取失败', 'error')
  }
}

async function lookupReceipts() {
  const code = receiptQuery.value.trim()
  if (!code) {
    consultReceipts.value = []
    return
  }
  try {
    consultReceipts.value = await listReceiptsByConsult(code)
    if (!consultReceipts.value.length) flash(`未找到咨询 ${code} 的回执`, 'error')
  } catch (error) {
    flash(error instanceof Error ? error.message : '回执查找失败', 'error')
  }
}

function progressPercent(b: ReevalBatch): number {
  if (!b.总数) return 0
  const done = b.已出分 + b.已领取 + b.已跳过
  return Math.round((done / b.总数) * 100)
}

function badgeClass(status: string): string {
  if (status === '已完成') return 'badge-done'
  if (status === '进行中') return 'badge-running'
  return 'badge-pending'
}

function itemBadgeClass(status: string): string {
  switch (status) {
    case '已出分':
      return 'badge-done'
    case '计算中':
      return 'badge-running'
    case '已被领取':
      return 'badge-claimed'
    case '已跳过':
      return 'badge-closed'
    default:
      return 'badge-pending'
  }
}

function formatDelta(value: number | null): string {
  if (value === null || value === undefined) return '—'
  return value > 0 ? `+${value.toFixed(4)}` : value.toFixed(4)
}

function deltaClass(value: number | null): string {
  if (value === null || value === undefined) return 'reeval-muted'
  return value >= 0 ? 'delta-up' : 'delta-down'
}

function receiptSummary(r: ReevalReceipt): string {
  const p = r.回执内容 || {}
  if (r.类型 === '重估出分') {
    return `旧分类「${p.旧分类 ?? '—'}」→ 新判定「${p.新分类 ?? '—'}」，得分差 ${p.得分差 ?? '—'}，门槛 ${p.门槛版本 ?? '—'}`
  }
  if (r.类型 === '人工领取') {
    return `领取人 ${p.领取人 ?? r.操作人 ?? '—'}，领取时间 ${p.领取时间 ?? r.创建时间}`
  }
  if (r.类型 === '人工复核') {
    const cross = (p.重估结果单核对 ?? {}) as Record<string, unknown>
    return `复核提交；结果单核对：${cross.重估结果单号 ?? '无匹配结果单'}`
  }
  return JSON.stringify(p).slice(0, 80)
}

onMounted(reloadAll)
</script>

<style scoped>
.reeval-layout {
  display: grid;
  grid-template-columns: minmax(360px, 460px) 1fr;
  gap: 16px;
  align-items: start;
}
.reeval-panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 16px;
  margin-bottom: 16px;
}
.reeval-panel h3 {
  margin: 0 0 12px;
  font-size: 17px;
}
.reeval-field {
  display: block;
  margin-bottom: 12px;
}
.reeval-field span {
  display: block;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 4px;
}
.reeval-field input,
.reeval-agent-input,
.reeval-receipt-lookup input {
  width: 100%;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px 10px;
  font: inherit;
}
.reeval-candidate-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  color: var(--muted);
  margin: 8px 0;
}
.reeval-sep {
  margin: 0 6px;
}
.reeval-candidate-scroll {
  max-height: 380px;
  overflow-y: auto;
}
.reeval-candidate-scroll .data-table th,
.reeval-candidate-scroll .data-table td {
  padding: 7px 8px;
  font-size: 12px;
}
.reeval-text-cell {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.reeval-create-btn {
  width: 100%;
  margin-top: 12px;
}
.reeval-notice {
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 13px;
  margin: 0 0 12px;
}
.reeval-notice.ok {
  background: #e7f4ec;
  color: #166534;
  border: 1px solid #b7e0c6;
}
.reeval-notice.error {
  background: #fdecea;
  color: #b42318;
  border: 1px solid #f5c2c0;
}
.reeval-batch-cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}
.reeval-batch-card {
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  background: #fbfdfb;
}
.reeval-batch-card.active {
  border-color: var(--brand);
  box-shadow: 0 0 0 2px rgb(23 88 73 / 12%);
}
.reeval-batch-card-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.reeval-batch-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 8px;
}
.reeval-progress {
  height: 6px;
  background: #e6ede7;
  border-radius: 999px;
  overflow: hidden;
  margin-bottom: 8px;
}
.reeval-progress-bar {
  height: 100%;
  background: var(--brand);
  transition: width 0.3s;
}
.reeval-batch-counts {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 6px;
}
.reeval-batch-counts .ok { color: #166534; }
.reeval-batch-counts .warn { color: #b45309; }
.reeval-batch-counts .conflict { color: #b42318; }
.reeval-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  background: #eef2f0;
  color: #50665e;
  white-space: nowrap;
}
.badge-pending { background: #eef2f0; color: #50665e; }
.badge-running { background: #e0ecff; color: #1d4ed8; }
.badge-done { background: #e7f4ec; color: #166534; }
.badge-claimed { background: #fdecea; color: #b42318; }
.badge-closed { background: #f1f2f4; color: #667085; }
.badge-open { background: #e7f4ec; color: #166534; }
.reeval-workspace-head {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.reeval-workspace-head h3 {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0 0 6px;
}
.reeval-agent-input {
  width: 120px;
  min-height: 40px;
}
.reeval-tabs {
  display: flex;
  gap: 6px;
  border-bottom: 1px solid var(--border);
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.reeval-tab {
  border: none;
  background: none;
  padding: 8px 14px;
  cursor: pointer;
  font: inherit;
  color: var(--muted);
  border-bottom: 2px solid transparent;
  min-height: auto;
}
.reeval-tab.active {
  color: var(--brand);
  border-bottom-color: var(--brand);
  font-weight: 700;
}
.reeval-muted {
  color: var(--muted);
  font-size: 12px;
}
.reeval-conflict-text {
  color: #b42318;
  font-size: 12px;
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.delta-up { color: #166534; font-variant-numeric: tabular-nums; }
.delta-down { color: #b42318; font-variant-numeric: tabular-nums; }
.reeval-receipt-lookup {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}
.reeval-receipt-lookup input {
  max-width: 280px;
}
.reeval-placeholder {
  color: var(--muted);
  text-align: center;
  padding: 32px 16px;
}
@media (max-width: 1100px) {
  .reeval-layout {
    grid-template-columns: 1fr;
  }
}
</style>
