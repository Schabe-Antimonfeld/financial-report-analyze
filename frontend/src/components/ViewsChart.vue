<template>
  <div class="chart-area">
    <div class="chart-header">
      <h2>
        {{ title }} 观点分布
        <small v-if="subtitle">{{ subtitle }}</small>
      </h2>
      <div class="legend-tip">
        <span><i class="dot bearish"></i> 看空</span>
        <span><i class="dot bullish"></i> 看涨</span>
        <span><i class="dot sideways"></i> 震荡</span>
      </div>
    </div>

    <div v-if="loading" class="loading-indicator">⏳ 正在从 FastAPI 获取数据...</div>
    <div v-show="!loading" ref="chartRef" class="chart-container"></div>
    <div v-if="!loading && data.length === 0" class="empty-tip">
      😕 暂无符合条件的数据，请调整筛选条件
    </div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick, computed } from 'vue'
import * as echarts from 'echarts'

const props = defineProps({
  data: { type: Array, default: () => [] },  // [{ company, bearish, bullish, sideways }]
  loading: Boolean,
  title: { type: String, default: '' },
  subtitle: { type: String, default: '' },
})

const chartRef = ref(null)
let chartInstance = null

function renderChart() {
  if (!chartRef.value) return
  if (chartInstance) chartInstance.dispose()
  if (props.data.length === 0) return

  chartInstance = echarts.init(chartRef.value)
  const companies = props.data.map(i => i.company)

  chartInstance.setOption({
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: '5%', right: '5%', bottom: '12%', top: '10%', containLabel: true },
    xAxis: {
      type: 'category',
      data: companies,
      axisLabel: { rotate: companies.length > 6 ? 30 : 0, interval: 0 },
    },
    yAxis: { type: 'value', name: '观点数量' },
    series: [
      { name: '看空', type: 'bar', stack: 'total', barWidth: '50%',
        itemStyle: { color: '#e45a5a' }, data: props.data.map(i => i.bearish) },
      { name: '看涨', type: 'bar', stack: 'total', barWidth: '50%',
        itemStyle: { color: '#2e9e6e' }, data: props.data.map(i => i.bullish) },
      { name: '震荡', type: 'bar', stack: 'total', barWidth: '50%',
        itemStyle: { color: '#f5b342', borderRadius: [4,4,0,0] },
        data: props.data.map(i => i.sideways) },
    ],
  })
}

watch(() => props.data, () => nextTick(renderChart), { deep: true })

function handleResize() { chartInstance?.resize() }

onMounted(() => {
  nextTick(renderChart)
  window.addEventListener('resize', handleResize)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', handleResize)
  chartInstance?.dispose()
})
</script>

<style scoped>
/* 把原 HTML 里 .chart-area 和 #chart-container 相关样式搬过来 */
.chart-container { width: 100%; height: 480px; }
/* ... */
</style>