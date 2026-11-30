<script setup>
import { ref, onMounted } from 'vue'
import FilterPanel from './components/FilterPanel.vue'
import TrendChart from './components/TrendChart.vue'
import { fetchTrends, fetchOpinions, fetchHealth } from './api'

const loading = ref(false)
const errorMsg = ref('')
const points = ref([])
const chartType = ref('stack')
const opinions = ref([])

async function load(params) {
  loading.value = true
  errorMsg.value = ''
  try {
    const res = await fetchTrends({
      product_id: params.product_id,
      period_key: params.period_key,
      from_date: params.from_date,
      to_date: params.to_date,
      source: params.source,
      contract: params.contract || undefined,
    })
    
    // 兼容处理：如果 FastAPI 返回的字段不是 points，需在这里调整
    // 假设 backend 里 get_trend_points 返回 {"points": [...]} 或直接返回数组
    points.value = res?.points ?? res?.data ?? (Array.isArray(res) ? res : [])

    // 查明细数据
    const list = await fetchOpinions({
      from_date: params.from_date,
      to_date: params.to_date,
      product_id: params.product_id,
      source: params.source,
      contract: params.contract || undefined,
    })
    opinions.value = list?.items ?? list?.data ?? []
  } catch (e) {
    errorMsg.value = e.message
    points.value = []
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  try {
    const health = await fetchHealth()
    if (health?.database !== 'ok') console.warn('数据库状态:', health)
  } catch (e) {
    console.warn('健康检查失败:', e.message)
  }
})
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
          <span class="count" v-if="opinions.length">明细 {{ opinions.length }} 条</span>
        </div>
      </header>
      <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
      <section class="chart-wrap" v-if="points.length">
        <TrendChart :data="points" :chart-type="chartType" />
      </section>
      <section v-else class="empty">
        {{ loading ? '加载中…' : '暂无数据，请在左侧选择条件并点击查询' }}
      </section>
    </main>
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
</style>