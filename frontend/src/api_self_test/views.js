// 假设 FastAPI 跑在 http://localhost:8000
const BASE_URL = 'http://localhost:8000'

/**
 * 获取期货公司观点聚合数据
 * @param {Object} params - { variety, company, view }
 * @returns {Promise<Array>} [{ company, bearish, bullish, sideways }]
 */
export async function fetchViews(params) {
  const query = new URLSearchParams()
  query.append('variety', params.variety)
  if (params.company && params.company !== 'all') query.append('company', params.company)
  if (params.view && params.view !== 'all') query.append('view', params.view)

  const res = await fetch(`${BASE_URL}/api/views?${query.toString()}`)
  if (!res.ok) throw new Error(`请求失败: ${res.status}`)
  return await res.json()
}

/**
 * 获取公司列表（可选，也可以写死）
 */
export async function fetchCompanies() {
  const res = await fetch(`${BASE_URL}/api/companies`)
  if (!res.ok) throw new Error('获取公司列表失败')
  return await res.json()
}