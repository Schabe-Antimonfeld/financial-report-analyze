<script setup>
import { ref, computed, onMounted, nextTick } from 'vue'
import * as echarts from 'echarts' // 引入 echarts
import FilterPanel from './components/FilterPanel.vue'
import TrendChart from './components/TrendChart.vue'
import {
  fetchTrends,
  fetchOpinionDetail,
  fetchEvidenceDocument,
  fetchHealth,
} from './api'

// 假数据开关由 .env.local 的 VITE_USE_MOCK 控制
const useMock = import.meta.env.VITE_USE_MOCK === 'true' 

const loading = ref(false)
const errorMsg = ref('')
const points = ref([])
const chartType = ref('stack')

const VOTE_TYPES = [
  { key: 'bullish', label: '看涨', color: '#ef4444' },
  { key: 'bearish', label: '看空', color: '#22c55e' },
  { key: 'range', label: '震荡', color: '#f59e0b' },
  { key: 'mixed', label: '方向分歧', color: '#64748b' },
  { key: 'none', label: '未明确', color: '#cbd5e1' },
]

const totalVotes = computed(() => points.value.reduce((sum, point) => sum + point.votes.length, 0))

// 弹窗相关状态
const showModal = ref(false)
const selectedDate = ref('')
const selectedVotes = ref([])
const pieChartEl = ref(null)
let pieChart = null
let modalRequest = 0

const directionLabel = (direction) => VOTE_TYPES.find((type) => type.key === direction)?.label || '未明确'

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** 后端并发信号量打满时返回 429（detail="查询繁忙，请稍后重试"），退避后重试 */
async function withRetry(fn, times = 2) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fn()
    } catch (e) {
      if (e?.status !== 429 || attempt >= times) throw e
      await sleep(800 * (attempt + 1))
    }
  }
}

/** 限制并发地跑一批任务；单条失败只记日志，不影响其他条 */
async function mapLimit(list, limit, worker) {
  const queue = [...list]
  const run = async () => {
    while (queue.length) {
      const item = queue.shift()
      try {
        await worker(item)
      } catch (e) {
        console.warn('[明细补全失败]', item?.id, e?.message)
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(limit, queue.length) }, run))
}

/**
 * /opinion-trends 是按（日期 × 期限定义）出点的，
 * 没限定 period_definition 时同一天会有多行，这里合并成一根柱子。
 */
function mergeByDate(rows) {
  const byDate = new Map()
  for (const row of rows) {
    if (!Array.isArray(row.votes)) throw new Error('后端未返回机构投票，请更新并重启后端')
    const slot = byDate.get(row.date) || { date: row.date, votes: [] }
    slot.votes.push(...row.votes)
    for (const vote of row.votes) {
      slot[vote.direction] = (slot[vote.direction] ?? 0) + 1
    }
    byDate.set(row.date, slot)
  }
  return [...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : 1))
}

async function load(params) {
  if (showModal.value) closeModal()
  loading.value = true
  errorMsg.value = ''
  points.value = []

  if (useMock) {
    setTimeout(() => {
      const start = new Date(params.from_date);
      const end = new Date(params.to_date);
      const tempPoints = [];
      for (let d = new Date(start); d <= end; d.setDate(d.getDate() + 1)) {
        const dateStr = d.toISOString().slice(0, 10);
        const votes = VOTE_TYPES.flatMap(({ key }) => Array.from(
          { length: Math.floor(Math.random() * 8) + 1 },
          () => ({ direction: key, opinion_ids: [] }),
        ))
        tempPoints.push({ date: dateStr, votes })
      }
      points.value = mergeByDate(tempPoints)
      loading.value = false;
    }, 500);
    return; 
  }
  // 真实请求：趋势接口
  try {
    // 只挑 /opinion-trends 认识的参数，多传会 422
    const query = {
      product_id: params.product_id,
      period_key: params.period_key,
      from_date: params.from_date,
      to_date: params.to_date,
    }
    if (params.contract) query.contract = params.contract
    if (params.source) query.source = params.source
    if (params.period_definition) query.period_definition = params.period_definition

    const res = await fetchTrends(query)
    points.value = mergeByDate(res?.points || [])
  } catch (e) {
    errorMsg.value = e?.message || '查询失败'
    points.value = []
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  try {
    const health = await fetchHealth()
    if (health?.database !== 'ok') console.warn('数据库状态:', health)
  } catch (e) {}
})

