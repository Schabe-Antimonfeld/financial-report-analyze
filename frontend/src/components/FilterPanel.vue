<template>
  <aside class="filter-panel">
    <h3><i>🔍</i> 筛选条件</h3>

    <div class="filter-group">
      <label>📦 期货品种</label>
      <select v-model="localVariety" @change="emitChange">
        <option v-for="v in varieties" :key="v" :value="v">{{ v }}</option>
      </select>
    </div>

    <div class="filter-group">
      <label>🏢 期货公司</label>
      <select v-model="localCompany" @change="emitChange">
        <option value="all">全部公司</option>
        <option v-for="c in companies" :key="c" :value="c">{{ c }}</option>
      </select>
    </div>

    <div class="filter-group">
      <label>⚖️ 观点类型</label>
      <select v-model="localView" @change="emitChange">
        <option value="all">全部观点</option>
        <option value="看涨">看涨</option>
        <option value="看空">看空</option>
        <option value="震荡">震荡</option>
      </select>
    </div>

    <button class="btn" @click="$emit('apply')" :disabled="loading">
      <span>{{ loading ? '⏳' : '📊' }}</span>
      {{ loading ? '请求中...' : '应用筛选' }}
    </button>

    <div class="status-badge">
      <span>📡 参数</span>
      <span>{{ paramsPreview }}</span>
    </div>

    <div v-if="error" class="error-message">⚠️ {{ error }}</div>
  </aside>
</template>

<script setup>
import { ref, computed } from 'vue'

const props = defineProps({
  companies: { type: Array, default: () => [] },
  varieties: { type: Array, default: () => ['螺纹钢', '沪铜', '豆粕', '原油', '黄金'] },
  loading: Boolean,
  error: String,
  modelValue: {  // { variety, company, view }
    type: Object,
    required: true,
  },
})

const emit = defineEmits(['update:modelValue', 'apply'])

// 用 computed 双向绑定 modelValue
const localVariety = computed({
  get: () => props.modelValue.variety,
  set: (v) => emit('update:modelValue', { ...props.modelValue, variety: v }),
})
const localCompany = computed({
  get: () => props.modelValue.company,
  set: (v) => emit('update:modelValue', { ...props.modelValue, company: v }),
})
const localView = computed({
  get: () => props.modelValue.view,
  set: (v) => emit('update:modelValue', { ...props.modelValue, view: v }),
})

const paramsPreview = computed(() => {
  const p = {
    variety: localVariety.value,
    company: localCompany.value === 'all' ? undefined : localCompany.value,
    view: localView.value === 'all' ? undefined : localView.value,
  }
  return JSON.stringify(p)
})

function emitChange() {
  // 选择变化时可以不做任何事，等用户点"应用筛选"
}
</script>

<style scoped>
/* 把原 HTML 里 .filter-panel 相关样式搬过来即可 */
/* ... */
</style>