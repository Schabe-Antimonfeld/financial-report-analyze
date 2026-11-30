<script setup>
import { ref, computed, onMounted, nextTick } from 'vue'
import * as echarts from 'echarts' // 引入 echarts
import FilterPanel from './components/FilterPanel.vue'
import TrendChart from './components/TrendChart.vue'
import {
  fetchTrends,
  fetchOpinions,
  fetchOpinionDetail,
  fetchEvidenceDocument,
  fetchHealth,
} from './api'

// 假数据开关由 .env.local 的 VITE_USE_MOCK 控制
const useMock = import.meta.env.VITE_USE_MOCK === 'true' 

const loading = ref(false)
const detailLoading = ref(false)
const errorMsg = ref('')
const points = ref([])
const chartType = ref('stack')

// 左侧当前生效的筛选条件；弹窗查明细时必须复用同一套，否则圆环和柱子对不上
const currentParams = ref({})
// 弹窗里因 review_state === 'review' 被排除的条数（/opinion-trends 本来就不统计这部分）
const excludedReview = ref(0)

const totalOpinions = computed(() =>
  points.value.reduce(
    (sum, p) => sum + (p.bullish || 0) + (p.bearish || 0) + (p.range || 0),
    0
  )
)

// 弹窗相关状态
const showModal = ref(false)
const selectedDate = ref('')
const selectedDayOpinions = ref([])
const pieChartEl = ref(null)
let pieChart = null

const DIRECTION_LABEL = { bullish: '看涨', bearish: '看空', range: '震荡', none: '未明确' }
const directionLabel = (d) => DIRECTION_LABEL[d] || '未明确'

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
    const slot = byDate.get(row.date) || { date: row.date, bullish: 0, bearish: 0, range: 0 }
    slot.bullish += row.bullish_count || 0
    slot.bearish += row.bearish_count || 0
    slot.range += row.range_count || 0
    byDate.set(row.date, slot)
  }
  return [...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : 1))
}

/**
 * 复刻 /opinion-trends 的投票口径，否则圆环和柱子数字对不上。
 * 后端按（日期, 期限定义, 机构）分桶：桶里每个报告组投一票，同一机构当天
 * 出现多个方向就算"分歧"，只有 conditional/scenario 的算"未明确"。
 * 报告组信息前端拿不到，这里用「机构 + 期限定义」近似同一个桶。
 */
function summarizeVotes(list) {
  const buckets = new Map()
  for (const op of list) {
    const key = `${op.institution}|${op.periodDefinition}`
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(op)
  }

  const summary = { bullish: 0, bearish: 0, range: 0, mixed: 0, unresolved: 0 }
  for (const rows of buckets.values()) {
    // 只有 unconditional 参与投票；同一报告里产品级观点优先于合约级
    const voting = rows.filter((r) => r.statementType === 'unconditional')
    const productLevel = voting.filter((r) => !r.contract)
    const pool = productLevel.length ? productLevel : voting
    const directions = new Set(
      pool.map((r) => r.direction).filter((d) => d === 'bullish' || d === 'bearish' || d === 'range')
    )

    if (directions.size === 1) summary[[...directions][0]] += 1
    else if (directions.size > 1) summary.mixed += 1
    else summary.unresolved += 1
  }
  return summary
}

