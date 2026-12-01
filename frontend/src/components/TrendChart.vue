<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import * as echarts from 'echarts'

const props = defineProps({
  data: { type: Array, default: () => [] },
  chartType: { type: String, default: 'stack' },
  series: { type: Array, required: true },
})

// 1. 定义 emit
const emit = defineEmits(['chart-click'])

const chartEl = ref(null)
let chart = null

function buildOption(points) {
  const dates = points.map((p) => p.date)
  const series = props.series.map(({ key, label, color }) => ({
    name: label,
    type: 'bar',
    stack: props.chartType === 'stack' ? 'total' : undefined,
    barMaxWidth: 28,
    itemStyle: { color },
    data: points.map((p) => p[key] ?? 0),
  }))

  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 8 },
    grid: { left: 40, right: 20, top: 48, bottom: 40 },
    xAxis: { type: 'category', data: dates, axisLabel: { rotate: dates.length > 15 ? 45 : 0 } },
    yAxis: { type: 'value', name: '机构票数', minInterval: 1 },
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
  
  // ======== 2. 重点：绑定点击事件 ========
  chart.on('click', (params) => {
    console.log('图表被点击了，参数：', params) // 看看控制台有没有打印
    // 注意：在堆叠图中，点击空白处或图例也会触发，需要判断 params.componentType
    if (params.componentType === 'series' && params.name) {
      emit('chart-click', params.name)
    }
  })
  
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
