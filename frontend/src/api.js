import axios from 'axios'

const http = axios.create({
  baseURL: '/api', // 走 vite.config.js 里的代理
  timeout: 15000,
})

http.interceptors.response.use(
  (res) => res.data,
  (err) => {
    // 匹配 FastAPI 异常处理返回的 { error: code, detail: message }
    const data = err.response?.data
    const msg = data?.detail || data?.error || err.message
    return Promise.reject(new Error(msg))
  }
)

export const fetchTrends = (params) => http.get('/opinion-trends', { params })
export const fetchOpinions = (params) => http.get('/opinions', { params })
export const fetchHealth = () => http.get('/health')