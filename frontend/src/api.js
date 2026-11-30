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
export const fetchOpinions = (params) => http.get('/opinions', { params })
export const fetchOpinionDetail = (id) => http.get(`/opinions/${id}`)
// 返回 Blob：PDF/PNG 是文件字节，HTML 是 { format, text, heading_path }
export const fetchEvidence = (id) => http.get(`/evidence/${id}/source`, { responseType: 'blob' })
export const fetchHealth = () => http.get('/health')
