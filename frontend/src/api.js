import axios from 'axios'

// 本地开发令牌；生产环境不要把它打进前端包（应由可信代理在服务端附加）
const TOKEN = import.meta.env.VITE_API_TOKEN || ''

const http = axios.create({
  baseURL: '/api', // 走 vite.config.ts 里的代理
  timeout: 15000,
})

http.interceptors.request.use((config) => {
  if (TOKEN) config.headers.Authorization = `Bearer ${TOKEN}`
  return config
})

http.interceptors.response.use(
  (res) => res.data,
  async (err) => {
    let data = err.response?.data
    // 证据原文接口用 responseType=blob，出错时 body 也是 Blob，要读成文本再解析
    if (data instanceof Blob) {
      try {
        data = JSON.parse(await data.text())
      } catch {
        data = null
      }
    }
    // 匹配 FastAPI 异常处理返回的 { error: code, detail: message }
    const message = data?.detail || data?.error || err.message
    const error = new Error(message)
    error.status = err.response?.status
    error.code = data?.error
    return Promise.reject(error)
  }
)

export const fetchTrends = (params) => http.get('/opinion-trends', { params })
export const fetchFacets = () => http.get('/meta/facets')
export const fetchOpinions = (params) => http.get('/opinions', { params })
export const fetchOpinionDetail = (id) => http.get(`/opinions/${id}`)
// 只是一句摘录：HTML 类型只有 quote，不含全文
export const fetchEvidence = (id) => http.get(`/evidence/${id}/source`, { responseType: 'blob' })

// 整份原文：要读响应头里的文件路径与字节数，所以用"不脱壳"的实例（返回完整 response）
const raw = axios.create({ baseURL: '/api', timeout: 30000 })

raw.interceptors.request.use((config) => {
  if (TOKEN) config.headers.Authorization = `Bearer ${TOKEN}`
  return config
})

raw.interceptors.response.use(
  (res) => res,
  async (err) => {
    let data = err.response?.data
    if (data instanceof Blob) {
      try {
        data = JSON.parse(await data.text())
      } catch {
        data = null
      }
    }
    const error = new Error(data?.detail || data?.error || err.message)
    error.status = err.response?.status
    error.code = data?.error
    return Promise.reject(error)
  }
)

// res.data 是整份文件的 Blob；res.headers['x-evidence-path'] 是原文件相对路径
export const fetchEvidenceDocument = (id) =>
  raw.get(`/evidence/${id}/document`, { responseType: 'blob' })

export const fetchHealth = () => http.get('/health')