// ================= 核心新增：点击柱子触发的逻辑 =================
async function handleChartClick(date) {
  const point = points.value.find((item) => item.date === date)
  if (!point) return
  const request = ++modalRequest
  selectedDate.value = date
  selectedVotes.value = point.votes.map((vote) => ({
    ...vote,
    opinions: vote.opinion_ids.map((id) => ({ id })),
    loading: false,
    loaded: false,
  }))
  showModal.value = true

  // 渲染圆环图
  await nextTick()
  if (request !== modalRequest || !pieChartEl.value) return
  if (!pieChart) {
    pieChart = echarts.init(pieChartEl.value)
  }
  
  const slices = VOTE_TYPES.map(({ key, label, color }) => ({
    value: point[key] ?? 0, name: label, itemStyle: { color },
  })).filter((slice) => slice.value > 0)
  const pieTotal = slices.reduce((sum, s) => sum + s.value, 0)

  pieChart.setOption({
    tooltip: { trigger: 'item' },
    legend: { bottom: '0%' },
    title: pieTotal
      ? undefined
      : {
          text: '无明确方向的观点',
          left: 'center',
          top: 'middle',
          textStyle: { color: '#9ca3af', fontSize: 14, fontWeight: 'normal' },
        },
    series: [
      {
        name: '机构投票',
        type: 'pie',
        radius: ['50%', '70%'], // 圆环
        avoidLabelOverlap: false,
        itemStyle: { borderRadius: 10, borderColor: '#fff', borderWidth: 2 },
        label: { show: false, position: 'center' },
        emphasis: {
          label: { show: true, fontSize: 20, fontWeight: 'bold' }
        },
        labelLine: { show: false },
        data: slices,
      }
    ]
  }, { notMerge: true })
}

async function loadVoteDetails(vote, event) {
  if (!event.target.open || vote.loading || vote.loaded) return
  const request = modalRequest
  vote.loading = true
  await mapLimit(vote.opinions, 2, async (op) => {
    if (request !== modalRequest) return
    let detail
    try {
      detail = await withRetry(() => fetchOpinionDetail(op.id))
    } catch (e) {
      if (request === modalRequest) op.detailError = e?.message || '明细加载失败'
      return
    }
    if (request !== modalRequest) return
    const evidences = detail?.evidence || []
    const evidence = evidences.find((e) => e.kind === 'outlook') || evidences[0]
    op.content = detail?.outlook_text || evidence?.quote || detail?.title || '（该机构未给出明确文字观点）'
    op.quote = evidence?.quote || ''
    op.headingPath = evidence?.location?.heading_path || []
    op.direction = detail?.direction
    op.contract = detail?.contract
    op.periodText = detail?.period_text
    if (evidence?.id) op.evidenceId = evidence.id
  })
  if (request === modalRequest) {
    vote.loading = false
    vote.loaded = true
  }
}

/**
 * Open the tab during the click so the browser allows it while the authorized request loads.
 */
async function openEvidence(op) {
  op.docError = ''
  const preview = window.open('about:blank', '_blank')
  if (!preview) {
    op.docError = '浏览器拦截了新标签页，请允许本站打开弹出窗口'
    return
  }
  preview.opener = null
  const page = preview.document
  page.title = '查看原文'
  page.body.textContent = '加载原文…'
  op.docLoading = true
  try {
    const res = await withRetry(() => fetchEvidenceDocument(op.evidenceId))
    if (preview.closed || page.defaultView !== preview) return
    const blob = res.data
    const mime = blob.type.split(';')[0].trim()
    const path = decodeURIComponent(res.headers['x-evidence-path'] || '')
    const name = path.split('/').pop() || '查看原文'
    page.title = name
    page.body.style.margin = '0'

    const viewer = page.createElement(mime === 'image/png' ? 'img' : 'iframe')
    if (mime === 'image/png') {
      viewer.alt = name
      viewer.style.maxWidth = '100%'
    } else {
      viewer.title = name
      viewer.style.cssText = 'display:block;width:100%;height:100vh;border:0'
      if (mime !== 'application/pdf') viewer.setAttribute('sandbox', '')
    }
    viewer.referrerPolicy = 'no-referrer'
    const urls = preview.URL
    const url = urls.createObjectURL(blob)
    preview.addEventListener('pagehide', () => urls.revokeObjectURL(url), { once: true })
    viewer.src = url
    page.body.replaceChildren(viewer)
  } catch (e) {
    op.docError = e?.message || '原文加载失败'
    if (!preview.closed && page.defaultView === preview) page.body.textContent = op.docError
  } finally {
    op.docLoading = false
  }
}

