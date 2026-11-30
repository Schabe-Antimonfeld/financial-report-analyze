<script setup>
import { ref, onMounted, nextTick } from 'vue'
import * as echarts from 'echarts' // 引入 echarts
import FilterPanel from './components/FilterPanel.vue'
import TrendChart from './components/TrendChart.vue'
import { fetchTrends, fetchOpinions, fetchHealth } from './api'

const useMock = true; 

const loading = ref(false)
const errorMsg = ref('')
const points = ref([])
const chartType = ref('stack')
const opinions = ref([])

// 弹窗相关状态
const showModal = ref(false)
const selectedDate = ref('')
const selectedDayOpinions = ref([])
const pieChartEl = ref(null)
let pieChart = null

async function load(params) {
  loading.value = true
  errorMsg.value = ''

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
      opinions.value = Array(50).fill({});
      loading.value = false;
    }, 500);
    return; 
  }
  // 真实请求...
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
        content: '多空交织，缺乏明显驱动，维持区间震荡格局。',
        url: 'http://example.com/report/' + date
      })
    }

    // 把动态生成的列表赋值给弹窗
    selectedDayOpinions.value = mockList

  } else {
    // TODO: 等真实后端准备好后，在这里请求后端接口
    // const res = await fetchOpinions({ from_date: date, to_date: date })
    // selectedDayOpinions.value = res?.items || []
  }

  // 渲染圆环图
  await nextTick()
  if (!pieChart) {
    pieChart = echarts.init(pieChartEl.value)
  }
  
  // 统计各个方向的数量
  const counts = { bullish: 0, bearish: 0, range: 0 }
  selectedDayOpinions.value.forEach(item => {
    if (counts[item.direction] !== undefined) counts[item.direction]++
  })

  pieChart.setOption({
    tooltip: { trigger: 'item' },
    legend: { bottom: '0%' },
    series: [
      {
        name: '观点分布',
        type: 'pie',
        radius: ['50%', '70%'], // 圆环
        avoidLabelOverlap: false,
        itemStyle: { borderRadius: 10, borderColor: '#fff', borderWidth: 2 },
        label: { show: false, position: 'center' },
        emphasis: {
          label: { show: true, fontSize: 20, fontWeight: 'bold' }
        },
        labelLine: { show: false },
        data: [
          { value: counts.bullish, name: '看涨', itemStyle: { color: '#ef4444' } },
          { value: counts.bearish, name: '看空', itemStyle: { color: '#22c55e' } },
          { value: counts.range, name: '震荡', itemStyle: { color: '#f59e0b' } },
        ]
      }
    ]
  })
}

// 弹窗关闭时销毁图表，防止内存泄漏
function closeModal() {
  showModal.value = false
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
          <span class="count" v-if="opinions.length">明细 {{ opinions.length }} 条</span>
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
          <h2>{{ selectedDate }} 观点明细</h2>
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
                  <span :class="['tag', op.direction]">
                    {{ op.direction === 'bullish' ? '看涨' : op.direction === 'bearish' ? '看空' : '震荡' }}
                  </span>
                </div>
                <p class="op-content">{{ op.content }}</p>
                <a :href="op.url" target="_blank" class="op-link">查看原文 ↗</a>
              </div>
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
}
.op-link:hover { text-decoration: underline; }

.empty-text { color: #999; text-align: center; margin-top: 40px; }
</style>