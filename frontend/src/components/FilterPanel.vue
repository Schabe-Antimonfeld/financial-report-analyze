<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { fetchFacets } from '../api'

const props = defineProps({
  loading: { type: Boolean, default: false },
  mock: { type: Boolean, default: false },
})
const emit = defineEmits(['apply'])

const DEFAULT_FROM = '2024-03-01'
const DEFAULT_TO = '2024-03-31'

const MOCK_FACETS = {
  products: [
    { value: 'sc', label: '原油' },
    { value: 'au', label: '黄金' },
    { value: 'cu', label: '铜' },
  ],
  periods: [
    { value: 'unspecified', label: '未指定' },
    { value: 'intraday', label: '日内' },
    { value: 'short_term', label: '短期' },
    { value: 'medium_term', label: '中期' },
    { value: 'long_term', label: '长期' },
  ],
}

const form = reactive({
  product_id: 'sc',
  period_key: 'unspecified',
  from_date: DEFAULT_FROM,
  to_date: DEFAULT_TO,
  contract: '',
  source: 'rule',
  period_definition: '',
})

const products = ref([])
const periods = ref([])
const facetsLoading = ref(true)
const facetsError = ref('')

const canApply = computed(() => (
  !facetsLoading.value && !facetsError.value
  && form.product_id && form.period_key && form.from_date && form.to_date
))

async function loadFacets() {
  facetsLoading.value = true
  facetsError.value = ''
  try {
    const facets = props.mock ? MOCK_FACETS : await fetchFacets()
    products.value = facets.products
    periods.value = facets.periods
    if (!products.value.some((option) => option.value === form.product_id)) {
      form.product_id = products.value[0]?.value || ''
    }
    if (!periods.value.some((option) => option.value === form.period_key)) {
      form.period_key = periods.value[0]?.value || ''
    }
  } catch (error) {
    facetsError.value = error?.message || '筛选选项加载失败'
  } finally {
    facetsLoading.value = false
  }
}

onMounted(loadFacets)

function apply() {
  if (!canApply.value) return
  const params = {}
  Object.entries(form).forEach(([k, v]) => {
    if (v !== '') params[k] = v
  })
  emit('apply', params)
}
</script>

<template>
  <aside class="filter-panel">
    <h2>筛选条件</h2>
    <label>
      品种
      <select v-model="form.product_id" :disabled="facetsLoading || !products.length">
        <option v-if="!products.length" value="">{{ facetsLoading ? '加载中…' : '暂无品种' }}</option>
        <option v-for="option in products" :key="option.value" :value="option.value">
          {{ option.label }} ({{ option.value }})
        </option>
      </select>
    </label>
    <label>
      周期
      <select v-model="form.period_key" :disabled="facetsLoading || !periods.length">
        <option v-if="!periods.length" value="">{{ facetsLoading ? '加载中…' : '暂无周期' }}</option>
        <option v-for="option in periods" :key="option.value" :value="option.value">
          {{ option.label }} ({{ option.value }})
        </option>
      </select>
    </label>
    <div v-if="facetsError" class="facets-error" role="alert">
      <span>{{ facetsError }}</span>
      <button type="button" @click="loadFacets">重试</button>
    </div>
    <label>合约 (可选) <input v-model.trim="form.contract" placeholder="如 RB2510" /></label>
    <label>
      来源
      <select v-model="form.source">
        <option value="rule">规则 (rule)</option>
        <option value="llm">大模型 (llm)</option>
      </select>
    </label>
    <label>开始日期 <input v-model="form.from_date" type="date" /></label>
    <label>结束日期 <input v-model="form.to_date" type="date" /></label>
    <button :disabled="!canApply || props.loading" @click="apply">
      {{ props.loading ? '查询中…' : '查询' }}
    </button>
  </aside>
</template>

<style scoped>
.filter-panel { width: 260px; flex-shrink: 0; padding: 16px; background: #fff; border-right: 1px solid #eee; display: flex; flex-direction: column; gap: 12px; overflow-y: auto; }
h2 { font-size: 16px; margin: 0 0 4px; }
label { display: flex; flex-direction: column; font-size: 13px; color: #555; gap: 4px; }
input, select { padding: 6px 8px; border: 1px solid #ddd; border-radius: 6px; font-size: 14px; }
button { margin-top: 8px; padding: 10px; background: #2563eb; color: #fff; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; }
button:disabled { background: #9ca3af; cursor: not-allowed; }
.facets-error { color: #b91c1c; font-size: 13px; }
.facets-error button { display: block; }
</style>