async function load(params) {
  loading.value = true
  errorMsg.value = ''
  currentParams.value = { ...params } // 记住筛选条件，弹窗查明细时复用

  if (useMock) {
    setTimeout(() => {
      const start = new Date(params.from_date);
      const end = new Date(params.to_date);
      const tempPoints = [];
      for (let d = new Date(start); d <= end; d.setDate(d.getDate() + 1)) {
        const dateStr = d.toISOString().slice(0, 10);
        tempPoints.push({
          date: dateStr,
          bullish: Math.floor(Math.random() * 15) + 5,
          bearish: Math.floor(Math.random() * 10) + 2,
          range: Math.floor(Math.random() * 8) + 3,
        });
      }
      points.value = tempPoints;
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
  selectedDate.value = date
  showModal.value = true
  
  if (useMock) {
    // 1. 从图表的数据源 (points) 中找出点击那一天的统计数据
    const clickedDayData = points.value.find(p => p.date === date)
    
    if (!clickedDayData) return

    // 2. 根据这天的统计数量（比如 看涨12，看空5，震荡8），动态生成假明细
    const mockList = []
    let id = 1
    const institutions = ['永安期货', '中信期货', '国泰君安', '银河期货', '海通期货', '华泰期货', '南华期货', '方正中期']
    
    // 循环生成看涨
    for(let i = 0; i < clickedDayData.bullish; i++) {
      mockList.push({
        id: id++,
        institution: institutions[Math.floor(Math.random() * institutions.length)],
        direction: 'bullish',
        statementType: 'unconditional',
        contract: null,
        periodDefinition: '',
        content: '宏观预期向好，基本面支撑较强，建议逢低做多。',
        url: 'http://example.com/report/' + date
      })
    }
    // 循环生成看空
    for(let i = 0; i < clickedDayData.bearish; i++) {
      mockList.push({
        id: id++,
        institution: institutions[Math.floor(Math.random() * institutions.length)],
        direction: 'bearish',
        statementType: 'unconditional',
        contract: null,
        periodDefinition: '',
        content: '库存累积超预期，下游需求疲软，短期存在回调压力。',
        url: 'http://example.com/report/' + date
      })
    }
    // 循环生成震荡
    for(let i = 0; i < clickedDayData.range; i++) {
      mockList.push({
        id: id++,
        institution: institutions[Math.floor(Math.random() * institutions.length)],
        direction: 'range',
        statementType: 'unconditional',
        contract: null,
        periodDefinition: '',
        content: '多空交织，缺乏明显驱动，维持区间震荡格局。',
        url: 'http://example.com/report/' + date
      })
    }

    // 把动态生成的列表赋值给弹窗
    selectedDayOpinions.value = mockList

  } else {
    // 真实后端：先取"这一天的明细列表"，再补齐详情与证据
    detailLoading.value = true
    selectedDayOpinions.value = []
    excludedReview.value = 0
    try {
      const { all, visible } = await fetchDayOpinions(date)
      selectedDayOpinions.value = visible
      excludedReview.value = all.length - visible.length
      // 必须传 .value（响应式代理）：直接改 visible 里的原始对象不会触发重渲染，
      // 那样 evidenceId / content 只存在内存里，按钮和正文永远不会出现。
      await hydrateDetails(selectedDayOpinions.value)
    } catch (e) {
      errorMsg.value = e?.message || '明细加载失败'
      selectedDayOpinions.value = []
    } finally {
      detailLoading.value = false
    }
  }

  // 渲染圆环图
  await nextTick()
  if (!pieChart) {
    pieChart = echarts.init(pieChartEl.value)
  }
  
  // 与 /opinion-trends 同口径的机构投票统计
  const votes = summarizeVotes(selectedDayOpinions.value)
  const slices = [
    { value: votes.bullish, name: '看涨', itemStyle: { color: '#ef4444' } },
    { value: votes.bearish, name: '看空', itemStyle: { color: '#22c55e' } },
    { value: votes.range, name: '震荡', itemStyle: { color: '#f59e0b' } },
    { value: votes.mixed, name: '方向分歧', itemStyle: { color: '#94a3b8' } },
    { value: votes.unresolved, name: '未明确', itemStyle: { color: '#cbd5e1' } },
  ].filter((s) => s.value > 0)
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

/**
 * 取"某一天 + 左侧筛选条件"下的全部观点明细。
 * 列表接口一页最多 100 条，用 next_cursor 翻完；并剔除与趋势口径不一致的待复核观点。
 */
async function fetchDayOpinions(date) {
  const p = currentParams.value
  const base = { from_date: date, to_date: date, limit: 100 }
  for (const key of ['product_id', 'period_key', 'contract', 'source', 'period_definition']) {
    if (p[key]) base[key] = p[key]
  }

  const all = []
  let cursor = null
  for (let page = 0; page < 5; page++) {
    // 最多 5 页，防止游标异常时死循环
    const res = await withRetry(() => fetchOpinions(cursor ? { ...base, cursor } : base))
    all.push(...(res?.items || []))
    cursor = res?.next_cursor
    if (!cursor) break
  }

  const visible = all
    // /opinion-trends 已经过滤掉 review_state='review'，这里保持一致，否则圆环和柱子对不上
    .filter((row) => row.review_state !== 'review')
    .map((row) => ({
      id: row.id,
      institution: row.institution || '未署名机构',
      direction: row.direction || 'none',
      statementType: row.statement_type || 'none',
      contract: row.contract || null,
      periodDefinition: row.period_definition || '',
      title: row.title || '',
      periodText: row.period_text || '',
      content: row.title || '', // 详情返回后再用 outlook_text / 证据原文覆盖
      quote: '',
      headingPath: [],
      evidenceId: null,
      sourceText: '',
    }))
  return { all, visible }
}

/** 逐条查详情，补上正文观点、证据引用与证据 ID（详情接口才有 outlook_text 和 evidence） */
async function hydrateDetails(list) {
  // 后端 api_max_concurrent 默认 4，这里只用 2 并发 + 429 退避，避免把服务打满
  await mapLimit(list, 2, async (op) => {
    const detail = await withRetry(() => fetchOpinionDetail(op.id))
    const evidences = detail?.evidence || []
    const evidence = evidences.find((e) => e.kind === 'outlook') || evidences[0]
    op.content = detail?.outlook_text || evidence?.quote || op.title || '（该机构未给出明确文字观点）'
    op.quote = evidence?.quote || ''
    op.headingPath = evidence?.location?.heading_path || []
    op.periodText = detail?.period_text || op.periodText
    if (evidence?.id) op.evidenceId = evidence.id
  })
}

/** 弹窗里展开的原文 Blob URL，关闭弹窗时必须统一回收 */
const docUrls = new Set()

function formatBytes(bytes) {
  if (!bytes) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** 没拿到 evidenceId 时再查一次详情兜底 */
async function ensureEvidenceId(op) {
  if (op.evidenceId) return op.evidenceId
  const detail = await withRetry(() => fetchOpinionDetail(op.id))
  const evidences = detail?.evidence || []
  const evidence = evidences.find((e) => e.kind === 'outlook') || evidences[0]
  if (!evidence?.id) return null
  op.evidenceId = evidence.id
  return evidence.id
}

/**
 * 查看原文：取回**整份原始文件**（不是那一句摘录），在卡片里用 iframe 展开。
 * 不能用 <a href> 直接跳后端地址——那种请求带不上 Authorization 头，会 401。
 * HTML 用 sandbox 隔离（防执行原文里的脚本）；PDF/PNG 交给浏览器自带查看器。
 */
async function openEvidence(op) {
  // 已经展开 → 收起
  if (op.docUrl) {
    URL.revokeObjectURL(op.docUrl)
    docUrls.delete(op.docUrl)
    op.docUrl = ''
    return
  }
  op.docError = ''
  op.docLoading = true
  try {
    const evidenceId = await ensureEvidenceId(op)
    if (!evidenceId) {
      op.docError = '该观点没有可回查的证据'
      return
    }
    const res = await withRetry(() => fetchEvidenceDocument(evidenceId))
    const blob = res.data
    op.docFormat = (blob?.type || '').includes('pdf') ? 'pdf' : (blob?.type || '').includes('png') ? 'png' : 'html'
    op.docPath = decodeURIComponent(res.headers['x-evidence-path'] || '')
    op.docBytes = Number(res.headers['x-evidence-bytes'] || blob?.size || 0)
    op.docUrl = URL.createObjectURL(blob)
    docUrls.add(op.docUrl)
  } catch (e) {
    op.docError = e?.message || '原文加载失败'
  } finally {
    op.docLoading = false
  }
}

// 弹窗关闭时销毁图表并回收原文 URL，防止内存泄漏
function closeModal() {
  showModal.value = false
  for (const url of docUrls) URL.revokeObjectURL(url)
  docUrls.clear()
  if (pieChart) {
    pieChart.dispose()
    pieChart = null
  }
}
</script>

<template>
  <div class="layout">
    <FilterPanel :loading="loading" @apply="load" />
    
    <main class="content">
      <header class="topbar">
        <h1>期货公司观点分布</h1>
        <div class="controls">
          <label><input type="radio" value="stack" v-model="chartType" /> 堆叠</label>
          <label><input type="radio" value="group" v-model="chartType" /> 分组</label>
          <span class="count" v-if="totalOpinions">样本 {{ totalOpinions }} 条</span>
        </div>
      </header>
      
      <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
      
      <section class="chart-wrap" v-if="points.length">
        <!-- 监听 chart-click 事件 -->
        <TrendChart :data="points" :chart-type="chartType" @chart-click="handleChartClick" />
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
            <small v-if="excludedReview" class="excluded">已排除 {{ excludedReview }} 条待复核</small>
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
            <div class="opinion-list" v-if="selectedDayOpinions.length">
              <div v-for="op in selectedDayOpinions" :key="op.id" class="opinion-item">
                <div class="op-header">
                  <strong>{{ op.institution }}</strong>
                  <span :class="['tag', op.direction]">{{ directionLabel(op.direction) }}</span>
                  <span v-if="op.periodText" class="meta">{{ op.periodText }}</span>
                </div>
                <p class="op-content">{{ op.content }}</p>
                <p v-if="op.quote && op.quote !== op.content" class="op-quote">证据：{{ op.quote }}</p>
                <p v-if="op.headingPath.length" class="op-path">
                  出处：{{ op.headingPath.join(' › ') }}
                </p>
                <div v-if="!useMock" class="op-actions">
                  <button class="op-link" :disabled="op.docLoading" @click="openEvidence(op)">
                    {{ op.docLoading ? '加载原文…' : op.docUrl ? '收起原文' : '查看原文 ↗' }}
                  </button>
                  <span v-if="op.docPath" class="op-docpath">
                    {{ op.docPath }} · {{ formatBytes(op.docBytes) }}
                  </span>
                </div>
                <p v-if="op.docError" class="op-error">{{ op.docError }}</p>
                <iframe
                  v-if="op.docUrl"
                  :src="op.docUrl"
                  :sandbox="op.docFormat === 'html' ? '' : null"
                  class="doc-frame"
                  title="原文"
                ></iframe>
              </div>
            </div>
            <p v-else class="empty-text">{{ detailLoading ? '加载中…' : '当天暂无明细' }}</p>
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
  margin-bottom: 8px;
}

.op-header strong { font-size: 15px; color: #333; }

.tag {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 4px;
  color: #fff;
}
.tag.bullish { background: #ef4444; }
.tag.bearish { background: #22c55e; }
.tag.range { background: #f59e0b; }
.tag.none { background: #9ca3af; }

.meta { font-size: 12px; color: #9ca3af; }
.excluded { font-size: 12px; font-weight: normal; color: #9ca3af; margin-left: 8px; }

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
.op-docpath { font-size: 12px; color: #9ca3af; word-break: break-all; }
.op-error { font-size: 13px; color: #dc2626; margin: 8px 0 0; }

/* 原文阅读区：整份文件渲染在这里 */
.doc-frame {
  width: 100%;
  height: 460px;
  margin-top: 10px;
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  background: #fff;
}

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