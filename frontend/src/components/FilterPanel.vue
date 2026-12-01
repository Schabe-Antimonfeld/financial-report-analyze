<script setup>
import { reactive, computed } from 'vue'

const props = defineProps({ loading: { type: Boolean, default: false } })
const emit = defineEmits(['apply'])

// 默认值必须是库里真实存在的取值：product_id / period_key 是精确匹配且区分大小写，
// 后端 product_id 用 ascii_bin 排序规则，'RB' 匹配不到 'rb'。
// 当前库里只有 2024-03-01 一天的资料，换成自己的数据后改这两个日期即可。
const DEFAULT_FROM = '2024-03-01'
const DEFAULT_TO = '2024-03-31'

const form = reactive({
  product_id: 'sc',
  period_key: 'unspecified',
  from_date: DEFAULT_FROM,
  to_date: DEFAULT_TO,
  contract: '',
  source: 'rule',
  period_definition: '',
})

const canApply = computed(() => form.product_id && form.period_key && form.from_date && form.to_date)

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
    <label>品种 ID <input v-model.trim="form.product_id" placeholder="如 RB" /></label>
    <label>周期 (period_key) <input v-model.trim="form.period_key" placeholder="如 short" /></label>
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
</style>