<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import * as echarts from 'echarts'

const props = defineProps({
  data: { type: Array, default: () => [] },
  chartType: { type: String, default: 'stack' },
})
const chartEl = ref(null)
let chart = null

// 红涨绿跌黄震荡
const COLORS = { bullish: '#ef4444', bearish: '#22c55e', range: '#f59e0b' }

function buildOption(points) {
  const dates = points.map((p) => p.date)
  const series = [
    { name: '看涨', key: 'bullish', color: COLORS.bullish },
    { name: '看空', key: 'bearish', color: COLORS.bearish },
    { name: '震荡', key: 'range', color: COLORS.range },
  ].map((s) => ({
    name: s.name,
    type: 'bar',
    stack: props.chartType === 'stack' ? 'total' : undefined,
    barMaxWidth: 28,
    itemStyle: { color: s.color },
    data: points.map((p) => p[s.key] ?? 0),
  }))

  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 8 },
    grid: { left: 40, right: 20, top: 48, bottom: 40 },
    xAxis: { type: 'category', data: dates, axisLabel: { rotate: dates.length > 15 ? 45 : 0 } },
    yAxis: { type: 'value', name: '观点数', minInterval: 1 },
    series,
  }
}

function render() {
  if (!chart) return
  chart.setOption(buildOption(props.data), { notMerge: true })
}

watch(() => props.data, render, { deep: true })
watch(() => props.chartType, render)

onMounted(async () => {
  await nextTick()
  chart = echarts.init(chartEl.value)
  render()
  window.addEventListener('resize', resize)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', resize)
  chart?.dispose()
})
function resize() { chart?.resize() }
</script>

<template>
  <div ref="chartEl" class="chart"></div>
</template>

<style scoped>
.chart { width: 100%; height: 100%; min-height: 420px; }
</style>