function closeModal() {
  modalRequest += 1
  showModal.value = false
  if (pieChart) {
    pieChart.dispose()
    pieChart = null
  }
}
</script>

<template>
  <div class="layout">
    <FilterPanel :loading="loading" :mock="useMock" @apply="load" />
    
    <main class="content">
      <header class="topbar">
        <h1>期货公司观点分布</h1>
        <div class="controls">
          <label><input type="radio" value="stack" v-model="chartType" /> 堆叠</label>
          <label><input type="radio" value="group" v-model="chartType" /> 分组</label>
          <span class="count" v-if="totalVotes">机构投票 {{ totalVotes }} 票</span>
        </div>
      </header>
      
      <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
      
      <section class="chart-wrap" v-if="points.length">
        <!-- 监听 chart-click 事件 -->
        <TrendChart :data="points" :chart-type="chartType" :series="VOTE_TYPES" @chart-click="handleChartClick" />
      </section>
      <section v-else class="empty">
        {{ loading ? '加载中…' : '暂无数据，请在左侧选择条件并点击查询' }}
      </section>
    </main>

    <!-- 弹窗遮罩层 -->
    <div v-if="showModal" class="modal-overlay" @click.self="closeModal">
      <div class="modal-content">
        <header class="modal-header">
          <h2>
            {{ selectedDate }} 观点明细
            <small class="vote-total">{{ selectedVotes.length }} 票</small>
          </h2>
          <button class="close-btn" @click="closeModal">×</button>
        </header>
        
        <div class="modal-body">
          <!-- 左侧圆环图 -->
          <div class="pie-container">
            <h3>方向分布</h3>
            <div ref="pieChartEl" class="pie-chart"></div>
          </div>
          
          <!-- 右侧公司列表 -->
          <div class="list-container">
            <h3>机构观点</h3>
            <div v-if="selectedVotes.length" :key="selectedDate" class="opinion-list">
              <details v-for="(vote, index) in selectedVotes" :key="vote.opinion_ids[0] ?? index"
                class="opinion-item" :data-direction="vote.direction" @toggle="loadVoteDetails(vote, $event)">
                <summary class="op-header">
                  <strong>{{ vote.institution || (useMock ? '示例机构' : '未署名机构') }}</strong>
                  <span :class="['tag', vote.direction]">{{ directionLabel(vote.direction) }}</span>
                  <span v-if="vote.period_definition" class="meta">{{ vote.period_definition }}</span>
                  <span v-if="vote.opinions.length" class="meta">{{ vote.opinions.length }} 条观点</span>
                </summary>
                <p v-if="vote.loading" class="meta">加载中…</p>
                <div v-for="op in vote.opinions" :key="op.id" class="op-record">
                  <p v-if="op.detailError" class="op-error">{{ op.detailError }}</p>
                  <template v-if="op.content">
                    <p class="meta">
                      原始观点 · {{ directionLabel(op.direction) }}
                      <span v-if="op.contract"> · {{ op.contract }}</span>
                      <span v-if="op.periodText"> · {{ op.periodText }}</span>
                    </p>
                    <p class="op-content">{{ op.content }}</p>
                    <p v-if="op.quote && op.quote !== op.content" class="op-quote">证据：{{ op.quote }}</p>
                    <p v-if="op.headingPath?.length" class="op-path">出处：{{ op.headingPath.join(' › ') }}</p>
                    <div v-if="op.evidenceId" class="op-actions">
                      <button class="op-link" title="在新标签页打开" :disabled="op.docLoading" @click="openEvidence(op)">
                        {{ op.docLoading ? '加载原文…' : '查看原文 ↗' }}
                      </button>
                    </div>
                    <p v-if="op.docError" class="op-error">{{ op.docError }}</p>
                  </template>
                </div>
              </details>
            </div>
            <p v-else class="empty-text">当天暂无明细</p>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style>
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, "PingFang SC", sans-serif; background: #f7f8fa; }
.layout { display: flex; height: 100vh; }
.content { flex: 1; display: flex; flex-direction: column; padding: 16px 24px; overflow: hidden; }
.topbar { display: flex; justify-content: space-between; align-items: center; }
h1 { font-size: 20px; margin: 0; }
.controls { display: flex; align-items: center; gap: 16px; font-size: 13px; color: #555; }
.count { color: #2563eb; font-weight: bold; }
.chart-wrap { flex: 1; margin-top: 16px; background: #fff; border-radius: 8px; padding: 8px; min-height: 0; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }
.empty { flex: 1; display: flex; align-items: center; justify-content: center; color: #999; }
.error { color: #dc2626; font-size: 14px; background: #fee2e2; padding: 10px; border-radius: 6px; }
/* ====== 弹窗相关样式 ====== */
.modal-overlay {
  position: fixed;
  top: 0; left: 0; right: 0; bottom: 0;
  background: rgba(0, 0, 0, 0.4);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
}

.modal-content {
  background: #fff;
  width: 800px;
  max-width: 90vw;
  border-radius: 12px;
  box-shadow: 0 10px 30px rgba(0,0,0,0.1);
  display: flex;
  flex-direction: column;
  max-height: 85vh;
  overflow: hidden;
}

.modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 16px 24px;
  border-bottom: 1px solid #eee;
}

.modal-header h2 { font-size: 18px; margin: 0; color: #333; }

.close-btn {
  background: none;
  border: none;
  font-size: 24px;
  color: #999;
  cursor: pointer;
}
.close-btn:hover { color: #333; }

.modal-body {
  display: flex;
  flex: 1;
  overflow: hidden;
}

/* 左侧圆环图区域 */
.pie-container {
  width: 350px;
  border-right: 1px solid #eee;
  padding: 20px;
  display: flex;
  flex-direction: column;
}
.pie-container h3 { margin: 0 0 16px; font-size: 15px; color: #666; }
.pie-chart { flex: 1; min-height: 250px; }

/* 右侧列表区域 */
.list-container {
  flex: 1;
  padding: 20px;
  display: flex;
  flex-direction: column;
  overflow-y: auto;
}
.list-container h3 { margin: 0 0 16px; font-size: 15px; color: #666; }

.opinion-list {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.opinion-item {
  padding: 16px;
  background: #f9fafb;
  border-radius: 8px;
  border: 1px solid #f3f4f6;
}

.op-header {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
}

.op-header strong { font-size: 15px; color: #333; }
.op-record:not(:empty) { margin-top: 8px; padding-top: 8px; border-top: 1px solid #e5e7eb; }

.tag {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 4px;
  color: #fff;
}
.tag.bullish { background: #ef4444; }
.tag.bearish { background: #22c55e; }
.tag.range { background: #f59e0b; }
.tag.mixed { background: #64748b; }
.tag.none { background: #cbd5e1; color: #334155; }

.meta { font-size: 12px; color: #9ca3af; }
.vote-total { font-size: 12px; font-weight: normal; color: #6b7280; margin-left: 8px; }

.op-quote {
  font-size: 13px;
  color: #6b7280;
  background: #fff;
  border-left: 3px solid #d1d5db;
  padding: 6px 10px;
  margin: 0 0 12px;
  border-radius: 0 4px 4px 0;
}

.op-source {
  background: #fffbeb;
  border: 1px solid #fde68a;
  border-radius: 6px;
  padding: 10px;
  margin-bottom: 12px;
}
.op-source-text { font-size: 13px; color: #78350f; line-height: 1.6; margin: 0 0 6px; }
.op-path { font-size: 12px; color: #a16207; margin: 0 0 8px; }

.op-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.op-error { font-size: 13px; color: #dc2626; margin: 8px 0 0; }

.op-content {
  font-size: 14px;
  color: #555;
  line-height: 1.5;
  margin: 0 0 12px;
}

.op-link {
  font-size: 13px;
  color: #2563eb;
  text-decoration: none;
  /* 现在是个按钮：用 blob 取原文，不能直接用 a[href] 跳转（会丢 Authorization 头） */
  background: none;
  border: none;
  padding: 0;
  font-family: inherit;
  cursor: pointer;
}
.op-link:hover { text-decoration: underline; }
.op-link:disabled { color: #9ca3af; cursor: default; text-decoration: none; }

.empty-text { color: #999; text-align: center; margin-top: 40px; }
</style>
