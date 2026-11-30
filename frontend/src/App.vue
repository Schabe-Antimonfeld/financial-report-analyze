<template>
  <div id="app">
    <FilterPanel
      v-model="filters"
      :companies="companies"
      :loading="loading"
      :error="error"
      @apply="fetchData"
    />
    <ViewsChart
      :data="chartData"
      :loading="loading"
      :title="filters.variety"
      :subtitle="subtitleText"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import FilterPanel from './components/FilterPanel.vue'
import ViewsChart from './components/ViewsChart.vue'
import { fetchViews, fetchCompanies } from './api_self_test/views.js'

const filters = reactive({
  variety: '螺纹钢',
  company: 'all',
  view: 'all',
})

const companies = ref([])
const chartData = ref([])
const loading = ref(false)
const error = ref('')

const subtitleText = computed(() => {
  const parts = []
  if (filters.company !== 'all') parts.push(filters.company)
  if (filters.view !== 'all') parts.push(filters.view)
  return parts.join(' · ')
})

async function fetchData() {
  loading.value = true
  error.value = ''
  try {
    chartData.value = await fetchViews(filters)
  } catch (e) {
    error.value = e.message || '请求失败'
    chartData.value = []
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  try {
    companies.value = await fetchCompanies()
  } catch {
    companies.value = ['永安期货', '中信期货', '国泰君安', '银河期货', '海通期货', '华泰期货', '广发期货', '申银万国']
  }
  fetchData()
})
</script>

<style>
/* 把原 HTML 里 body、#app 的全局样式搬过来 */
</style>